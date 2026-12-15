"""Replay a single last-pause request with optional token-boundary preemption."""
import argparse
import json
from pathlib import Path

import torch

from qwen17_deadline import at_deadline, schedule
from qwen17_lookahead import training_continuations
from qwen17_resync import generate_resync
from qwen17_round import selected
from qwen_prefix import Recognizer
from qwen_report import lines
from qwen_stream import generate, rollback


def should_interrupt(events, voice, request, keep_recent):
    """At the request time, the latest detected speech and active audio end are known."""
    for event in events:
        if event["finish"] - event["ms"] < request < event["finish"]:
            return keep_recent is None or voice - event["available"] > keep_recent
    return False


def defer_pending(events, quiet, request, plan):
    """One quiet 32 ms block is already known before this normal launch."""
    if plan["start"] == request:
        return False
    history = [e for e in events if e["finish"] <= request]
    active = events[len(history)]
    if active["finish"] - active["ms"] < quiet:
        return False
    prev = history[-1] if history else None
    plan.update(start=request, draft=prev["ids"] if prev else [], fallback=prev["text"] if prev else "")
    return True


def preempt(asr, pcm, onset, events, request, deadline, plan):
    # Reuse only completed updates. Re-run the *input* of the in-flight
    # update until the first token boundary after the request.
    if plan["start"] == request:
        return None
    history = [e for e in events if e["finish"] <= request]
    active = events[len(history)]
    begin = active["finish"] - active["ms"]
    if not begin < request < active["finish"] or active["available"] > begin + 1e-6:
        raise ValueError("Expected one causally scheduled update")
    previous = history[-1] if history else None
    ids = previous["ids"] if previous else []
    fixed = rollback(ids, asr.decode) if len(history) >= 2 else []
    end = onset + round(active["available"] * 16)
    if end >= len(pcm):
        raise ValueError("Cannot interrupt an EOF correction")
    draft, event = generate(asr, pcm[max(0, onset-4096):end], fixed, 192,
                            ids[len(fixed):], stop_ms=request-begin)
    finish = begin + event["ms"]
    fallback = previous["text"] if previous else ""
    if finish <= deadline and event["ended"]:
        fallback = event["text"]
    plan.update(start=max(request, finish), draft=draft, fallback=fallback)
    return dict(begin=begin, finish=finish, available=active["available"], **event)


def displayed(plan, result, progress, interrupted, deadline):
    """Prefer completed corrections. Otherwise preserve the longest text seen."""
    used, text = at_deadline(plan, result, deadline)
    if used:
        return "correction", text
    source = "fallback"
    if interrupted and not interrupted["ended"] and interrupted["finish"] <= deadline:
        candidate = interrupted["text"]
        if "\ufffd" not in candidate and len(candidate) >= len(text):
            source, text = "interrupted", candidate
    for elapsed, candidate in progress:
        if plan["start"] + elapsed > deadline:
            break
        if "\ufffd" not in candidate and len(candidate) >= len(text):
            source, text = "partial", candidate
    return source, text


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("data", "vad", "weights", "stream", "timings", "output"):
        p.add_argument(k, type=Path)
    p.add_argument("--policy", choices=("finish", "preempt"), default="preempt")
    p.add_argument("--pause", type=int, default=160)
    p.add_argument("--tail", type=int, help="Recheck only this many trailing draft tokens")
    p.add_argument("--keep-recent", type=int, help="Finish an update missing at most this many ms of speech")
    p.add_argument("--lookahead", action="store_true", help="Check additional training-text proposals")
    p.add_argument("--defer-quiet", action="store_true", help="Hold a regular launch during detected silence")
    a = p.parse_args()
    if any(v is not None and v < 0 for v in (a.pause, a.tail, a.keep_recent)):
        p.error("Negative pause, tail or recency")
    rows, timings = lines(a.stream), lines(a.timings)
    clips = selected(a.data, a.vad, "dev", len(rows))
    asr = Recognizer(a.weights)
    lookahead = training_continuations(a.data, asr.processor.tokenizer) if a.lookahead else None
    with a.output.open("x") as out:
        for i, ((name, pcm, onset), row, timing) in enumerate(zip(clips, rows, timings, strict=True)):
            if (name != row["name"] or name != timing["name"] or onset != timing["trigger"]
                    or len(pcm) != timing["samples"]):
                raise ValueError("Panel or VAD changed")
            last = timing["last_voice"]
            snapshot = last + a.pause*16
            if snapshot > len(pcm):
                raise ValueError("Insufficient trailing samples")
            voice = (last-onset)/16
            request = ((snapshot+319)//320*320-onset)/16
            deadline = voice + 1400
            plan = schedule(row["events"], voice, request, deadline)
            audio = pcm[max(0, onset-4096):snapshot]
            if not i:
                generate_resync(asr, audio, plan["draft"])
                generate(asr, audio, [], 8)
            old_wait = plan["start"] - request
            interrupted = None
            quiet = ((last+512+319)//320*320-onset)/16
            deferred = a.defer_quiet and defer_pending(row["events"], quiet, request, plan)
            if not deferred and a.policy == "preempt" and should_interrupt(row["events"], voice, request, a.keep_recent):
                interrupted = preempt(asr, pcm, onset, row["events"], request, deadline, plan)
            draft = plan["draft"]
            fixed = [] if a.tail is None else rollback(draft, asr.decode, a.tail)
            progress = []
            _, result = generate_resync(asr, audio, draft[len(fixed):], fixed=fixed, lookahead=lookahead,
                                        on_progress=lambda ms, text: progress.append((ms, text)))
            used, text = at_deadline(plan, result, deadline)
            source, shown = displayed(plan, result, progress, interrupted, deadline)
            record = dict(name=name, voice=voice, request=request, deadline=deadline,
                          policy=a.policy, pause=a.pause, tail=a.tail, old_wait=old_wait,
                          keep_recent=a.keep_recent, deferred=deferred,
                          interrupted=interrupted, **plan, result=result, used=used, text=text,
                          progress=progress, source=source, shown=shown)
            print(json.dumps(record, ensure_ascii=False), file=out, flush=True)
            if (i+1) % 10 == 0:
                print(i+1, flush=True)


if __name__ == "__main__":
    main()
