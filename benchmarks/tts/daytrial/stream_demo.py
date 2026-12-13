"""Experimental text-delta -> phrase -> Vulkan PCM streaming; no public API changes."""
from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import re
import selectors
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

from audio_quality import PhrasePacing, activity, playout
from common import atomic_json

INSTRUCTIONS = {"female": "落ち着いた女性の声。明瞭で自然な日本語の会話。",
                "male": "落ち着いた中低音の男性。明瞭で自然な日本語の会話。"}


def reading_override(entries: dict):
    """Replace reviewed, unambiguous terms once, after text deltas are joined."""
    if not isinstance(entries, dict) or any(
            not term or not isinstance(kana, str) or not re.fullmatch("[ぁ-ゖァ-ヺー]+", kana)
            for term, kana in entries.items()):
        raise ValueError("expected a JSON object mapping literal terms to kana")
    if not entries:
        return lambda text: text
    pattern = re.compile("|".join(map(re.escape, sorted(entries, key=len, reverse=True))))
    return lambda text: pattern.sub(lambda match: entries[match.group()], text)


class PhraseBuffer:
    # Opt-in experiment for long conversational text without commas. Require
    # one following character so a comma or sentence end stays on the left.
    CONNECTIVES = ("あったら", "よろしければ", "ましたら", "けれども", "ますので", "ですので", "ましたので")
    PUNCTUATION = "。！？!?、\n"

    def __init__(self, minimum: int = 6, *, soft_breaks: bool = False) -> None:
        self.pending = ""
        self.minimum = minimum
        self.soft_breaks = soft_breaks

    def push(self, delta: str, final: bool = False) -> list[str]:
        self.pending += delta
        chunks, start, depth = [], 0, 0
        for index, char in enumerate(self.pending):
            if char in "「『（(【":
                depth += 1
            elif char in "」』）)】":
                depth = max(0, depth - 1)
            if depth or index + 1 - start < self.minimum:
                continue
            soft = (self.soft_breaks and index + 1 - start >= 12 and index + 1 < len(self.pending)
                    and self.pending[index + 1] not in self.PUNCTUATION + "しら」』）)】"
                    and self.pending.endswith(self.CONNECTIVES, start, index + 1))
            if char in self.PUNCTUATION or soft:
                chunks.append(self.pending[start:index + 1])
                start = index + 1
        self.pending = self.pending[start:]
        if final and self.pending.strip():
            chunks.append(self.pending)
            self.pending = ""
        return chunks


def wait_for_phrase(work, clock, playable_until, append_silence, *, sentence_end):
    """Bridge late text only at a completed boundary, never in the middle of speech."""
    # Keep a small reserve for first-chunk synthesis. If the producer remains
    # stalled beyond this budget, report the underrun instead of filling forever.
    for _ in range(8 if sentence_end else 4):
        try:
            return work.get(timeout=max(0., playable_until - clock() - .16))
        except queue.Empty:
            append_silence()
            playable_until += .04
    return work.get()


