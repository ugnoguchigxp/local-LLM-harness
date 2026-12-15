"""Probe the model's language selection separately from transcript quality."""
import argparse
from collections import Counter
import json
from pathlib import Path

import torch

from qwen_ja_data import staged
from qwen_panel import panel, prefix
from qwen_prefix import Recognizer


@torch.inference_mode()
def measure(asr, items, output, language, limit):
    from qwen_asr.inference.utils import parse_asr_output

    asr.backend.max_new_tokens = limit
    labels = Counter()
    with output.open("x") as f:
        for start in range(0, len(items), 16):
            group = items[start:start+16]
            raw = asr.backend._infer_asr_transformers([""] * len(group), [pcm for _, pcm in group],
                                                       [language] * len(group))
            for (name, _), decoded in zip(group, raw, strict=True):
                lang, text = parse_asr_output(decoded, user_language=language)
                # Under a forced prompt parse_asr_output echoes the input label.
                # Only an automatic language token is a detection.
                label = None if language else lang
                labels[label] += 1
                row = dict(name=name, forced=language, detected=label, text=text, raw=decoded, limit=limit)
                print(json.dumps(row, ensure_ascii=False), file=f, flush=True)
            if start % 64 == 0:
                print(output.stem, start + len(group), labels, flush=True)
    print(output.stem, len(items), labels, flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "vad", "japanese", "weights", "out"):
        p.add_argument(name, type=Path)
    p.add_argument("--update", type=Path)
    p.add_argument("--wait", type=int, nargs="+", default=[320, 640, 1280])
    args = p.parse_args()
    args.out.mkdir()
    asr = Recognizer(args.weights, update=args.update)
    asr.backend.max_inference_batch_size = 16
    tokenizer = asr.processor.tokenizer
    for t in ("language Japanese<asr_text>", "language Chinese<asr_text>", "language None<asr_text>"):
        print(t, tokenizer.encode(t, add_special_tokens=False), flush=True)
    short = [(r["name"], pcm) for r, pcm in staged(args.japanese) if r["panel"] == "miyabi"]
    if len(short) != 32:
        raise ValueError("Miyabi panel changed")
    for key, language in [("auto", None), ("ja", "Japanese")]:
        measure(asr, short, args.out / f"miyabi-{key}.jsonl", language, 32)
    clips = list(panel(args.data, args.vad))
    for wait in args.wait:
        probe = [(k, prefix(pcm, end, wait)) for k, pcm, end in clips]
        measure(asr, probe, args.out / f"prefix-{wait}.jsonl", None, 7)
    full = sorted([(r["name"].removeprefix("fleurs-"), pcm)
                   for r, pcm in staged(args.japanese) if r["panel"] == "fleurs"], key=lambda item: len(item[1]))
    measure(asr, full, args.out / "full-auto.jsonl", None, 5)


if __name__ == "__main__":
    main()
