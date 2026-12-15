"""Training-only next-kana prediction on reference-aligned causal CTC states."""
import argparse
import json
from pathlib import Path

import torch
from torch import nn
from torch.nn import functional as F
from torchaudio.functional import forced_align

from kikimimi import load_release
from real100 import training_set
from trial import train, forward


def entries(path, target):
    """First frame of each token. A blank separates adjacent equal labels."""
    starts = (path != 0) & (path != F.pad(path[:-1], (1, 0)))
    if path[starts].tolist() != target:
        raise ValueError("Alignment disagrees with the training transcript")
    return starts.nonzero().flatten()


@torch.no_grad()
def align(model, rows, features):
    aligned = {}
    for r in rows:
        x = features[r["name"]][None]
        logits = forward(model, x, torch.ones(x.shape[:2], dtype=torch.bool))
        path, _ = forced_align(logits.log_softmax(-1), torch.tensor([r["target"]], dtype=torch.int32))
        aligned[r["name"]] = entries(path[0], r["target"])
    return aligned


def future_loss(hidden, heads, starts, labels):
    terms = []
    for offset, head in enumerate(heads, 1):
        xs = [x[pos[:-offset]] for x, pos in zip(hidden, starts)]
        ys = [y[offset:len(pos)] for y, pos in zip(labels, starts)]
        if any(len(x) for x in xs):
            terms.append(F.cross_entropy(head(torch.cat(xs)), torch.cat(ys)))
    return torch.stack(terms).mean() if terms else hidden.sum() * 0.


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--ahead", type=int, choices=(0, 1, 2), default=2)
    p.add_argument("--weight", type=float, default=.1)
    p.add_argument("--real-count", type=int, choices=(0, 50, 100), default=0)
    p.set_defaults(penalty=0., pfr=0., steps=160)
    args = p.parse_args()
    torch.set_num_threads(2)
    torch.use_deterministic_algorithms(True)
    model = load_release(args.root)
    data, features = training_set(args.root, args.real_count)
    positions = align(model, data, features) if args.ahead else {}
    torch.manual_seed(args.seed)
    heads = nn.ModuleList([nn.Linear(model.head.in_features, model.head.out_features)
                           for _ in range(args.ahead)])
    captured = []
    hook = model.head.register_forward_pre_hook(lambda _, a: captured.append(a[0])) if heads else None

    def objective(logits, labels, sizes, lengths, rows):
        loss = F.ctc_loss(logits.log_softmax(-1).transpose(0, 1), labels, sizes, lengths)
        if heads:
            hidden = captured.pop()
            starts = [positions[r["name"]] for r in rows]
            loss = loss + args.weight * future_loss(hidden, heads, starts, labels)
        return loss

    args.out.mkdir()
    (args.out / "settings.json").write_text(json.dumps(vars(args), default=str, indent=2))
    train(model, data, features, args, args.out, objective, heads if heads else None)
    if hook is not None:
        hook.remove()


if __name__ == "__main__":
    main()