class SpeechWorker:
    def __init__(self, log: Path, model: str | None = None, voices: dict[str, str] | None = None):
        self.log = log.open("w")
        command = [
            "/srv/ai/runtimes/speechcpp-0.12.0-miyabi-trial/release/speech", "worker",
            model or "/srv/ai/models/sakasegawa/Irodori-TTS-v4.1-Small-MF-GGUF/Irodori-TTS-866M-MF-v4.1-F16.gguf",
            "--device", "Vulkan0", "--threads", "8",
        ]
        for name, path in (voices or {}).items():
            command.extend(["--add-voice", f"{name}={path}"])
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=self.log,
            env={**os.environ, "SPEECH_NO_UPDATE_CHECK": "1"})
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        self.buffer = bytearray()
        ready = self.message()
        if ready.get("type") != "ready":
            self.close()
            raise RuntimeError(ready)
        self.ready = ready
        self.sample_rate = ready["model"]["sample_rate"]

    def message(self, timeout: float = 120) -> dict:
        stop = time.monotonic() + timeout
        while b"\n" not in self.buffer:
            remaining = stop - time.monotonic()
            if remaining <= 0 or not self.selector.select(remaining):
                raise TimeoutError("speech worker timed out")
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise RuntimeError(f"speech worker exited: {self.process.poll()}")
            self.buffer.extend(chunk)
        line, _, rest = self.buffer.partition(b"\n")
        self.buffer[:] = rest
        return json.loads(line)

    def synthesize(self, text: str, request_id: str, *, steps: int = 4, voice: str = "none",
                   instructions: str | None = None, seed: int = 42):
        if instructions is None:
            instructions = INSTRUCTIONS.get(voice, "落ち着いた明瞭で自然な日本語の会話。")
        request = {"type": "synthesize", "id": request_id, "text": text, "voice": voice,
                   "instructions": instructions,
                   "steps": steps, "seed": seed, "duration_scale": 1.0}
        self.process.stdin.write((json.dumps(request, ensure_ascii=False) + "\n").encode())
        self.process.stdin.flush()
        samples = 0
        while True:
            event = self.message()
            if event.get("id") != request_id:
                raise RuntimeError(f"unexpected worker event: {event.get('type')}")
            if event["type"] == "chunk":
                pcm = base64.b64decode(event["pcm"], validate=True)
                samples += len(pcm) // 2
                yield pcm
            elif event["type"] == "end":
                if event.get("stop") != "complete" or samples != event["samples"]:
                    raise RuntimeError(f"incomplete synthesis: {event}")
                return
            elif event["type"] in ("error", "cancelled"):
                raise RuntimeError(event)

    def close(self) -> None:
        if self.process.stdin:
            self.process.stdin.close()
        try:
            self.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        self.selector.close()
        self.log.close()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--text", default="こんにちは。今日は音声合成の実験をしています。準備ができたので、ゆっくり一緒に始めましょう。")
    parser.add_argument("--characters-per-second", type=float, default=30)
    parser.add_argument("--pause-after", type=int, default=0, help="simulate an input stall after N characters")
    parser.add_argument("--pause-seconds", type=float, default=0)
    parser.add_argument("--steps", type=int, default=4)
    parser.add_argument("--model")
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--voice", choices=tuple(INSTRUCTIONS), help="match the instruction to the reference")
    parser.add_argument("--warmup", action="store_true")
    parser.add_argument("--soft-breaks", action="store_true", help="also commit at selected Japanese connectives")
    parser.add_argument("--pace", action="store_true", help="bound leading silence and pauses at phrase joins")
    parser.add_argument("--bridge-wait", action="store_true", help="allow a short pause for late text at a phrase boundary")
    parser.add_argument("--reading-map", type=Path, help="optional JSON map of unambiguous terms to kana")
    parser.add_argument("--input-jsonl", help="Read text/flush/finish/cancel JSONL events; '-' reads stdin")
    parser.add_argument("--pcm-stdout", action="store_true", help="Write each s16le mono PCM chunk to stdout immediately")
    args = parser.parse_args()
    if args.characters_per_second <= 0:
        parser.error("characters-per-second must be positive")
    if args.bridge_wait and not args.pace:
        parser.error("--bridge-wait requires --pace")
    if (args.pause_after or args.pause_seconds) and (
            args.input_jsonl or not 0 < args.pause_after < len(args.text) or args.pause_seconds <= 0):
        parser.error("an input stall needs a positive delay and a boundary within the simulated text")
    rewrite = reading_override(json.loads(args.reading_map.read_text()) if args.reading_map else {})
    args.out.mkdir(parents=True, exist_ok=True)
    voice = args.voice or ("reference" if args.reference else "none")
    import numpy as np
    voices = {voice: str(args.reference)} if args.reference else None
    worker = SpeechWorker(args.out / "worker.log", args.model, voices)
    pacing = PhrasePacing(worker.sample_rate)
    events, work = [], queue.Queue(maxsize=128)
    cancelled, receive_errors = threading.Event(), []
    if args.warmup:
        try:
            for _ in worker.synthesize("こんにちは。", "warm", steps=args.steps, voice=voice if voices else "none",
                                       instructions=INSTRUCTIONS.get(voice)):
                pass
        except BaseException:
            worker.close()
            raise
    started = time.perf_counter()
    first_input = None

    def receive():
        buffer = PhraseBuffer(soft_breaks=args.soft_breaks)
        def enqueue(delta, final=False):
            nonlocal first_input
            if delta and first_input is None:
                first_input = time.perf_counter() - started
            for phrase in buffer.push(delta, final=final):
                work.put((time.perf_counter() - started, phrase))
        try:
            if args.input_jsonl:
                reader = sys.stdin if args.input_jsonl == "-" else open(args.input_jsonl)
                try:
                    for line in reader:
                        message = json.loads(line)
                        kind = message.get("type")
                        if kind == "text" and isinstance(message.get("text"), str):
                            enqueue(message["text"])
                        elif kind in {"flush", "finish"}:
                            enqueue("", final=True)
                            if kind == "finish":
                                break
                        elif kind == "cancel":
                            cancelled.set()
                            break
                        else:
                            raise ValueError("expected text(string), flush, finish, or cancel event")
                finally:
                    if reader is not sys.stdin:
                        reader.close()
            else:
                # Arrival times are independent of generation, so a slow TTS
                # cannot slow the simulated producer and hide queueing delay.
                for index, char in enumerate(args.text):
                    due = started + index / args.characters_per_second
                    if index >= args.pause_after:
                        due += args.pause_seconds
                    time.sleep(max(0, due - time.perf_counter()))
                    enqueue(char)
            if not cancelled.is_set():
                enqueue("", final=True)
        except Exception as error:
            receive_errors.append(str(error))
            cancelled.set()
        finally:
            work.put(None)

    receiver = threading.Thread(target=receive, daemon=True)
    receiver.start()
    output = bytearray()
    first_audio = None
    playable_until = 0.

    def clock():
        return time.perf_counter() - started

    def emit(pcm, *, bridge=False):
        nonlocal first_audio, playable_until
        arrival = clock()
        if first_audio is None:
            first_audio = arrival
        output.extend(pcm)
        if args.pcm_stdout:
            sys.stdout.buffer.write(pcm)
            sys.stdout.buffer.flush()
        samples = len(pcm) // 2
        playable_until = max(playable_until, arrival) + samples / worker.sample_rate
        events.append({"phrase": phrase, "spoken": spoken, "phrase_index": index, "committed": committed,
                       "request_start": request_start, "arrival": arrival, "samples": samples, "bridge": bridge})

    def extend_pause():
        emit(bytes(2 * worker.sample_rate * 4 // 100), bridge=True)
        pacing.previous_tail += 4

    try:
        index = 0
        item = work.get()
        while item is not None:
            if cancelled.is_set():
                break
            committed, phrase = item
            spoken = rewrite(phrase)
            request_start = time.perf_counter() - started
            raw = worker.synthesize(spoken, str(index), steps=args.steps, voice=voice if voices else "none",
                                    instructions=INSTRUCTIONS.get(voice))
            for pcm in pacing.chunks(raw, phrase) if args.pace else raw:
                if cancelled.is_set():
                    break
                emit(pcm)
            if cancelled.is_set():
                break
            item = (wait_for_phrase(work, clock, playable_until, extend_pause,
                                    sentence_end=phrase.rstrip().endswith(("。", "！", "？", "!", "?")))
                    if args.bridge_wait else work.get())
            index += 1
        if receive_errors:
            raise RuntimeError("text receiver failed: " + receive_errors[0])
        with wave.open(str(args.out / "stream.wav"), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(worker.sample_rate)
            handle.writeframes(output)
        signal = (activity(np.frombuffer(output, dtype="<i2").astype(np.float32) / 32768, worker.sample_rate)
                  if output else {"onset_s": None})
        timing = playout(events, worker.sample_rate, signal["onset_s"])
        speech_only = [e for e in events if not e["bridge"]]
        onset = timing["signal_start_s"]
        atomic_json(args.out / "events.json", {
            "text": None if args.input_jsonl else args.text,
            "input_jsonl": args.input_jsonl, "cancelled": cancelled.is_set(),
            "input_characters_per_second": None if args.input_jsonl else args.characters_per_second,
            "input_pause_after": args.pause_after, "input_pause_seconds": args.pause_seconds,
            "warmup": args.warmup, "soft_breaks": args.soft_breaks, "pace": args.pace,
            "first_input_s": first_input,
            "first_audio_from_first_character_seconds": first_audio - first_input if events else None,
            "first_audio_from_phrase_commit_seconds": first_audio - events[0]["committed"] if events else None,
            "generated_audio_seconds": len(output) / 2 / worker.sample_rate,
            "steps": args.steps, "voice": voice, "activity": signal,
            "estimated_signal_from_first_character_s": onset - first_input if onset is not None else None,
            "estimated_signal_from_phrase_commit_s": onset - events[0]["committed"] if onset is not None else None,
            "playback_deficit_including_input_wait_seconds": timing["buffer_deficit_s"],
            "bridge_wait": args.bridge_wait,
            "bridge_seconds": sum(e["samples"] for e in events if e["bridge"]) / worker.sample_rate,
            "deficit_without_bridge_s": playout(speech_only, worker.sample_rate, None)["buffer_deficit_s"],
            "latency_scope": "worker PCM receipt; hardware playback not measured",
            "speaker_limit": "fixed reference" if voices else "caption-only generation; fixed speaker not guaranteed",
            "events": events,
        })
    finally:
        worker.close()


if __name__ == "__main__":
    main()
