"""Small RNN-T ablation initialized from the same Japanese CTC acoustic weights."""
import argparse
import hashlib
import json
from pathlib import Path
import random

from safetensors.torch import load_file, save_file
import torch
from torch import nn
from torch.nn.utils.rnn import pad_sequence
from torchaudio.functional import rnnt_loss

from kikimimi import load_release
from panel_eval import report
from round100 import panels
from trial import batch, forward


class Predictor(nn.Module):
    def __init__(self, classes):
        super().__init__()
        self.embedding = nn.Embedding(classes, 32)
        self.gru = nn.GRU(32, 64, batch_first=True)
        self.bias = nn.Linear(64, classes)
        self.previous = nn.Embedding(classes, classes)
        # Bootstrap from CTC spikes. A learned last-label bias discourages
        # looping on the same spike. Blank is also the start symbol here.
        with torch.no_grad():
            self.previous.weight.zero_()
            self.previous.weight.diagonal()[1:].fill_(-12)
            self.bias.weight.zero_()
            self.bias.bias.zero_()

    def forward(self, ids, state=None):
        hidden, state = self.gru(self.embedding(ids), state)
        return self.bias(hidden) + self.previous(ids), state


def fastemit(logits, targets, frames, lengths, coefficient):
    """Yu et al., Eqs. 11-12. Scale label edges before the log-softmax backward."""
    logp = logits.log_softmax(-1)
    if coefficient:
        def scale(grad):
            grad = grad.clone()
            grad[..., 1:] *= 1 + coefficient
            return grad

        logp.register_hook(scale)
    return rnnt_loss(logp, targets.int(), frames.int(), lengths.int(), blank=0,
                     fused_log_softmax=False, reduction="none")


def fit(args, model, predictor):
    rows = panels(args.root)["train"]
    features = load_file(args.root / "synthetic.safetensors")
    model.requires_grad_(False)
    layers = model.blocks[-2:].requires_grad_(True).train()
    for m in layers.modules():
        if isinstance(m, nn.BatchNorm1d):
            m.eval()
    model.head.requires_grad_(True)
    params = [list(m.parameters()) for m in (layers, model.head, predictor)]
    opt = torch.optim.AdamW([dict(params=group) for group in params], weight_decay=.01)
    rng = random.Random(args.seed)
    torch.manual_seed(args.seed)
    order, trace, history = [], [], []
    for step in range(1, args.steps + 1):
        if len(order) < 8:
            order.extend(rng.sample(rows, len(rows)))
        selected, order = order[:8], order[8:]
        trace.extend(r["name"] for r in selected)
        x, sizes, mask = batch(selected, features)
        targets = [torch.tensor(r["target"]) for r in selected]
        lengths = torch.tensor(list(map(len, targets)))
        labels = pad_sequence(targets, batch_first=True)
        for group, lr in zip(opt.param_groups, [1e-5, 5e-5, .001]):
            group["lr"] = lr * min(1., step / 16)
        opt.zero_grad(set_to_none=True)
        acoustic = forward(model, x, mask)
        prediction, _ = predictor(nn.functional.pad(labels, (1, 0)))
        joint = acoustic[:, :, None, :] + prediction[:, None, :, :]
        value = (fastemit(joint, labels, sizes, lengths, args.coefficient) / lengths).mean()
        value.backward()
        nn.utils.clip_grad_norm_([p for group in params for p in group], 1, error_if_nonfinite=True)
        opt.step()
        history.append(value.item())
        if step % 40 == 0:
            print(step, value.item(), flush=True)
    save_file({k: v.detach() for k, v in model.named_parameters() if v.requires_grad},
              args.out / "updated.safetensors")
    save_file(predictor.state_dict(), args.out / "predictor.safetensors")
    config = dict(seed=args.seed, coefficient=args.coefficient, steps=args.steps, loss=history,
                  order_sha256=hashlib.sha256("\n".join(trace).encode()).hexdigest(),
                  predictor_parameters=sum(p.numel() for p in predictor.parameters()))
    (args.out / "config.json").write_text(json.dumps(config))


def greedy(acoustic, sizes, predictor):
    """Batched label-synchronous greedy RNN-T, capped at three emissions per frame."""
    batch_size, steps, _ = acoustic.shape
    paths = [[[] for _ in range(n)] for n in sizes.tolist()]
    bias, state = predictor(torch.zeros(batch_size, 1, dtype=torch.long))
    bias = bias[:, 0]
    for t in range(steps):
        active = (sizes > t).nonzero().flatten()
        for _ in range(3):
            ids = (acoustic[active, t] + bias[active]).argmax(-1)
            active = active[ids != 0]
            if not active.numel():
                break
            labels = ids[ids != 0]
            for i, c in zip(active.tolist(), labels.tolist()):
                paths[i][t].append(c)
            output, new_state = predictor(labels[:, None], state[:, active])
            bias[active] = output[:, 0]
            state[:, active] = new_state
    return paths


@torch.inference_mode()
def evaluate(args, model, predictor):
    model.eval()
    predictor.eval()
    records = json.loads((args.root / "windows.json").read_text())
    cache = load_file(args.root / "windows.safetensors")
    windows = sorted([w for r in records for w in r["windows"]], key=lambda w: w["end"] - w["start"])
    paths = {}
    for i in range(0, len(windows), 64):
        subset = windows[i:i + 64]
        x, sizes, mask = batch(subset, cache)
        acoustic = forward(model, x, mask)
        for w, path in zip(subset, greedy(acoustic, sizes, predictor)):
            paths[w["name"]] = path
    report(args.root, args.out.name, records, paths, transducer=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--seed", type=int, default=42)
    p.add_argument("--steps", type=int, default=160)
    p.add_argument("--coefficient", type=float, default=0.)
    args = p.parse_args()
    torch.set_num_threads(2)
    torch.manual_seed(args.seed)
    model = load_release(args.root)
    predictor = Predictor(model.head.out_features)
    args.out.mkdir()
    fit(args, model, predictor)
    evaluate(args, model, predictor)
