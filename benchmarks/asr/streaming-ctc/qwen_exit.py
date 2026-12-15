"""Compare early exits for the first preview, keeping the full ASR frozen."""
import argparse
import json
from pathlib import Path

import torch
from safetensors.torch import load_file, save_file

from fleurs_data import references
from qwen_adapter import leading, trial
from qwen_panel import panel, prefix
from qwen_prefix import Recognizer


@torch.inference_mode()
def capture(asr, data, vad, out, split, wait, depths):
    refs = references(data, split)
    net = asr.net
    collected = {str(k): [] for k in depths}
    handles = []
    names = []

    def recorder(depth):
        def save(_layer, _args, output):
            z = net.model.norm(output[:, -1, :])
            collected[str(depth)].append(z.cpu().contiguous())
        return save

    for depth in depths:
        handles.append(net.model.layers[depth-1].register_forward_hook(recorder(depth)))

    def encode(signal):
        p = asr.processor(text=[asr.prompt]*len(signal), audio=signal, padding=True, return_tensors="pt")
        if not p.attention_mask.all():
            raise ValueError("All prefixes must have equal lengths")
        _, final, _ = asr.prefill(p.to(asr.device).to(torch.float32))
        if "28" in collected:
            torch.testing.assert_close(collected["28"][-1], final.cpu())

    try:
        batch = []
        for name, pcm, end in panel(data, vad, split):
            names.append(name)
            batch.append(prefix(pcm, end, wait))
            if len(batch) == 24:
                encode(batch)
                batch.clear()
            if len(names) % 240 == 0:
                print(split, len(names), flush=True)
        if batch:
            encode(batch)
    finally:
        for handle in handles:
            handle.remove()
    if len(names) != len(refs) or set(names) != set(refs):
        raise ValueError("Missing or duplicated recordings")
    save_file({k: torch.cat(v) for k, v in collected.items()}, out / f"{split}.safetensors")
    (out / f"{split}.json").write_text(json.dumps(names))
    print(split, len(names), flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("vad", type=Path)
    p.add_argument("weights", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--wait", type=int, required=True)
    p.add_argument("--depths", type=int, nargs="+", required=True)
    args = p.parse_args()
    if any(not 1 <= d <= 28 for d in args.depths) or len(set(args.depths)) != len(args.depths):
        p.error("Expected unique decoder depths between 1 and 28")
    args.out.mkdir()
    (args.out / "config.json").write_text(json.dumps(vars(args), default=str, indent=2))
    asr = Recognizer(args.weights)
    tok = asr.processor.tokenizer
    train, dev = references(args.data, "train"), references(args.data)
    if set(train.values()) & set(dev.values()) or len(train) != 2292 or len(dev) != 266:
        raise ValueError("Check FLEURS splits")
    cache = []
    for split, refs in [("train", train), ("dev", dev)]:
        capture(asr, args.data, args.vad, args.out, split, args.wait, args.depths)
        names = json.loads((args.out / f"{split}.json").read_text())
        texts = [leading(refs[k]) for k in names]
        labels = torch.tensor([tok.encode(t, add_special_tokens=False)[0] for t in texts])
        cache.append((load_file(args.out / f"{split}.safetensors"), labels, texts))
    for d in args.depths:
        data = [(state[str(d)], None, labels, texts) for state, labels, texts in cache]
        print("depth", d, flush=True)
        trial(args.out, data, tok, asr.net.lm_head.weight, len(train), f"d{d}-")


if __name__ == "__main__":
    main()
