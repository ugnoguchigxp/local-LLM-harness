"""Isolated last-pause correction experiment. No Eumenes connection or LLM send."""
import argparse
import json
from pathlib import Path

import torch

from qwen17_resync import generate_resync
from qwen17_round import selected
from qwen_prefix import Recognizer
from qwen_report import lines


def schedule(events, voice, request, deadline):
    """Millisecond timestamps relative to VAD onset. Let in-flight work finish.

    Only the no-correction control can use updates starting after the request.
    A delayed correction cannot borrow those IDs, even for the fallback.
    """
    if not voice <= request < deadline:
        raise ValueError("Correction must be requested within the available time")
    started = [e for e in events if e["finish"] - e["ms"] < request]
    if any(e["available"] > request for e in started):
        raise ValueError("Noncausal replay")
    ready = [e for e in started if e["finish"] <= deadline]
    normal = [e for e in events if e["finish"] <= deadline]
    control = normal[-1] if normal else None
    start = max(request, started[-1]["finish"]) if started else request
    return dict(start=start, draft=started[-1]["ids"] if started else [],
                fallback=ready[-1]["text"] if ready else "",
                control=control["text"] if control else "",
                covered=bool(control and control["available"] >= voice))


def at_deadline(plan, result, deadline):
    finish = plan["start"] + result["ms"]
    use = result["ended"] and finish <= deadline
    return use, result["text"] if use else plan["fallback"]


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    for k in ("data", "vad", "weights", "stream", "timings", "output"):
        p.add_argument(k, type=Path)
    a = p.parse_args()
    rows, timings = lines(a.stream), lines(a.timings)
    clips = selected(a.data, a.vad, "dev", len(rows))
    asr = Recognizer(a.weights)
    with a.output.open("x") as out:
        for i, ((name, pcm, onset), row, timing) in enumerate(zip(clips, rows, timings, strict=True)):
            if (name != row["name"] or name != timing["name"] or onset != timing["trigger"]
                    or len(pcm) != timing["samples"]):
                raise ValueError("Panel or VAD changed")
            # Offline selection of the last pause. The model only receives audio
            # through the snapshot. Costs of false pauses are not represented.
            last = timing["last_voice"]
            snapshot = last + 160*16
            if snapshot > len(pcm):
                raise ValueError("Insufficient trailing samples")
            voice = (last-onset)/16
            request = ((snapshot+319)//320*320-onset)/16
            deadline = voice + 1400
            plan = schedule(row["events"], voice, request, deadline)
            audio = pcm[max(0, onset-4096):snapshot]
            if not i:
                generate_resync(asr, audio, plan["draft"])
            _, result = generate_resync(asr, audio, plan["draft"])
            use, text = at_deadline(plan, result, deadline)
            record = dict(name=name, voice=voice, request=request, deadline=deadline,
                          **plan, result=result, used=use, text=text)
            print(json.dumps(record, ensure_ascii=False), file=out, flush=True)
            if (i+1) % 10 == 0:
                print(i+1, flush=True)


if __name__ == "__main__":
    main()
