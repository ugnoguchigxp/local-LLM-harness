"""Inspect a single-model 1.7B replay. Does not start, change or call a service."""
import argparse
import hashlib
import json
from pathlib import Path
import threading
import time

import numpy as np

from qwen17_round import selected
from qwen17_resync import generate_resync
from qwen_panel import VAD_SHA, prefix
from qwen_prefix import Recognizer
from qwen_report import character, lines
from qwen_stream import generate, rollback


def delayed_probes(run, extra=None, threshold=.9):
    """No preview is reused as a draft. Check that skipping it cannot delay a later query."""
    probes = run["early"]
    if [r["wait"] for r in probes] != [80, 320, 640]:
        raise ValueError("Expected three initial probes")
    if extra:
        if run["name"] != extra["name"] or extra["later"][0]["wait"] != 960:
            raise ValueError("Mismatched extra preview")
        probes = [*probes, extra["later"][0]]
    time_spent = 0.
    finish = 0.
    for probe in probes[1:]:
        finish = max(finish, probe["wait"]) + probe["ms"]
        time_spent += probe["ms"]
        first = character(probe["text"])
        if first and probe["confidence"] >= threshold:
            return time_spent, finish, first
    return time_spent, finish, ""


def arrivals(pcm, packet=320):
    """A 20 ms transport is independent of the VAD block size."""
    for start in range(0, len(pcm), packet):
        yield pcm[start:start+packet]


class Detector:
    def __init__(self, session):
        self.session = session
        self.state = np.zeros((2, 1, 128), np.float32)
        self.context = np.zeros(64, np.float32)
        self.tail = np.empty(0, np.float32)
        self.read = 0

    def push(self, packet):
        buf = np.concatenate((self.tail, packet))
        results = []
        while len(buf) >= 512:
            block, buf = buf[:512], buf[512:]
            inp = np.concatenate((self.context, block))[None]
            prob, self.state = self.session.run(None, dict(input=inp, state=self.state,
                                                          sr=np.array(16000, np.int64)))
            self.context = block[-64:].copy()
            self.read += 512
            results.append((self.read, float(prob.item())))
        self.tail = buf.copy()
        return results


def detector_session(vad):
    import onnxruntime as ort
    path = vad / "silero.onnx"
    if hashlib.sha256(path.read_bytes()).hexdigest() != VAD_SHA:
        raise ValueError("Unexpected Silero model")
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = opts.inter_op_num_threads = 1
    return ort.InferenceSession(str(path), opts, providers=["CPUExecutionProvider"])


def endpoint_test(session, pcm, trigger, waits=(80, 160, 240, 320, 480, 640, 800)):
    """Diagnostic only. Speech after an endpoint is a proxy, not a reference annotation."""
    detector = Detector(session)
    received = 0
    history = []
    for packet in arrivals(np.pad(pcm, (0, 16000*2))):
        received += len(packet)
        for pos, p in detector.push(packet):
            history.append((pos, p, received))
    if detector.read + len(detector.tail) != received:
        raise ValueError("Lost samples")
    onset, _, ready = next(s for s in history if s[1] >= .5)
    if onset != trigger:
        raise ValueError("VAD trigger changed")
    voice = [pos for pos, p, _ in history if pos <= len(pcm) and p >= .5]
    runs = [pos for (pos, p, _), (_, q, _), (_, r, _) in zip(history, history[1:], history[2:])
            if pos+1024 <= len(pcm) and min(p, q, r) >= .5]
    cuts = {}
    for wait in waits:
        quiet = 0
        for pos, p, received in history:
            if pos <= onset:
                continue
            quiet = quiet + 512 if p < .35 else 0
            if quiet >= wait*16:
                cuts[wait] = dict(end=pos, ready=received, resumed=any(t > pos for t in runs),
                                  after_file=pos > len(pcm))
                break
        if wait not in cuts:
            raise ValueError("No endpoint after two seconds of silence")
    return dict(samples=len(pcm), trigger=onset, extra_ms=(ready-onset)/16,
                last_voice=voice[-1], cuts=cuts)


def profile(asr, raw, draft):
    """Time first prefill by synchronized stages. The uninstrumented replay is the speed control."""
    import torch
    marks = {}
    handles = []

    def marker(name):
        def record(*args):
            if name not in marks:
                torch.cuda.synchronize()
                marks[name] = time.perf_counter()
        return record

    for module, name in [(asr.net.audio_tower, "audio"), (asr.net.model, "decoder"),
                         (asr.net.lm_head, "projection")]:
        handles.append(module.register_forward_pre_hook(marker(name+"_start")))
        handles.append(module.register_forward_hook(marker(name+"_end")))
    try:
        marker("start")()
        ids, event = generate_resync(asr, raw, draft)
        marker("end")()
    finally:
        for hook in handles:
            hook.remove()
    times = {name: (marks[name+"_end"]-marks[name+"_start"])*1000
             for name in ("audio", "decoder", "projection")}
    times["input"] = (marks["audio_start"]-marks["start"])*1000
    times["rest"] = (marks["end"]-marks["projection_end"])*1000
    return ids, dict(stages=times, **event)


def phrase(asr, pcm, end, previous):
    # No human reference or previously logged text is part of the draft.
    ids, early = generate(asr, prefix(pcm, end, 1280), [], 4)
    safe = rollback(ids, asr.decode, 0)
    early["text"] = asr.decode(safe)
    initial = pcm[max(0, end-4096):end+32000]
    verified, check = generate_resync(asr, initial, safe)
    return dict(early=early, check=check, same=verified == previous["ids"],
                finish=max(2000, 1280+early["ms"])+check["ms"])


