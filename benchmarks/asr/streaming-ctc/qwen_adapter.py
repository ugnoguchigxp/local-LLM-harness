"""Fit a Japanese first-token adapter to a frozen Qwen3-ASR output projection."""
import argparse
import json
from pathlib import Path
import unicodedata

from safetensors import safe_open
from safetensors.torch import load_file, save_file
import torch
from torch import nn
from torch.nn import functional as F

from fleurs_data import references


def leading(text):
    text = unicodedata.normalize("NFKC", text)
    return next((text[i:] for i, c in enumerate(text) if c.isalnum()), "")


def dataset(data, folder, split, tok, wait):
    config = json.loads((folder / "config.json").read_text())
    if config["split"] != split or config["save"] != wait:
        raise ValueError("Incompatible prefix features")
    ref = references(data, split)
    rows = [json.loads(line) for line in (folder / "first.jsonl").read_text().splitlines()]
    expected = config["limit"] if split == "train" and config["limit"] else len(ref)
    if len(rows) != expected or len(set(r["name"] for r in rows)) != expected:
        raise ValueError("Incomplete panel")
    x = load_file(folder / "hidden.safetensors")["hidden"]
    if len(x) != len(rows):
        raise ValueError("Some speakers did not trigger VAD")
    baseline = [next(p["token"] for p in r["results"] if p["wait"] == wait) for r in rows]
    text = [leading(ref[r["name"]]) for r in rows]
    targets = [tok.encode(t, add_special_tokens=False)[0] for t in text]
    return x, torch.tensor(baseline), torch.tensor(targets), text


@torch.no_grad()
def project(x, weight, selected):
    # Aggregate the exact mass of the full unmodified vocabulary into one
    # competing logit for training. Retain its max and index for inference.
    parts = []
    for batch in x.split(64):
        logits = F.linear(batch, weight)
        base = logits[:, selected]
        logits[:, selected] = -torch.inf
        scores, ids = logits.max(-1)
        parts.append((base, torch.logsumexp(logits, -1), scores, ids))
    return [torch.cat(v) for v in zip(*parts)]


def predict(logits, tokens, other_scores, other_ids):
    scores, ids = logits.max(-1)
    return torch.where(scores > other_scores, tokens[ids], other_ids)


def trial(root, data, tok, weight, size, prefix):
    train, dev = data
    n = min(size, len(train[0]))
    y = train[2][:n]
    tokens, label = y.unique(sorted=True, return_inverse=True)
    x = torch.cat([train[0][:n], dev[0]])
    base, mass, other_scores, other_ids = [
        t.cpu() for t in project(x.to(weight.device), weight, tokens.to(weight.device))]
    original = predict(base, tokens, other_scores, other_ids)
    if train[1] is not None:
        check = torch.cat([train[1][:n], dev[1]])
        print("baseline matches", (original == check).sum().item(), len(check), flush=True)
        if not torch.equal(original, check):
            raise ValueError("Reconstructed logits disagree with the GPU predictions")
    x = F.layer_norm(x, x.shape[-1:])

    def hits(ids, ref):
        return sum(leading(tok.decode([i], skip_special_tokens=True))[:1] == t[:1]
                   for i, t in zip(ids.tolist(), ref, strict=True))

    report = dict(train=n, tokens=len(tokens), baseline=hits(original[n:], dev[3]), runs=[])
    for seed in (42, 73, 2026):
        torch.manual_seed(seed)
        delta = nn.Sequential(nn.Linear(x.size(1), 16, bias=False), nn.Linear(16, len(tokens), bias=False))
        nn.init.zeros_(delta[1].weight)
        opt = torch.optim.AdamW(delta.parameters(), lr=.003, weight_decay=.01)
        for _ in range(4):
            for ix in torch.randperm(n).split(32):
                adjusted = base[ix] + delta(x[ix])
                logits = torch.cat([adjusted, mass[ix, None]], 1)
                loss = F.cross_entropy(logits, label[ix])
                opt.zero_grad(set_to_none=True)
                loss.backward()
                nn.utils.clip_grad_norm_(delta.parameters(), 1., error_if_nonfinite=True)
                opt.step()
        with torch.no_grad():
            ids = predict(base + delta(x), tokens, other_scores, other_ids)
        save_file(dict(**delta.state_dict(), tokens=tokens), root / f"{prefix}adapter-{n}-{seed}.safetensors")
        report["runs"].append(dict(seed=seed, train_hits=hits(ids[:n], train[3][:n]),
                                   dev_hits=hits(ids[n:], dev[3]), dev_tokens=ids[n:].tolist()))
    (root / f"{prefix}tuning-{n}.json").write_text(json.dumps(report))
    print(n, len(tokens), report["baseline"], [(r["train_hits"], r["dev_hits"]) for r in report["runs"]])


if __name__ == "__main__":
    from transformers import Qwen2TokenizerFast

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("root", type=Path)
    p.add_argument("--big", type=Path, help="1.7B checkpoint for the 64 ms trial")
    args = p.parse_args()
    torch.set_num_threads(4)
    weights = args.big or args.root / "small"
    tok = Qwen2TokenizerFast.from_pretrained(weights, fix_mistral_regex=True)
    if set(references(args.data, "dev").values()) & set(references(args.data, "train").values()):
        raise ValueError("Shared transcript")
    folders = ("big-train", "big-extra") if args.big else ("small-train", "small-dev")
    data = [dataset(args.data, args.root / folder, split, tok, 64 if args.big else 32)
            for folder, split in zip(folders, ("train", "dev"), strict=True)]
    shard = "model.safetensors"
    if args.big:
        shard = json.loads((weights / "model.safetensors.index.json").read_text())["weight_map"]["thinker.lm_head.weight"]
    with safe_open(weights / shard, framework="pt", device="cpu") as f:
        weight = f.get_tensor("thinker.lm_head.weight").float()
    for n in (100, len(data[0][0])):
        trial(args.root, data, tok, weight, n, "big-" if args.big else "")
