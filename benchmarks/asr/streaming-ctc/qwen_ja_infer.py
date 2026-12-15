"""Free-running Japanese ASR on the fixed panels; no reference supplied to Qwen."""
import argparse
import json
from pathlib import Path
import time

import torch

from qwen_ja_data import staged
from qwen_prefix import Recognizer


@torch.inference_mode()
def infer(asr, clips, path, batch=16):
    with path.open("x") as f:
        for start in range(0, len(clips), batch):
            group = clips[start:start+batch]
            t = time.perf_counter()
            results = asr.backend.transcribe(audio=[(pcm, 16000) for _, pcm in group], language="Japanese")
            dt = time.perf_counter() - t
            for (row, _), hyp in zip(group, results, strict=True):
                rec = dict(name=row["name"], text=hyp.text, seconds=row["seconds"], batch=start, batch_seconds=dt)
                print(json.dumps(rec, ensure_ascii=False), file=f, flush=True)
            print(path.stem, start+len(group), round(dt, 2), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("weights", type=Path)
    p.add_argument("label")
    p.add_argument("--panels", nargs="+", choices=("synthetic", "fleurs"), default=["synthetic", "fleurs"])
    args = p.parse_args()
    update = None if args.label == "base" else args.root / args.label
    asr = Recognizer(args.weights, update=update)
    asr.backend.max_inference_batch_size = 16
    for part in args.panels:
        clips = sorted([(r, pcm) for r, pcm in staged(args.root) if (r["panel"] == "fleurs") == (part == "fleurs")],
                       key=lambda pair: len(pair[1]))
        infer(asr, clips, args.root / f"{args.label}-{part}.jsonl")


if __name__ == "__main__":
    main()
