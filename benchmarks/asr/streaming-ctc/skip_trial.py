"""Probe Hou et al.'s blank-triggered skipping after layer 10 of a frozen CTC model."""
import argparse
import copy
import json
from pathlib import Path
import random

import torch
from torch.nn import functional as F
from torch.nn.utils.rnn import pad_sequence
from safetensors.torch import load_file, save_file

from panel_eval import report
from replay import load_run
from round100 import delayed_kl, panels
from trial import batch, forward


def train_gate(root, model, seed):
    """Fit only the intermediate prediction head on the same 100 clips."""
    data = panels(root)["train"]
    features = load_file(root / "synthetic.safetensors")
    gate = copy.deepcopy(model.head)
    rng = random.Random(seed)
    opt = torch.optim.AdamW(gate.parameters(), lr=.003)
    order = []
    for _ in range(400):
        if len(order) < 8:
            order.extend(rng.sample(data, len(data)))
        selected, order = order[:8], order[8:]
        x, frames, mask = batch(selected, features)
        y = [torch.tensor(r["target"]) for r in selected]
        with torch.no_grad():
            teacher = forward(model, x, mask).log_softmax(-1)
        logits = gate(x)
        ctc = F.ctc_loss(logits.log_softmax(-1).transpose(0, 1), pad_sequence(y, batch_first=True),
                         frames, torch.tensor(list(map(len, y))))
        loss = ctc + .5 * delayed_kl(logits, teacher, frames, 0)
        opt.zero_grad(set_to_none=True)
        loss.backward()
        opt.step()
    save_file(gate.state_dict(), root / f"gate-{seed}.safetensors")
    return gate


def skips(prob, threshold):
    """Only skip when the current and previous two blank probabilities exceed the threshold."""
    confident = F.pad(prob > threshold, (2, 0), value=False)
    return confident.unfold(-1, 3, 1).all(-1)


def bypass(model, x, mask, skip):
    # Cache positions in the last two layers count kept frames. Scatter back
    # into original time before decoding, including skipped frames.
    keep = mask & ~skip
    sizes = keep.sum(-1)
    if not sizes.sum():
        return model.head(x)
    packed = pad_sequence([v[k] for v, k in zip(x, keep)], batch_first=True)
    valid = torch.arange(packed.size(1))[None] < sizes[:, None]
    for layer in model.blocks[-2:]:
        packed = layer(packed, valid, model.look)
    result = x.clone()
    result[keep] = packed[valid]
    return model.head(result)


@torch.inference_mode()
def evaluate(root, seed, model, gate, thresholds):
    records = json.loads((root / "windows.json").read_text())
    features = load_file(root / "windows.safetensors")
    windows = sorted([w for r in records for w in r["windows"]], key=lambda w: w["end"] - w["start"])
    for threshold in thresholds:
        paths, blank_paths = {}, {}
        total = avoided = 0
        for i in range(0, len(windows), 16):
            group = windows[i:i + 16]
            x, sizes, mask = batch(group, features)
            skip = skips(gate(x).softmax(-1)[..., 0], threshold) & mask
            total += int(sizes.sum())
            avoided += int(skip.sum())
            ids = bypass(model, x, mask, skip).argmax(-1)
            for w, size, seq, gate_mask in zip(group, sizes, ids, skip):
                paths[w["name"]] = seq[:size].tolist()
                blank_paths[w["name"]] = seq.masked_fill(gate_mask, 0)[:size].tolist()
        name = f"skip{threshold:g}-{seed}"
        print(name, avoided, total, avoided / total)
        (root / f"{name}.counts.json").write_text(json.dumps(dict(skipped=avoided, frames=total)))
        report(root, name, records, paths)
        report(root, f"blank{threshold:g}-{seed}", records, blank_paths)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("seed", type=int)
    p.add_argument("--reuse", action="store_true")
    p.add_argument("--thresholds", type=float, nargs="+", default=[.95, .99, .999])
    args = p.parse_args()
    torch.set_num_threads(2)
    torch.manual_seed(args.seed)
    net = load_run(args.root, args.root / f"ctc-{args.seed}")
    if args.reuse:
        head = copy.deepcopy(net.head)
        head.load_state_dict(load_file(args.root / f"gate-{args.seed}.safetensors"))
    else:
        head = train_gate(args.root, net, args.seed)
    evaluate(args.root, args.seed, net, head, args.thresholds)
