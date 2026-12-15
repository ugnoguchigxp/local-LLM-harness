"""Fit a Japanese language-token residual on frozen Qwen3-ASR hidden states."""
import argparse
from contextlib import contextmanager
import json
from pathlib import Path

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F
from safetensors.torch import load_file, save_file

from qwen_prefix import Recognizer


LANGUAGE, JAPANESE, CHINESE, TAG = 11528, 10769, 8453, 151704


@torch.inference_mode()
def extract(asr, source, wait, out):
    with np.load(source) as data:
        names = data["keys"].tolist()
        pcm = data["audio"][:, :(256 + wait) * 16]
    batches = []
    for start in range(0, len(pcm), 24):
        buf = list(pcm[start:start+24])
        inp = asr.processor(text=[asr.prompt] * len(buf), audio=buf, padding=True, return_tensors="pt")
        if not inp.attention_mask.all() or inp.input_ids[0, -3:].tolist() != [LANGUAGE, JAPANESE, TAG]:
            raise ValueError("Expected a Japanese prompt with unpadded equal-length clips")
        # Under causal attention position -3 sees only the auto prompt and
        # 'language'. It cannot see Japanese or the transcription delimiter.
        logits, h, _ = asr.prefill(inp.to(asr.device).to(torch.float32), keep=4)
        tag_scores = logits[:, -3].clone()
        ja = tag_scores[:, JAPANESE].clone()
        tag_scores[:, JAPANESE] = -torch.inf
        other, alternative = tag_scores.max(-1)
        batches.append(dict(h=h[:, -3].cpu(), margin=(ja - other).cpu(),
                            odds=(ja - torch.logsumexp(tag_scores, -1)).cpu(),
                            language=logits[:, -4].argmax(-1).cpu(), alternative=alternative.cpu(),
                            first=logits[:, -1].argmax(-1).cpu()))
    path = out / f"{source.stem}-{wait}"
    saved = {k: torch.cat([b[k] for b in batches]).contiguous() for k in batches[0]}
    save_file(saved, path.with_suffix(".safetensors"))
    path.with_suffix(".json").write_text(json.dumps(names))
    print(path.stem, len(names), (saved["language"] == LANGUAGE).sum().item(),
          (saved["margin"] > 0).sum().item(), flush=True)


def fit(x, odds, labels, weight, seed):
    torch.manual_seed(seed)
    layer = nn.Linear(x.shape[1], 1)
    nn.init.zeros_(layer.weight)
    nn.init.constant_(layer.bias, -1.)
    opt = torch.optim.AdamW(layer.parameters(), lr=.001, weight_decay=.01)
    for _ in range(4):
        for ids in torch.randperm(len(labels)).split(32):
            updated = odds[ids] + F.softplus(layer(x[ids]).flatten())
            loss = F.binary_cross_entropy_with_logits(updated, labels[ids], pos_weight=x.new_tensor(weight))
            opt.zero_grad(set_to_none=True)
            loss.backward()
            torch.nn.utils.clip_grad_norm_(layer.parameters(), 1., error_if_nonfinite=True)
            opt.step()
    return layer.eval()


def train(out):
    data = [load_file(out / f"train-{lang}-320.safetensors") for lang in ("ja", "cmn")]
    x = torch.cat([d["h"] for d in data])
    x = F.layer_norm(x, x.shape[-1:])
    target = torch.cat([torch.full_like(d["odds"], y) for d, y in zip(data, (1., 0.), strict=True)])
    odds = torch.cat([d["odds"] for d in data])
    for weight in (1, 4):
        for seed in (42, 73, 2026):
            layer = fit(x, odds, target, weight, seed)
            save_file(layer.state_dict(), out / f"boost-{weight}-{seed}.safetensors")


def train_japanese(out):
    data = load_file(out / "train-ja-320.safetensors")
    x = F.layer_norm(data["h"], data["h"].shape[-1:])
    for seed in (42, 73, 2026):
        layer = fit(x, data["odds"], torch.ones_like(data["odds"]), 1, seed)
        save_file(layer.state_dict(), out / f"boost-ja-{seed}.safetensors")


def adjustment(hidden, state):
    x = F.layer_norm(hidden, hidden.shape[-1:])
    return F.softplus(F.linear(x, state["weight"], state["bias"])).squeeze(-1)


@contextmanager
def boost_language(head, state):
    """Only for auto language generation with greedy, cached decoding."""
    eligible = None

    def adjust(_module, inputs, scores):
        nonlocal eligible
        if scores.size(1) > 1:
            # A new prompt starts a new decision. Never edit a transcript token.
            eligible = scores[:, -1].argmax(-1) == LANGUAGE
        elif eligible is not None:
            scores[:, -1, JAPANESE] += eligible * adjustment(inputs[0][:, -1], state)
            eligible = None
        return scores

    hook = head.register_forward_hook(adjust)
    try:
        yield
    finally:
        hook.remove()


def verify(args, asr):
    from qwen_language import measure

    wait = 80 if args.short_panel else 320
    with np.load(args.panel / "dev-ja.npz") as samples:
        audio = samples["audio"][:, :(256 + wait) * 16]
        clips = list(zip(samples["keys"].tolist(), audio, strict=True))
    asr.backend.max_inference_batch_size = 16
    run = "ja" if args.japanese_only else "4"
    state = load_file(args.out / f"boost-{run}-42.safetensors", device=str(asr.device))
    name = f"japanese-{wait}" if args.japanese_only else "verified-320"
    with boost_language(asr.net.lm_head, state):
        measure(asr, clips, args.out / f"{name}.jsonl", None, 7)
        if args.short_panel:
            from qwen_ja_data import staged
            short = [(r["name"], pcm) for r, pcm in staged(args.short_panel) if r["panel"] == "miyabi"]
            measure(asr, short, args.out / "japanese-miyabi.jsonl", None, 32)
    if args.short_panel:
        return measure(asr, clips, args.out / "forced-80.jsonl", "Japanese", 4)
    if not args.japanese_only:
        measure(asr, clips, args.out / "forced-320.jsonl", "Japanese", 4)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("panel", type=Path)
    p.add_argument("weights", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--verify", action="store_true")
    p.add_argument("--japanese-only", action="store_true", help="Fit on the saved Japanese features and replay")
    p.add_argument("--short-panel", type=Path, help="Replay the Japanese update at 80 ms and on Miyabi")
    args = p.parse_args()
    if args.short_panel and not args.japanese_only:
        p.error("--short-panel requires --japanese-only")
    args.out.mkdir(exist_ok=args.verify or args.japanese_only)
    asr = Recognizer(args.weights)
    if args.japanese_only:
        if not args.short_panel:
            train_japanese(args.out)
        return verify(args, asr)
    if args.verify:
        return verify(args, asr)
    for lang in ("ja", "cmn"):
        extract(asr, args.panel / f"train-{lang}.npz", 320, args.out)
    train(args.out)
    for wait in (320, 640):
        for lang in ("ja", "cmn"):
            extract(asr, args.panel / f"dev-{lang}.npz", wait, args.out)


if __name__ == "__main__":
    main()
