"""Run online ASR scheduling on recorded VAD transitions, including resumed speech."""
import argparse
from dataclasses import dataclass
import json
import math
from pathlib import Path

import torch

from qwen17_deadline import at_deadline
from qwen17_lookahead import training_continuations
from qwen17_preempt import displayed
from qwen17_resync import generate_resync
from qwen17_round import selected
from qwen_prefix import Recognizer
from qwen_report import lines
from qwen_stream import generate, rollback


@dataclass(frozen=True)
class Job:
    ready: float
    stop: int
    voice: float | None = None
    resume: float = math.inf


def jobs(blocks, pause=160, defer=True, recover=False):
    """A normal tick can wait for speech to resume or be replaced by a correction.

    Only the event clock sees future packet times. The model receives no audio
    later than the scheduled snapshot, and one worker handles all updates.
    """
    onset = blocks[0]
    def packet(pos):
        return ((pos+319)//320*320-onset)/16

    if pause < 32 or pause % 32:
        raise ValueError("Silence must be measured in complete VAD blocks")
    tick = 2000
    for i, pos in enumerate(blocks):
        following = blocks[i+1] if i+1 < len(blocks) else None
        resume = packet(following) if following is not None else math.inf
        quiet = packet(pos+512)
        stop = pos+pause*16
        request = packet(stop)
        held = False
        while tick < min(request, resume):
            if not defer or tick < quiet:
                yield Job(tick, onset+tick*16)
            elif resume <= request:
                yield Job(resume, onset+tick*16)
            else:
                held = True
            tick += 2000
        if resume > request:
            yield Job(request, stop, (pos-onset)/16, resume)
            if following is None:
                return
            while tick < resume:
                held = True
                tick += 2000
            if recover and held and tick != resume:
                # One fresh normal update replaces all ticks displaced by
                # the pause. Never resurrect the cancelled correction.
                yield Job(resume, following)


def interruptible(job, request, onset, keep_recent):
    return keep_recent is None or request.voice-(job.stop-onset)/16 > keep_recent


def schedule_key(blocks, pause, keep_recent, defer, recover):
    """Key depends only on VAD events and policy, never on outcomes or labels."""
    events = list(jobs(blocks, pause, defer, recover))
    decisions = []
    for i, job in enumerate(events):
        if job.voice is None:
            request = next(e for e in events[i+1:] if e.voice is not None)
            decisions.append(interruptible(job, request, blocks[0], keep_recent))
    return events, decisions


def repeated_cut(trace):
    """Would protecting the next normal update ever change a stop decision?"""
    cut = False
    for item in trace:
        if item["status"] == "interrupted":
            if cut:
                return True
            cut = True
        elif item["status"] in ("normal", "early"):
            cut = False
    return False


def reusable(blocks, prior, options, avoid_repeat=False):
    old = (prior["pause"], prior["keep_recent"], prior["defer"], prior.get("recover", False))
    old_key = schedule_key(blocks, *old)
    recorded = [(item["ready"], item["voice"]) for item in prior["trace"]]
    recorded.append((prior["request"], prior["voice"]))
    if recorded != [(job.ready, job.voice) for job in old_key[0]]:
        raise ValueError("Cache and VAD schedule disagree")
    if prior.get("avoid_repeat", False) != avoid_repeat:
        # A completed protected job cannot tell us when it would have
        # stopped. Reuse only in the direction unprotected -> protected.
        if not avoid_repeat or repeated_cut(prior["trace"]):
            return False
    return old_key == schedule_key(blocks, *options)


def replay(asr, pcm, blocks, initial, lookahead, pause=160, keep_recent=None, defer=True,
           recover=False, avoid_repeat=False):
    events = list(jobs(blocks, pause, defer, recover))
    onset = blocks[0]
    busy = initial
    previous = ""
    draft = []
    interrupted = None
    regular = 0
    trace = []
    for i, job in enumerate(events):
        start = max(busy, job.ready)
        if job.stop > len(pcm) or (job.stop-onset)/16 > start:
            raise ValueError("Snapshot exceeds available audio")
        if start >= job.resume or (i+1 < len(events) and events[i+1].ready <= start):
            trace.append(dict(ready=job.ready, voice=job.voice, status="dropped"))
            continue
        audio = pcm[max(0, onset-4096):job.stop]
        if job.voice is None:
            request = next(e for e in events[i+1:] if e.voice is not None)
            available = (job.stop-onset)/16
            stop_ms = request.ready-start
            protect = avoid_repeat and interrupted and not interrupted["ended"]
            if protect or not interruptible(job, request, onset, keep_recent):
                stop_ms = None
            fixed = rollback(draft, asr.decode) if regular >= 2 else []
            ids, update = generate(asr, audio, fixed, 192, draft[len(fixed):], stop_ms=stop_ms)
            busy = start+update["ms"]
            regular += 1
            draft = ids
            interrupted = dict(available=available, finish=busy, **update)
            if update["ended"] and busy <= request.voice+1400:
                previous = update["text"]
            trace.append(dict(ready=job.ready, start=start, finish=busy, voice=None,
                              status="normal" if update["ended"] else "interrupted"))
            continue
        progress = []
        fixed = rollback(draft, asr.decode, 5)
        ids, result = generate_resync(asr, audio, draft[len(fixed):], fixed=fixed,
                                      on_progress=lambda ms, text: progress.append((ms, text)),
                                      lookahead=lookahead, stop_ms=job.resume-start)
        busy = start+result["ms"]
        if math.isfinite(job.resume):
            # An old correction finishing at or after resumption cannot
            # publish or seed subsequent updates.
            valid = result["ended"] and busy < job.resume
            if valid:
                previous, draft = result["text"], ids
                interrupted = None
            trace.append(dict(ready=job.ready, resume=job.resume, voice=job.voice, start=start,
                              finish=busy, status="early" if valid else "cancelled"))
            continue
        deadline = job.voice+1400
        plan = dict(start=start, draft=draft, fallback=previous)
        used, text = at_deadline(plan, result, deadline)
        source, shown = displayed(plan, result, progress, interrupted, deadline)
        return dict(voice=job.voice, request=job.ready, deadline=deadline, pause=pause,
                    keep_recent=keep_recent, defer=defer, recover=recover, avoid_repeat=avoid_repeat,
                    **plan, interrupted=interrupted,
                    result=result, used=used, text=text, progress=progress,
                    source=source, shown=shown, trace=trace)
    raise ValueError("Missing last correction")


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("data", "vad", "weights", "stream", "blocks", "output"):
        p.add_argument(k, type=Path)
    p.add_argument("--pause", type=int, default=160)
    p.add_argument("--keep-recent", type=int)
    p.add_argument("--no-defer", action="store_true")
    p.add_argument("--recover", action="store_true", help="Replace displaced normal ticks on resumption")
    p.add_argument("--avoid-repeat", action="store_true", help="Do not cancel two normal updates in a row")
    p.add_argument("--reuse", type=Path, help="Same experiment and inputs, identical job schedules only")
    a = p.parse_args()
    rows, decisions = lines(a.stream), lines(a.blocks)
    cache = lines(a.reuse) if a.reuse else [None]*len(rows)
    clips = selected(a.data, a.vad, "dev", len(rows))
    asr = Recognizer(a.weights)
    lookahead = training_continuations(a.data, asr.processor.tokenizer)
    options = (a.pause, a.keep_recent, not a.no_defer, a.recover)
    with a.output.open("x") as out:
        panel = zip(clips, rows, decisions, cache, strict=True)
        for i, ((name, pcm, onset), row, decision, prior) in enumerate(panel):
            blocks = decision["blocks"]
            if name != row["name"] or name != decision["name"] or onset != blocks[0]:
                raise ValueError("Panel or VAD changed")
            if not i:
                audio = pcm[max(0, onset-4096):onset+32000]
                ids, _ = generate(asr, audio, [], 192)
                generate_resync(asr, audio, ids, lookahead=lookahead)
            result = None
            if prior is not None:
                if (name != prior["name"] or prior["voice"] != (blocks[-1]-onset)/16
                        or "trace" not in prior):
                    raise ValueError("Invalid replay cache")
                if reusable(blocks, prior, options, a.avoid_repeat):
                    result = dict(prior, pause=a.pause, keep_recent=a.keep_recent, defer=not a.no_defer,
                                  recover=a.recover, avoid_repeat=a.avoid_repeat, reused=a.reuse.name)
            if result is None:
                # The three early probes never feed token IDs into the regular loop.
                result = replay(asr, pcm, blocks, row["early"][-1]["finish"], lookahead, *options,
                                avoid_repeat=a.avoid_repeat)
            print(json.dumps(dict(result, name=name), ensure_ascii=False), file=out, flush=True)
            if (i+1) % 10 == 0:
                print(i+1, flush=True)


if __name__ == "__main__":
    main()
