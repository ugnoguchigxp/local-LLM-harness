"""Compare serial tail regeneration and parallel draft checks after EOF."""
import argparse
import json
from pathlib import Path

import numpy as np
import torch

from qwen_panel import panel
from qwen_prefix import Recognizer
from qwen_stream import generate, rollback


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("root", type=Path)
    p.add_argument("weights", type=Path)
    variant = p.add_mutually_exclusive_group()
    variant.add_argument("--small", action="store_true")
    variant.add_argument("--update", type=Path)
    args = p.parse_args()
    asr = Recognizer(args.weights, update=args.update)
    if args.update:
        path = args.update.parent / f"{args.update.name}-stream.jsonl"
        output_path = args.update.parent / f"{args.update.name}-verify.jsonl"
    else:
        path = args.root / ("stream-small.jsonl" if args.small else "stream-big.jsonl")
        output_path = args.root / ("verify-small.jsonl" if args.small else "verify.jsonl")
    stream = [json.loads(s) for s in path.read_text().splitlines()]
    clips = {k: (pcm, t) for k, pcm, t in panel(args.data, args.root)}
    with output_path.open("x") as output:
        for i, row in enumerate(stream):
            name = row["name"]
            pcm, end = clips[name]
            # Only the penultimate update is available as a draft. Never look
            # at the last transcript or the human reference during verification.
            prior = row["events"][-2]["text"]
            ids = asr.processor.tokenizer.encode(prior, add_special_tokens=False)
            fixed = rollback(ids, asr.decode)
            draft = ids[len(fixed):]
            raw = pcm[max(0, end - 4096):]
            if not i:
                generate(asr, raw, fixed, 192)
                generate(asr, raw, fixed, 192, draft)
            result = dict(name=name)
            for fast in ([False, True] if i % 2 == 0 else [True, False]):
                _, rec = generate(asr, raw, fixed, 192, draft if fast else [])
                result["verify" if fast else "serial"] = rec
            # Recheck the entire text on the exact waveform used for the prior
            # 266-clip offline result. This permits correction anywhere.
            full = pcm * (.8 / max(1e-8, np.abs(pcm).max()))
            _, result["full"] = generate(asr, full, [], 192, ids)
            print(json.dumps(result, ensure_ascii=False), file=output, flush=True)
            print(i, [(k, round(v["ms"]), v["accepted"]) for k, v in result.items() if k != "name"],
                  result["serial"]["text"] == result["verify"]["text"], flush=True)


if __name__ == "__main__":
    main()
