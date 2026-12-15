"""Fit only the Japanese output rows on the same 100 real recordings."""
import argparse
import json
from pathlib import Path
import unicodedata

from safetensors.torch import save_file
import torch
from torch import nn
from torch.nn import functional as F

from qwen_adapter import project
from qwen_ja_train import adjusted_logits, batch, examples, order_hash, schedule, tail, verify
from qwen_prefix import Recognizer


@torch.no_grad()
def cache(asr, rows, feats):
    tokens = torch.tensor(sorted({t for r in rows for t in [*r["target"], r["first"]]}))
    hidden, targets, index = [], [], {}
    offset = 0
    for start in range(0, len(rows), 8):
        chunk = rows[start:start+8]
        x, keep, y, _ = batch(chunk, feats, 0, "cpu")
        hidden.append(tail(asr.net.model, x).flatten(0, 1)[keep])
        targets.append(y)
        for row in chunk:
            size = len(row["target"])
            index[row["name"]] = torch.arange(offset, offset + size)
            offset += size
    x, y = torch.cat(hidden), torch.cat(targets)
    # The fixed mass represents every untrained output, including competition
    # with words not present in the 100 transcripts.
    base, mass, _, _ = project(x, asr.net.lm_head.weight, tokens)
    labels = torch.searchsorted(tokens, y)
    if not torch.equal(tokens[labels], y):
        raise ValueError("Missing target row")
    return x, base, mass, labels, tokens, index


def punctuation(text):
    return bool(text) and all(unicodedata.category(c).startswith("P") for c in text)


def train(cache_data, rows, seed, folder, reference, columns=None):
    x, base, mass, labels, tokens, by_name = cache_data
    batches = list(schedule(rows, seed))
    digest = order_hash(batches)
    if digest != json.loads((reference / "config.json").read_text())["order_sha256"]:
        raise ValueError("Changed order")
    if columns is not None:
        tokens = tokens[columns]
    delta = nn.Parameter(torch.zeros(len(tokens), x.shape[1]))
    opt = torch.optim.AdamW([delta], lr=5e-5, weight_decay=.01)
    folder.mkdir()
    with (folder / "loss.jsonl").open("x") as f:
        for step, selected in enumerate(batches, 1):
            parts = [by_name[r["name"]] for r in selected]
            ix = torch.cat(parts)
            weights = torch.cat([torch.full((len(k),), 1. / (len(k)*len(parts))) for k in parts])
            opt.param_groups[0]["lr"] = 5e-5 * min(1., step/16)
            opt.zero_grad(set_to_none=True)
            active = (base[ix] + F.linear(x[ix], delta) if columns is None else
                      adjusted_logits(base[ix], x[ix], columns, delta))
            logits = torch.cat([active, mass[ix, None]], 1)
            loss = (F.cross_entropy(logits, labels[ix], reduction="none") * weights).sum()
            loss.backward()
            norm = nn.utils.clip_grad_norm_([delta], 1., error_if_nonfinite=True)
            opt.step()
            print(json.dumps(dict(step=step, loss=loss.item(), norm=norm.item())), file=f)
            if step in (1, 40, 80, 160):
                print(folder, step, loss.item(), flush=True)
    info = dict(seed=seed, early=0, output_only=True, marks_only=columns is not None,
                parameters=delta.numel(), order_sha256=digest,
                seconds=sum(r["seconds"] for r in rows), output_rows=len(tokens), steps=len(batches))
    save_file(dict(tokens=tokens, delta=delta.detach()), folder / "update.safetensors")
    (folder / "config.json").write_text(json.dumps(info, indent=2))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("weights", type=Path)
    p.add_argument("root", type=Path)
    p.add_argument("accuracy", type=Path)
    p.add_argument("--seeds", type=int, nargs="+", default=[42])
    p.add_argument("--marks-only", action="store_true")
    args = p.parse_args()
    rows, feats = examples(args.root, 100)
    asr = Recognizer(args.weights, device="cpu", threads=3)
    verify(asr, rows, feats)
    data = cache(asr, rows, feats)
    columns = None
    label = "output"
    if args.marks_only:
        label = "marks"
        symbols = [asr.decode([token]) for token in data[4].tolist()]
        columns = torch.tensor([i for i, symbol in enumerate(symbols) if punctuation(symbol)])
        if not len(columns):
            raise ValueError("No punctuation in training set")
        print("Updated symbols", [symbols[i] for i in columns.tolist()], flush=True)
    for seed in args.seeds:
        train(data, rows, seed, args.root / f"{label}-{seed}", args.accuracy / f"real100-{seed}", columns)
