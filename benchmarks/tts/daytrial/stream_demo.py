"""Experimental text-delta -> phrase -> Vulkan PCM streaming; no public API changes."""
from __future__ import annotations

import argparse
import base64
import json
import os
import queue
import selectors
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

from common import atomic_json


class PhraseBuffer:
    def __init__(self, minimum: int = 6) -> None:
        self.pending = ""
        self.minimum = minimum

    def push(self, delta: str, final: bool = False) -> list[str]:
        self.pending += delta
        chunks, start, depth = [], 0, 0
        for index, char in enumerate(self.pending):
            if char in "「『（(【":
                depth += 1
            elif char in "」』）)】":
                depth = max(0, depth - 1)
            if depth == 0 and char in "。！？!?、\n" and index + 1 - start >= self.minimum:
                chunks.append(self.pending[start:index + 1])
                start = index + 1
        self.pending = self.pending[start:]
        if final and self.pending.strip():
            chunks.append(self.pending)
            self.pending = ""
        return chunks


class SpeechWorker:
    def __init__(self, log: Path, model: str | None = None, voices: dict[str, str] | None = None):
        self.log = log.open("w")
        command = [
            "/srv/ai/runtimes/speechcpp-0.12.0-irodori-trial/release/speech", "worker",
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

    def synthesize(self, text: str, request_id: str, *, steps: int = 4, voice: str = "none"):
        request = {"type": "synthesize", "id": request_id, "text": text, "voice": voice,
                   "instructions": "落ち着いた中低音の男性。明瞭で自然な日本語の会話。",
                   "steps": steps, "seed": 42, "duration_scale": 1.0}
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
    parser.add_argument("--steps", type=int, default=4)
    parser.add_argument("--model")
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--input-jsonl", help="Read text/flush/finish/cancel JSONL events; '-' reads stdin")
    parser.add_argument("--pcm-stdout", action="store_true", help="Write each s16le mono PCM chunk to stdout immediately")
    args = parser.parse_args()
    if args.characters_per_second <= 0:
        parser.error("characters-per-second must be positive")
    args.out.mkdir(parents=True, exist_ok=True)
    voices = {"reference": str(args.reference)} if args.reference else None
    worker = SpeechWorker(args.out / "worker.log", args.model, voices)
    events, work = [], queue.Queue(maxsize=128)
    cancelled, receive_errors = threading.Event(), []
    started = time.perf_counter()

    def receive():
        buffer = PhraseBuffer()
        def enqueue(delta, final=False):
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
    first_audio, generated_seconds, max_gap = None, 0.0, 0.0
    try:
        index = 0
        while (item := work.get()) is not None:
            if cancelled.is_set():
                break
            committed, phrase = item
            request_start = time.perf_counter() - started
            for pcm in worker.synthesize(phrase, str(index), steps=args.steps,
                                         voice="reference" if voices else "none"):
                if cancelled.is_set():
                    break
                arrival = time.perf_counter() - started
                if first_audio is None:
                    first_audio = arrival
                max_gap = max(max_gap, arrival - first_audio - generated_seconds)
                generated_seconds += len(pcm) / 2 / worker.sample_rate
                output.extend(pcm)
                if args.pcm_stdout:
                    sys.stdout.buffer.write(pcm)
                    sys.stdout.buffer.flush()
                events.append({"phrase": phrase, "phrase_index": index, "committed": committed,
                               "request_start": request_start, "arrival": arrival, "samples": len(pcm) // 2})
            index += 1
        if receive_errors:
            raise RuntimeError("text receiver failed: " + receive_errors[0])
        with wave.open(str(args.out / "stream.wav"), "wb") as handle:
            handle.setnchannels(1)
            handle.setsampwidth(2)
            handle.setframerate(worker.sample_rate)
            handle.writeframes(output)
        atomic_json(args.out / "events.json", {
            "text": None if args.input_jsonl else args.text,
            "input_jsonl": args.input_jsonl, "cancelled": cancelled.is_set(),
            "input_characters_per_second": None if args.input_jsonl else args.characters_per_second,
            "first_audio_from_first_character_seconds": first_audio,
            "first_audio_from_phrase_commit_seconds": first_audio - events[0]["committed"] if events else None,
            "generated_audio_seconds": generated_seconds,
            "playback_deficit_including_input_wait_seconds": max(0, max_gap),
            "latency_scope": "worker PCM receipt; hardware playback not measured",
            "speaker_limit": "fixed reference" if voices else "caption-only generation; fixed speaker not guaranteed",
            "events": events,
        })
    finally:
        worker.close()


if __name__ == "__main__":
    main()
