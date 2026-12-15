"""T1 emit/hold classifier, T2 full-text LoRA and T3 joint LSP training."""
import argparse
import json
from pathlib import Path
import random
import time

from safetensors.torch import load_file, save_file
import torch
from torch import nn
from torch.nn import functional as F
from torch.nn.utils.rnn import pad_sequence

from qwen_prefix import Recognizer


def projections(net):
    for i, block in enumerate(net.model.layers[-4:]):
        for name in ("q_proj", "v_proj"):
            yield f"{i}.{name}", block.self_attn, name


class LoRA(nn.Module):
    def __init__(self, base):
        super().__init__()
        self.base = base
        self.a = nn.Linear(base.in_features, 8, bias=False, device=base.weight.device)
        self.b = nn.Linear(8, base.out_features, bias=False, device=base.weight.device)
        nn.init.zeros_(self.b.weight)

    def forward(self, x):
        return self.base(x) + self.b(self.a(x))*2


def attach(net):
    net.requires_grad_(False)
    learn = {}
    for key, layer, name in projections(net):
        branch = LoRA(getattr(layer, name))
        setattr(layer, name, branch)
        learn[key+".a"] = branch.a.weight
        learn[key+".b"] = branch.b.weight
    if sum(p.numel() for p in learn.values()) != 229376:
        raise ValueError("Unexpected 1.7B projection sizes")
    return learn


@torch.no_grad()
def merge(net, path):
    weights = load_file(path, device=str(net.lm_head.weight.device))
    gate = None
    if "gate.weight" in weights:
        gate = {k: weights.pop("gate."+k) for k in ("weight", "bias")}
    if weights:
        for key, layer, name in projections(net):
            current = getattr(layer, name)
            if isinstance(current, LoRA):
                current = current.base
                setattr(layer, name, current)
            current.weight.addmm_(weights.pop(key+".b"), weights.pop(key+".a"), alpha=2)
    if weights:
        raise ValueError("Unknown update")
    return gate


def body(decoder, x):
    positions = torch.arange(x.size(1), device=x.device)
    pos = decoder.rotary_emb(x, positions[None, None, :].expand(3, x.size(0), -1))
    for block in decoder.layers[-4:]:
        x = block(x, position_embeddings=pos, attention_mask=None, cache_position=positions, use_cache=False)
    return decoder.norm(x)


def read(folder, take, gate_only):
    dataset = []
    for i in range(take):
        raw = json.loads((folder / f"{i:03d}.json").read_text())
        store = load_file(folder / f"{i:03d}.safetensors")
        groups = dict(full=[], stable=[], hold=[])
        for sample in raw["samples"]:
            k, j, kind = (sample[s] for s in ("k", "j", "group"))
            tokens = raw["target"][:k] + [151645 if kind == "full" else -100]
            h = store[f"h{j}"]
            x = None if gate_only else store[f"x{j}"]
            if len(h) != len(tokens) or (x is not None and len(x) != sample["prompt"] + k):
                raise ValueError("Misaligned text")
            groups[kind].append((x, h, tokens, kind))
        if len(groups["full"]) != 1:
            raise ValueError("Each recording needs exactly one final")
        dataset.append(groups)
    return dataset


def first_character_data(folder, take, weights):
    """T1b uses the actual display unit of the early probes. No body training."""
    from transformers import Qwen2TokenizerFast
    from qwen_adapter import leading
    tok = Qwen2TokenizerFast.from_pretrained(weights, fix_mistral_regex=True)
    parents = []
    for i in range(take):
        raw = json.loads((folder / f"{i:03d}.json").read_text())
        tensors = load_file(folder / f"{i:03d}.safetensors")
        expected = leading(tok.decode(raw["target"]))[:1]
        examples = []
        for point in raw["samples"][:-1]:
            if point["stop"] not in (80*16, 320*16, 640*16):
                continue
            token = point["verified"][0]
            first = leading(tok.decode([token], skip_special_tokens=True))[:1]
            kind = "emit" if first and first == expected else "hold"
            examples.append((None, tensors[f"h{point['j']}"][:1], [-100], kind))
        if len(examples) != 3:
            raise ValueError("Missing first character training time")
        parents.append(dict(probe=examples))
    return parents


def schedule(parents, mode, steps, seed):
    # Cycle through shuffled parents, then draw a time point inside the parent.
    kinds = {"t1": ["stable"]*4 + ["hold"]*4, "t1b": ["probe"]*8, "t2": ["full"]*8,
             "t3": ["full"]*4 + ["stable"]*2 + ["hold"]*2}[mode]
    rng = random.Random(seed)
    pools = {k: [p[k] for p in parents if p[k]] for k in set(kinds)}
    if any(not pool for pool in pools.values()):
        raise ValueError("Missing LSP label class")
    queues = {k: [] for k in pools}
    for _ in range(steps):
        batch = []
        for k in kinds:
            if not queues[k]:
                queues[k] = rng.sample(pools[k], len(pools[k]))
            batch.append(rng.choice(queues[k].pop()))
        yield batch


def targets(tokens, kind):
    # The final EOS participates in CE only. No WAIT target on final audio.
    if kind == "emit":
        return tokens, [1]
    return tokens, ([-100]*len(tokens) if kind == "full" else [1]*(len(tokens)-1) + [0])


