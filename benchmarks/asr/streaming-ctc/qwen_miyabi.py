"""Paced, onset-relative first-token trial on the earlier 32 Miyabi clips."""
import argparse
import json
from pathlib import Path
import time

import torch

from prepare import miyabi, waveform
from qwen_adapter import leading
from qwen_panel import prefix
from qwen_prefix import Recognizer


def paced(asr, wav, wait):
    # Emulate 10 ms PCM delivery. Scan energy only on each completed frame.
    start = time.perf_counter()
    for end in range(160, len(wav) + 1, 160):
        time.sleep(max(0., start + end / 16000 - time.perf_counter()))
        if wav[end - 160:end].square().mean().item() >= .0001:
            break
    else:
        raise ValueError("Silent recording")
    onset = end - 160
    available = end + wait * 16
    time.sleep(max(0., start + available / 16000 - time.perf_counter()))
    # Only the audio that has arrived is passed to the recognizer.
    x = prefix(wav[:available].numpy(), end, wait)
    out, _ = asr.first(x)
    elapsed = (time.perf_counter() - start) * 1000 - onset / 16
    return dict(ttft=elapsed, onset=onset // 16, **out)


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("weights", type=Path)
    p.add_argument("output", type=Path)
    p.add_argument("--wait", type=int, required=True)
    p.add_argument("--update", type=Path)
    p.add_argument("--experiments", default=Path("/srv/ai/experiments"), type=Path)
    args = p.parse_args()
    clips = list(miyabi(args.experiments))
    if len(clips) != 32:
        raise ValueError("Miyabi panel changed")
    asr = Recognizer(args.weights, update=args.update)
    with args.output.open("x") as f:
        for i, (_, name, ref, _, audio) in enumerate(clips):
            wav, onset = waveform(*audio)
            if i == 0:
                for _ in range(4):
                    asr.first(prefix(wav.numpy(), (onset + 10) * 16, args.wait))
            result = paced(asr, wav, args.wait)
            if result["onset"] != onset:
                raise ValueError("Different onset from the earlier 10 ms energy criterion")
            first = leading(result["text"])[:1]
            row = dict(name=name, ref=ref, wait=args.wait, readable=bool(first),
                       correct=first == leading(ref)[:1], **result)
            print(json.dumps(row, ensure_ascii=False), file=f, flush=True)


if __name__ == "__main__":
    main()
