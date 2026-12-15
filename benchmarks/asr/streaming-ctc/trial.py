"""Matched fine-tuning on cached features. Each run starts at the released weights."""
import argparse
import hashlib
import json
from pathlib import Path
import random
from time import perf_counter

from safetensors.torch import load_file, save_file
import torch
from torch import nn
from torch.nn.utils.rnn import pad_sequence

from delay_ctc import delay_ctc, peak_first
from kikimimi import load_release


def batch(rows, features):
    parts = [features[r["name"]] for r in rows]
    lengths = torch.tensor([len(x) for x in parts])
    x = pad_sequence(parts, batch_first=True)
    return x, lengths, torch.arange(x.size(1))[None, :] < lengths[:, None]


def forward(model, x, mask):
    for block in model.blocks[-2:]:
        x = block(x, mask, model.look)
    return model.head(x)


def train(model, rows, features, args, out, objective=None, auxiliary=None):
    blocks = model.blocks[-2:]
    model.requires_grad_(False)
    blocks.requires_grad_(True).train()
    # Avoid changing statistics as a side effect of minibatch padding.
    for layer in blocks.modules():
        if isinstance(layer, nn.BatchNorm1d):
            layer.eval()
    model.head.requires_grad_(True)
    groups = [{"params": blocks.parameters()}, {"params": model.head.parameters()}]
    rates = [1e-5, 5e-5]
    if auxiliary is not None:
        groups.append({"params": auxiliary.parameters()})
        rates.append(.001)
    opt = torch.optim.AdamW(groups, weight_decay=.01)
    parameters = [p for group in opt.param_groups for p in group["params"]]
    rng = random.Random(args.seed)
    torch.manual_seed(args.seed)
    order = []
    trace = []
    start = perf_counter()
    seen = 0.
    with (out / "loss.jsonl").open("w") as log:
        for step in range(1, args.steps + 1):
            if len(order) < 8:
                order.extend(rng.sample(rows, len(rows)))
            selected, order = order[:8], order[8:]
            trace.extend(r["name"] for r in selected)
            seen += sum(r["seconds"] for r in selected)
            x, frames, mask = batch(selected, features)
            y = [torch.tensor(r["target"]) for r in selected]
            lengths = torch.tensor([len(v) for v in y])
            for group, lr in zip(opt.param_groups, rates, strict=True):
                group["lr"] = lr * min(1., step / 16)
            opt.zero_grad(set_to_none=True)
            logits = forward(model, x, mask)
            labels = pad_sequence(y, batch_first=True)
            if objective is None:
                loss = delay_ctc(logits, labels, frames, lengths, args.penalty)
                if args.pfr:
                    loss = loss + args.pfr * peak_first(logits, frames)
                value = (loss / lengths.clamp_min(1)).mean()
            else:
                value = objective(logits, labels, frames, lengths, selected)
            value.backward()
            norm = nn.utils.clip_grad_norm_(parameters, 1, error_if_nonfinite=True)
            opt.step()
            print(json.dumps(dict(step=step, objective=value.item(), norm=norm.item())), file=log, flush=True)
            if step % 40 == 0:
                print(step, round(perf_counter() - start, 2), flush=True)
    params = {k: v.detach() for k, v in model.named_parameters() if v.requires_grad}
    save_file(params, out / "updated.safetensors")
    if auxiliary is not None:
        save_file(auxiliary.state_dict(), out / "auxiliary.safetensors")
    config = dict(seed=args.seed, steps=args.steps, penalty=args.penalty, pfr=args.pfr, seconds=seen,
                  order_sha256=hashlib.sha256("\n".join(trace).encode()).hexdigest(),
                  parameters=sum(p.numel() for p in params.values()), wall=perf_counter() - start)
    (out / "config.json").write_text(json.dumps(config, indent=2))


@torch.inference_mode()
def predict(model, rows, features, out):
    model.eval()
    data = {}
    ordered = sorted(rows, key=lambda r: len(r["base"]))
    for pos in range(0, len(rows), 8):
        group = ordered[pos:pos + 8]
        x, frames, mask = batch(group, features)
        result = forward(model, x, mask).argmax(-1)
        for row, n, seq in zip(group, frames, result):
            data[row["name"]] = seq[:n].tolist()
    (out / "predictions.json").write_text(json.dumps(data))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--seed", type=int, required=True)
    p.add_argument("--steps", type=int, default=160)
    p.add_argument("--penalty", type=float, default=0.0, help="DP-CTC entry cost per frame")
    p.add_argument("--pfr", type=float, default=0.0, help="Peak-First weight at temperature 10")
    args = p.parse_args()
    torch.set_num_threads(2)
    torch.use_deterministic_algorithms(True)
    model = load_release(args.root)
    args.out.mkdir(parents=True, exist_ok=False)
    features, rows = {}, []
    for part in ("synthetic", "real"):
        features.update(load_file(args.root / f"{part}.safetensors"))
        rows.extend(json.loads((args.root / f"{part}.json").read_text()))
    train(model, [r for r in rows if r["split"] == "train"], features, args, args.out)
    predict(model, [r for r in rows if r["split"] != "train"], features, args.out)


if __name__ == "__main__":
    main()