def forward(rows, net, gate, device):
    ys, waits = zip(*(targets(y, kind) for x, h, y, kind in rows))
    y = torch.tensor(sum(ys, []), device=device)
    w = torch.tensor(sum(waits, []), device=device)
    if net is None:
        h = torch.cat([row[1] for row in rows]).to(device)
    else:
        x = pad_sequence([row[0] for row in rows], batch_first=True).to(device)
        states = body(net.model, x)
        h = torch.cat([states[i, len(r[0])-len(r[2]):len(r[0])] for i, r in enumerate(rows)])
    ce = bce = h.new_zeros(())
    if net is not None:
        scores = net.lm_head(h)
        ce = F.cross_entropy(scores, y, reduction="sum") / (y != -100).sum().clamp_min(1)
    if gate is not None:
        logits = gate(F.layer_norm(h, h.shape[-1:])).flatten()
        loss = F.binary_cross_entropy_with_logits(logits, w.clamp_min(0).float(), reduction="none")
        bce = (loss * (w >= 0)).sum() / (w >= 0).sum().clamp_min(1)
    return ce, bce


@torch.no_grad()
def check(net, rows, device, original=False):
    x = pad_sequence([r[0] for r in rows], batch_first=True).to(device)
    h = body(net.model, x)
    selected = torch.cat([h[i, len(r[0])-len(r[2]):len(r[0])] for i, r in enumerate(rows)])
    if original:
        expected = torch.cat([r[1] for r in rows]).to(device)
        delta = float((selected-expected).abs().max())
        if not torch.equal(net.lm_head(expected).argmax(-1), net.lm_head(selected).argmax(-1)):
            raise ValueError("Zero update changed baseline tokens")
        cut = x.size(1)//2
        x[:, cut:] = 0
        changed = body(net.model, x)
        torch.testing.assert_close(changed[:, :cut], h[:, :cut], rtol=0, atol=1e-6)
        print("Frozen argmax and causality OK, max hidden delta", delta, flush=True)
    return net.lm_head(selected).argmax(-1)


def fit(weights, cache, output, mode, steps, n, seed):
    output.mkdir()
    torch.set_num_threads(2)
    parents = first_character_data(cache, n, weights) if mode == "t1b" else read(cache, n, mode == "t1")
    asr = None if mode in ("t1", "t1b") else Recognizer(weights)
    net = asr.net if asr else None
    device = asr.device if asr else "cpu"
    torch.manual_seed(seed)
    trainable = attach(net) if net is not None else {}
    groups = [dict(params=list(trainable.values()), lr=.0001)] if trainable else []
    gate = None
    if mode != "t2":
        gate = nn.Linear(2048, 1, device=device)
        groups.append(dict(params=list(gate.parameters()), lr=.001))
        trainable.update({"gate."+k: v for k, v in gate.named_parameters()})
    opt = torch.optim.AdamW(groups, weight_decay=.01)
    if net is not None:
        probe = [p["full"][0] for p in parents[:2]]
        check(net, probe, device, True)
    t = time.perf_counter()
    warmup = max(1, round(steps*.05))
    with (output / "loss.jsonl").open("x") as f:
        for step, batch in enumerate(schedule(parents, mode, steps, seed), 1):
            factor = min(step/warmup, (steps-step+1)/(steps-warmup+1))
            for group in opt.param_groups:
                group["lr"] = (.001 if gate is not None and group is opt.param_groups[-1]
                               else .0001) * factor
            opt.zero_grad(set_to_none=True)
            ce, wait = forward(batch, net, gate, device)
            loss = ce + (.2 if mode == "t3" else 1.) * wait
            loss.backward()
            norm = nn.utils.clip_grad_norm_(list(trainable.values()), 1., error_if_nonfinite=True)
            opt.step()
            if step == 1 and net is not None:
                if any(p.grad is not None for p in net.parameters() if not p.requires_grad):
                    raise ValueError("Backbone gradient")
            metrics = dict(step=step, ce=ce.item(), wait=wait.item(), norm=norm.item(),
                           elapsed=time.perf_counter()-t)
            print(json.dumps(metrics), file=f, flush=True)
            if step % 40 == 0 or step == steps:
                path = output / f"{step}.safetensors"
                save_file({k: v.detach() for k, v in trainable.items()}, path)
            if step in (1, 5, 20, steps) or step % 40 == 0:
                print(mode, metrics, flush=True)
    if net is not None:
        expected = check(net, probe, device)
        merge(net, path)
        if not torch.equal(check(net, probe, device), expected):
            raise ValueError("Reloaded merge changed output tokens")
    info = dict(seed=seed, n=n, steps=steps, mode=mode, parameters=sum(p.numel() for p in trainable.values()),
                peak_mib=torch.cuda.max_memory_allocated()/2**20 if net is not None else 0)
    (output / "config.json").write_text(json.dumps(info))
    print(info, flush=True)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("weights", "cache", "output"):
        p.add_argument(name, type=Path)
    p.add_argument("mode", choices=("t1", "t1b", "t2", "t3"))
    p.add_argument("--steps", type=int, default=160)
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--seed", type=int, default=42)
    a = p.parse_args()
    fit(a.weights, a.cache, a.output, a.mode, a.steps, a.limit, a.seed)
