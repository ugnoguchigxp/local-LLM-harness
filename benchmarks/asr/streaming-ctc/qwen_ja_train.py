"""Matched FP32 updates of Qwen3-ASR-0.6B's last two decoder blocks and output rows."""
import argparse
import hashlib
import json
from pathlib import Path
import random
import time

import torch
from torch import nn
from torch.nn import functional as F
from torch.nn.utils.rnn import pad_sequence
from safetensors.torch import load_file, save_file

from qwen_prefix import Recognizer


def schedule(rows, seed, steps=160):
    rng = random.Random(seed)
    order = []
    for _ in range(steps):
        if len(order) < 8:
            order.extend(rng.sample(rows, len(rows)))
        yield order[:8]
        order = order[8:]


def order_hash(batches):
    trace = [row["name"] for batch in batches for row in batch]
    return hashlib.sha256("\n".join(trace).encode()).hexdigest()


def tail(decoder, x):
    # Right padding is entirely in the future of each valid position.
    positions = torch.arange(x.size(1), device=x.device)
    pos = decoder.rotary_emb(x, positions[None, None, :].expand(3, x.size(0), -1))
    for block in decoder.layers[-2:]:
        x = block(x, position_embeddings=pos, attention_mask=None, cache_position=positions, use_cache=False)
    return decoder.norm(x)


def adjusted_logits(logits, hidden, tokens, delta):
    # Only output scores change. Never mutate tied input embeddings.
    return logits.index_add(-1, tokens, F.linear(hidden, delta))


def apply_update(asr, folder):
    net = asr.net
    params = load_file(folder / "update.safetensors", device=str(asr.device))
    tokens, delta = params.pop("tokens"), params.pop("delta")
    if params:
        net.model.layers[-2:].load_state_dict(params, strict=True)
    elif not json.loads((folder / "config.json").read_text()).get("output_only"):
        raise ValueError("Missing decoder weights")
    return net.lm_head.register_forward_hook(
        lambda _, inputs, logits: adjusted_logits(logits, inputs[0], tokens, delta))


def examples(root, count):
    rows = []
    feats = {}
    for part, n in (("synth", 100-count), ("real", count)):
        if n:
            rows.extend(json.loads((root / f"{part}.json").read_text())[:n])
            for key, value in load_file(root / f"{part}.safetensors").items():
                # The check tensors belong to the first example of each source.
                feats.setdefault(key, value)
    if len(rows) != 100 or len({r["name"] for r in rows}) != 100:
        raise ValueError("Expected 100 different recordings")
    return rows, feats


def batch(rows, feats, early, device):
    xs, ys, weights = [], [], []
    for row in rows:
        for ms in ([0, 128, 320] if early else [0]):
            x = feats[f"{row['name']}/{ms}"]
            y = row["target"] if not ms else [row["first"]]
            if not 0 < len(y) <= len(x):
                raise ValueError("Invalid teacher alignment")
            xs.append(x)
            ys.append(torch.tensor([-100] * (len(x)-len(y)) + y))
            weights.extend([(early / 2 if ms else 1.) / (len(rows)*len(y))] * len(y))
    x = pad_sequence(xs, batch_first=True)
    y = pad_sequence(ys, batch_first=True, padding_value=-100)
    keep = torch.nonzero(y.flatten() != -100).flatten()
    return x.to(device), keep.to(device), y.flatten()[keep].to(device), torch.tensor(weights, device=device)


@torch.no_grad()
def verify(asr, rows, feats):
    for ms in (0, 128, 320):
        x = feats[f"{rows[0]['name']}/{ms}"].to(asr.device)
        padded = F.pad(x, (0, 0, 0, 9), value=1.)
        got = tail(asr.net.model, padded[None])[0, :len(x)].cpu()
        expected = feats[f"check/{ms}"]
        print("tail check", ms, (got-expected).abs().max().item(), flush=True)
        torch.testing.assert_close(got, expected, atol=.001, rtol=.001)


def train(asr, folder, rows, feats, seed, early, reference):
    batches = list(schedule(rows, seed))
    digest = order_hash(batches)
    if digest != json.loads((reference / "config.json").read_text())["order_sha256"]:
        raise ValueError("Training order differs from the earlier trial")
    net, device = asr.net, asr.device
    net.requires_grad_(False)
    verify(asr, rows, feats)
    blocks = net.model.layers[-2:].requires_grad_(True)
    tokens = sorted({t for row in rows for t in [*row["target"], row["first"]]})
    tokens = torch.tensor(tokens, device=device)
    delta = nn.Parameter(torch.zeros(len(tokens), net.lm_head.in_features, device=device))
    rates = (1e-5, 5e-5)
    opt = torch.optim.AdamW([{"params": blocks.parameters()}, {"params": [delta]}], weight_decay=.01)
    parameters = list(blocks.parameters()) + [delta]
    torch.manual_seed(seed)
    folder.mkdir()
    start = time.perf_counter()
    with (folder / "loss.jsonl").open("x") as f:
        for step, selected in enumerate(batches, 1):
            x, keep, y, weights = batch(selected, feats, early, device)
            for group, lr in zip(opt.param_groups, rates, strict=True):
                group["lr"] = lr * min(1., step / 16)
            opt.zero_grad(set_to_none=True)
            h = tail(net.model, x).flatten(0, 1).index_select(0, keep)
            scores = adjusted_logits(net.lm_head(h), h, tokens, delta)
            loss = (F.cross_entropy(scores, y, reduction="none") * weights).sum()
            loss.backward()
            norm = nn.utils.clip_grad_norm_(parameters, 1., error_if_nonfinite=True)
            opt.step()
            print(json.dumps(dict(step=step, loss=loss.item(), norm=norm.item())), file=f, flush=True)
            if step in (1, 5, 20, 40, 80, 120, 160):
                print(folder, step, round(loss.item(), 3), round(time.perf_counter()-start, 2), flush=True)
    info = dict(seed=seed, early=early, order_sha256=digest, parameters=sum(p.numel() for p in parameters),
                seconds=sum(r["seconds"] for r in rows), output_rows=len(tokens), steps=len(batches))
    save_file(dict(**blocks.state_dict(), tokens=tokens, delta=delta.detach()), folder / "update.safetensors")
    (folder / "config.json").write_text(json.dumps(info, indent=2))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("weights", type=Path)
    p.add_argument("root", type=Path)
    p.add_argument("round100", type=Path)
    p.add_argument("accuracy", type=Path)
    p.add_argument("name")
    p.add_argument("--seeds", nargs="+", type=int, default=[42, 73, 2026])
    p.add_argument("--real", type=int, choices=(0, 50, 100), default=0)
    p.add_argument("--early", type=float, default=0.)
    args = p.parse_args()
    asr = Recognizer(args.weights)
    original = {k: v.detach().cpu().clone() for k, v in asr.net.model.layers[-2:].state_dict().items()}
    rows, feats = examples(args.root, args.real)
    for seed in args.seeds:
        asr.net.model.layers[-2:].load_state_dict(original)
        ref = args.accuracy / f"real{args.real}-{seed}" if args.real else args.round100 / f"ctc-{seed}"
        train(asr, args.root / f"{args.name}-{seed}", rows, feats, seed, args.early, ref)