class PacedInput:
    """One test utterance. Only received PCM is visible to the inference thread."""
    def __init__(self, session, count):
        self.detector = Detector(session)
        self.audio = np.empty(count, np.float32)
        self.available = 0
        self.trigger = None
        self.eof = None
        self.condition = threading.Condition()
        self.late_ms = []
        self.failure = None

    def receive(self, pcm):
        self.start = time.perf_counter()
        try:
            for packet in arrivals(pcm):
                end = self.available + len(packet)
                due = self.start + end/16000
                time.sleep(max(0., due-time.perf_counter()))
                blocks = self.detector.push(packet)
                with self.condition:
                    self.audio[self.available:end] = packet
                    self.available = end
                    if self.trigger is None:
                        self.trigger = next((n for n, p in blocks if p >= .5), None)
                    now = time.perf_counter()
                    self.late_ms.append(1000*(now-due))
                    if end == len(pcm):
                        self.eof = now
                    self.condition.notify_all()
        except Exception as exc:
            with self.condition:
                self.failure = exc
                self.condition.notify_all()

    def wait(self, ms):
        with self.condition:
            self.condition.wait_for(lambda: self.failure is not None or self.eof is not None or
                                    (self.trigger is not None and self.available >= self.trigger+16*ms))
            if self.failure is not None:
                raise self.failure
            return self.audio[:self.available], self.trigger, self.eof


def paced(asr, vad, pcm, expected_trigger):
    source = PacedInput(vad, len(pcm))
    producer = threading.Thread(target=source.receive, args=(pcm,))
    producer.start()
    events = []
    ids = []
    updates = skipped = 0
    try:
        for ms in (320, 640, 960, 1280):
            if ms < 1280 and events:
                continue
            available, end, eof = source.wait(ms)
            if eof is not None:
                break
            origin = source.start + end/16000
            if ms == 1280:
                ids, _ = generate(asr, prefix(available, end, ms), [], 4)
                ids = rollback(ids, asr.decode, 0)
                text = asr.decode(ids)
            else:
                probe, _ = asr.first(prefix(available, end, ms))
                text = character(probe["text"]) if probe["confidence"] >= .9 else ""
            if text:
                events.append(dict(wait=ms, text=text, at=1000*(time.perf_counter()-origin)))
        ms = 2000
        while True:
            available, end, eof = source.wait(ms)
            if end is None:
                raise ValueError("No VAD trigger on the test panel")
            origin = source.start + end/16000
            if eof is not None:
                raw = available[max(0, end-4096):]
                start = time.perf_counter()
                ids, result = generate_resync(asr, raw, ids)
                done = time.perf_counter()
                break
            latest = ((len(available)-end)//32000)*2000
            skipped += (latest-ms)//2000
            raw = available[max(0, end-4096):end+16*latest]
            if updates == 0:
                ids, update = generate_resync(asr, raw, ids)
            else:
                kept = rollback(ids, asr.decode) if updates >= 2 else []
                ids, update = generate(asr, raw, kept, 192, ids[len(kept):])
            events.append(dict(wait=latest, text=update["text"], at=1000*(time.perf_counter()-origin)))
            updates += 1
            ms = latest + 2000
    finally:
        producer.join()
    if end != expected_trigger or not np.array_equal(available, pcm):
        raise ValueError("VAD or packet order changed")
    return dict(events=events, ids=ids, final=result, after_eof=1000*(done-eof),
                backlog=1000*(start-eof), packets=len(source.late_ms), skipped=skipped,
                late=source.late_ms)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("mode", choices=("vad", "profile", "phrase", "paced"))
    for k in ("data", "vad", "stream", "output"):
        p.add_argument(k, type=Path)
    p.add_argument("--weights", type=Path)
    p.add_argument("--limit", type=int, default=100)
    a = p.parse_args()
    rows = lines(a.stream)[:a.limit]
    clips = selected(a.data, a.vad, "dev", len(rows))
    if a.mode in ("vad", "paced"):
        session = detector_session(a.vad)
    if a.mode != "vad":
        import torch
        if not a.weights:
            p.error("GPU tests require --weights")
        asr = Recognizer(a.weights)
    with a.output.open("x") as f:
        for i, (row, (name, pcm, trigger)) in enumerate(zip(rows, clips, strict=True)):
            if row["name"] != name:
                raise ValueError("Changed recording order")
            if a.mode == "vad":
                result = endpoint_test(session, pcm, trigger)
            elif a.mode == "paced":
                with torch.inference_mode():
                    if not i:
                        for wait in (320, 640, 960):
                            asr.first(prefix(pcm, trigger, wait))
                        phrase(asr, pcm, trigger, row["events"][0])
                    result = paced(asr, session, pcm, trigger)
                    result["same"] = result["ids"] == row["events"][-1]["ids"]
            elif a.mode == "phrase":
                if row["events"][0]["available"] != 2000 or len(pcm)-trigger <= 32000:
                    raise ValueError("Expected two seconds before EOF")
                with torch.inference_mode():
                    if not i:
                        phrase(asr, pcm, trigger, row["events"][0])
                    result = phrase(asr, pcm, trigger, row["events"][0])
            else:
                previous = row["events"][:-1]
                draft = previous[-1]["ids"] if previous else []
                raw = pcm[max(0, trigger-4096):]
                with torch.inference_mode():
                    if not i:
                        profile(asr, raw, draft)
                    ids, result = profile(asr, raw, draft)
                result["same"] = ids == row["events"][-1]["ids"]
            print(json.dumps(dict(name=name, **result), ensure_ascii=False), file=f, flush=True)
            if (i+1) % 10 == 0:
                print(i+1, flush=True)


if __name__ == "__main__":
    main()
