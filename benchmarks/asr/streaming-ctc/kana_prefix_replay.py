"""Run the trained 20 ms Kikimimi reader from Qwen's exact Silero triggers."""
import argparse
import json
from pathlib import Path
import time

import numpy as np
import torch

from phase20 import preview_class
from qwen_panel import panel, prefix
from qwen_stream import finish_time, key
from replay import load_run


def arrivals(origin, stop, continuous):
    """End sample and release time of each push relative to the VAD trigger."""
    start = 320 if continuous else 3840
    for pos in range(start, stop + 1, 320):
        elapsed = (pos - origin) / 16
        yield pos, elapsed if continuous else max(0., elapsed)


def replay(model, stream, pcm, end, *, complete=False, mode="matched"):
    from stream_cache import Live

    # The existing Live reader owns the 40 ms boundaries. At VAD time 240 ms
    # is ready for Live, then after 4 ms the next 20 ms preview is possible.
    live = Live(model)
    live.s = stream(model)
    continuous = mode == "continuous"
    if continuous:
        history = np.pad(pcm[:end], (5120, 0))  # preceding 320 ms silence as in phase20
    else:
        history = prefix(pcm, end, 0)
        if mode == "shifted":
            history = np.pad(history, (192, 0))  # same signal, 12 ms extra left padding
    origin = len(history)
    raw = torch.from_numpy(np.concatenate([history, pcm[end:]]))
    if len(raw) < origin + 16000:
        raise ValueError("Expected one second after trigger")
    first = None
    busy = -origin / 16 if continuous else 0.
    text = ""
    stop = len(raw) if complete else origin + 16000
    for pos, available in arrivals(origin, stop, continuous):
        t = time.perf_counter()
        if pos == 3840 and not continuous:
            done, now = live.push(raw[:pos])
        elif pos % 640:
            done, now = "", live.s.preview(raw[pos-320:pos])
        else:
            done, now = live.push(raw[pos-640:pos])
        text += done
        busy = finish_time(busy, available, (time.perf_counter() - t) * 1000)
        if first is None and (text or now) and available <= 1000:
            first = dict(char=(text or now)[0], available=available, elapsed=busy)
            if not complete:
                break
    result = dict(first=first)
    if complete:
        # Feed the final sub-block exactly once. No padding or EOF signal
        # during the first-character trial.
        # Bypass the preview wrapper on the terminal incomplete block.
        result["text"] = text + super(stream, live.s).feed(raw[pos:], end=True)
    return result


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("vad", type=Path)
    p.add_argument("round100", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("labels", nargs="+")
    p.add_argument("--mode", choices=("matched", "continuous", "shifted"), default="matched")
    args = p.parse_args()
    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    clips = list(panel(args.data, args.vad))
    complete = {c[0] for c in sorted(clips, key=key)[:8]}
    for label in args.labels:
        root = args.round100 if label.startswith("ctc-") else args.data
        model = load_run(root, root / label)
        from stream_cache import Stream
        stream = preview_class(Stream)
        for _, pcm, end in clips[:5]:
            replay(model, stream, pcm, end, mode=args.mode)
        suffix = "" if args.mode == "matched" else "-" + args.mode
        with (args.out / f"{label}{suffix}.jsonl").open("x") as f:
            for i, (name, pcm, end) in enumerate(clips):
                full = args.mode == "matched" and name in complete and label.endswith("-42")
                result = replay(model, stream, pcm, end, mode=args.mode, complete=full)
                record = dict(name=name, trigger=end, **result)
                print(json.dumps(record, ensure_ascii=False), file=f, flush=True)
                if (i+1) % 50 == 0 or i == len(clips)-1:
                    print(label, i+1, flush=True)


if __name__ == "__main__":
    main()
