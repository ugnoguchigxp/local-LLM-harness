"""Screen top-block updates on the same short inputs. No latency estimates here."""
import argparse
import json
from pathlib import Path

import torch

from prepare import waveform
from qwen_ja_data import staged
from qwen_ja_train import apply_update, tail
from qwen_panel import panel, prefix
from qwen_prefix import Recognizer


def inputs(root, data, vad):
    for name, pcm, end in panel(data, vad):
        yield "fleurs-" + name, pcm, end
    for row, pcm in staged(root):
        if row["panel"] != "fleurs":
            wav, onset = waveform(pcm, 16000)
            if row["onset"] != onset:
                raise ValueError("Mismatched onset")
            yield row["name"], wav.numpy(), (onset + 10) * 16


def features(asr, batch):
    p = asr.processor(text=[asr.prompt] * len(batch), audio=batch, padding=True, return_tensors="pt")
    if not p.attention_mask.all():
        raise ValueError("Unpadded prefixes required")
    p = p.to(asr.device).to(torch.float32)
    captured = []
    hook = asr.net.model.layers[-2].register_forward_pre_hook(lambda _, a: captured.append(a[0]))
    try:
        logits, _, _ = asr.prefill(p)
    finally:
        hook.remove()
    return captured.pop(), logits.argmax(-1)


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("data", type=Path)
    p.add_argument("vad", type=Path)
    p.add_argument("weights", type=Path)
    p.add_argument("labels", nargs="+")
    p.add_argument("--threads", type=int, default=2)
    p.add_argument("--device", choices=("cuda:0", "cpu"), default="cuda:0")
    p.add_argument("--wait", nargs="+", type=int, default=[128, 320, 640])
    args = p.parse_args()
    asr = Recognizer(args.weights, device=args.device, threads=args.threads)
    clips = list(inputs(args.root, args.data, args.vad))
    if len(clips) != 498:
        raise ValueError("Expected the original 498 clips")
    if any(end is None or end + max(args.wait) * 16 > len(pcm) for _, pcm, end in clips):
        raise ValueError("Wait exceeds available audio")
    frozen = []
    for wait in args.wait:
        for start in range(0, len(clips), 16):
            batch = clips[start:start + 16]
            x, base = features(asr, [prefix(pcm, end, wait) for _, pcm, end in batch])
            frozen.append((wait, [r[0] for r in batch], x, base))
            if start % 128 == 0:
                print("cached", wait, start, flush=True)
    original = {k: v.clone() for k, v in asr.net.model.layers[-2:].state_dict().items()}
    for label in ["base", *args.labels]:
        asr.net.model.layers[-2:].load_state_dict(original)
        handle = apply_update(asr, args.root / label) if label != "base" else None
        with (args.root / f"{label}-probe.jsonl").open("x") as f:
            for wait, names, x, base in frozen:
                logits = asr.net.lm_head(tail(asr.net.model, x)[:, -1])
                prob, token = logits.softmax(-1).max(-1)
                if label == "base" and not torch.equal(token, base):
                    raise ValueError("Cached computation diverged")
                for name, t, conf in zip(names, token.tolist(), prob.tolist(), strict=True):
                    row = dict(name=name, wait=wait, text=asr.decode([t]), token=t, confidence=conf)
                    print(json.dumps(row, ensure_ascii=False), file=f)
        if handle:
            handle.remove()
        print("scored", label, flush=True)


if __name__ == "__main__":
    main()
