"""Offline fitting of one Miyabi reading from screened, paired teacher audio.

Write a candidate embedding row and optionally a new checkpoint with a distinct
token for this reading. See README.md for teacher layout and evaluation.
"""

from __future__ import annotations

import argparse
import json
import math
import random
import re
import shutil
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from irodori_tts.text_normalization import normalize_text
from safetensors import safe_open
from safetensors.numpy import load_file, save_file as save_checkpoint
from safetensors.torch import save_file
from tokenizers import Tokenizer

import train_chunkwise as tr
from train_initialisms import KEY, NOISE, amp, encode
from voice_presets import resolve

HERE = Path(__file__).resolve().parent
SEED = 20261219
ENGINES = ("qwen", "iro")


def examples(corpus):
    rows = [json.loads(line) for line in corpus.read_text(encoding="utf-8").splitlines()]
    held_out = {normalize_text(r["display_text"]) for r in rows if r["split"] == "test"}
    items, seen, words = [], set(), set()
    for r in rows:
        if r["split"] != "train":
            continue
        raw = normalize_text(r["display_text"])
        guide = normalize_text(r["spoken_text"])
        word = r["keyword"]
        if raw in held_out or guide in held_out or raw.count(word) != 1 or word in guide:
            raise ValueError(f"Unexpected or held-out example {r['id']}")
        words.add(word)
        for engine, digest in r["teachers"].items():
            if digest in seen or not re.fullmatch("[0-9a-f]{64}", digest):
                raise ValueError(f"Invalid or duplicate teacher at {r['id']}")
            items.append((engine, raw, guide, digest))
            seen.add(digest)
    if len(words) != 1 or {item[0] for item in items} != set(ENGINES):
        raise ValueError("Fit one token per run with both Irodori and Qwen teachers")
    return words.pop(), sorted(items, key=lambda item: item[0])


@torch.no_grad()
def latents(items, folder, voice):
    codec = tr.DACVAECodec.load(repo_id=str(tr.CODEC), device="cpu", dtype=torch.float32)

    def load(path):
        audio, rate = sf.read(path, dtype="float32")
        if rate != 24000 or audio.ndim != 1 or not np.isfinite(audio).all():
            raise ValueError(f"Expected 24 kHz mono audio in {path}")
        return codec.encode_waveform(torch.from_numpy(audio)[None, :], rate)[0].clone()

    ref = load(voice.reference)[:150]
    audio = []
    for _, _, _, digest in items:
        path = folder / (digest + ".wav")
        if tr.digest(path) != digest:
            raise ValueError(f"Teacher checksum mismatch at {path}")
        audio.append(load(path))
    return ref, audio


def fit(model, tokenizer, items, token, voice, ref, clips, noise, args):
    raw = encode(tokenizer, [r[1] for r in items])
    guides = encode(tokenizer, [r[2] for r in items])
    if not (raw[0].eq(token).sum(1) == 1).all() or guides[0].eq(token).any():
        raise ValueError("Each source must contain the target token exactly once, each guide zero times")
    lengths = torch.tensor([len(clip) for clip in clips], device="cuda")
    audio = torch.nn.utils.rnn.pad_sequence(clips, batch_first=True).cuda()
    if audio.size(1) > len(noise):
        raise ValueError("A clip exceeds the available native noise")
    valid = torch.arange(audio.size(1), device="cuda")[None, :] < lengths[:, None]
    noise = noise[:audio.size(1)].cuda().unsqueeze(0).expand_as(audio)
    with torch.no_grad(), amp():
        style = tr.encode(model, tokenizer, ["です。"], [voice.instructions], [ref])[2:]

    def condition(batch, ix):
        ids, mask, aux = (x[ix] for x in batch)
        hidden = model.pretrained_text_backbone(ids, mask)
        text = model.text_norm(model.text_encoder(lambda states, _: states, hidden, mask))
        s, sm, c, cm = [x.expand(len(ix), *x.shape[1:]) for x in style]
        duration = model.predict_duration_log_frames(
            text_state=text, text_mask=mask, speaker_state=s, speaker_mask=sm, caption_state=c, caption_mask=cm,
            has_speaker=sm.any(1), has_caption=cm.any(1), duration_features=aux, detach_condition=False,
        )
        return (text, mask, s, sm, c, cm), duration.float()

    # Cache the guide's first step before installing the replacement row.
    targets, durations = [], []
    with torch.no_grad(), amp():
        for ix in torch.arange(len(items), device="cuda").split(12):
            cond, duration = condition(guides, ix)
            targets.append(tr.velocity(model, noise[ix], cond, 1., .5, valid[ix], tr.project(model, cond)).float())
            durations.append(duration)
        target = torch.cat(targets)
        duration_target = .35 * lengths.float().log1p() + .65 * torch.cat(durations)

    embedding = model.get_submodule(KEY.removesuffix(".weight"))
    original = embedding.weight[[token]].detach().clone()
    scale = original.square().mean(1, keepdim=True).sqrt()
    delta = torch.nn.Parameter(torch.zeros_like(original))

    def override(_layer, inputs, output):
        index = inputs[0].eq(token).long()
        return output + torch.nn.functional.pad(delta * scale, (0, 0, 1, 0))[index]

    rng = random.Random(SEED)
    pools = {engine: [] for engine in ENGINES}

    def sample(engine):
        if not pools[engine]:
            pools[engine] = [i for i, item in enumerate(items) if item[0] == engine]
            rng.shuffle(pools[engine])
        return pools[engine].pop()

    optimizer = torch.optim.AdamW([delta], lr=args.lr, weight_decay=.001)
    handle = embedding.register_forward_hook(override)
    try:
        for step in range(1, args.step + 1):
            ix = torch.tensor([sample(e) for _ in range(3) for e in ENGINES], device="cuda")
            decay = math.cos(math.pi * .5 * step / args.schedule) ** 2
            optimizer.param_groups[0]["lr"] = args.lr * (.08 + .92 * decay)
            optimizer.zero_grad(set_to_none=True)
            mask = valid[ix]
            with amp():
                cond, duration = condition(raw, ix)
                kv = tr.project(model, cond)
                prediction = tr.velocity(model, noise[ix], cond, 1., .5, mask, kv).float()
                mid = .5 * (audio[ix] + torch.randn_like(noise[ix]))
                end = mid - .5 * tr.velocity(model, mid, cond, .5, .5, mask, kv).float()
            reading = tr.mse_per_utterance(prediction, target[ix], mask).mean()
            speech = tr.mse_per_utterance(end, audio[ix], mask).mean()
            timing = (duration - duration_target[ix]).abs().mean()
            loss = .55 * reading + speech + .32 * timing + args.penalty * delta.square().mean()
            loss.backward()
            if delta.grad is None or not delta.grad.abs().amax() > 0:
                raise ValueError("Missing gradient for the target embedding")
            torch.nn.utils.clip_grad_norm_([delta], .5, error_if_nonfinite=True)
            optimizer.step()
    finally:
        handle.remove()
    trained = (original + delta * scale).detach().cpu()
    result = original.cpu() + (trained - original.cpu()) * args.mix
    if not torch.equal(embedding.weight[[token]], original) or not torch.isfinite(result).all():
        raise ValueError("Invalid row or modified parent")
    return result[0]


def append_piece(checkpoint, out, word, token, piece, row, texts):
    """Append an alternate reading while preserving the parent's token IDs and weights."""
    source = checkpoint / "tokenizer/tokenizer.json"
    data = json.loads(source.read_text(encoding="utf-8"))
    vocab = data["model"]["vocab"]
    if data["model"]["type"] != "Unigram" or not piece or any(v[0] == piece for v in vocab):
        raise ValueError("Expected a new Unigram token")
    index = len(vocab)
    vocab.append([piece, -9.0])
    before = Tokenizer.from_file(str(source))
    after = Tokenizer.from_str(json.dumps(data, ensure_ascii=False))
    for text in [word, *texts]:
        old = before.encode(text, add_special_tokens=False).ids
        inferred = after.encode(text.replace(word, piece), add_special_tokens=False).ids
        expected = [index if k == token else k for k in old]
        if after.encode(text, add_special_tokens=False).ids != old or inferred != expected:
            raise ValueError(f"Unexpected tokenization of {text!r}")

    hashes = export_extended(checkpoint, out, data, row[None, :])
    return dict(added_id=index, piece=piece, **hashes)


def export_extended(checkpoint, out, data, rows):
    """Write a tokenizer and matching additional text embeddings to a new checkpoint."""
    count = len(rows)
    index = len(data["model"]["vocab"]) - count
    parent = checkpoint / "model.safetensors"
    with safe_open(parent, framework="np") as f:
        meta = f.metadata()
    for section, fields in (("config_json", ("text_vocab_size", "caption_vocab_size")),
                            ("text_encoder_config_json", ("vocab_size",))):
        config = json.loads(meta[section])
        for field in fields:
            if config[field] != index:
                raise ValueError(f"Unexpected {field} in {section}")
            config[field] += count
        meta[section] = json.dumps(config, ensure_ascii=False)
    weights = load_file(parent)
    if (not count or rows.ndim != 2 or weights[KEY].shape != (index, rows.shape[1])
            or rows.dtype != weights[KEY].dtype or not np.isfinite(rows).all()):
        raise ValueError("Incompatible reading row")
    weights[KEY] = np.concatenate([weights[KEY], rows])
    tokenizer = out / "tokenizer/tokenizer.json"
    shutil.copytree(checkpoint / "tokenizer", tokenizer.parent, ignore=shutil.ignore_patterns("tokenizer.json"))
    tokenizer.parent.chmod(0o700)
    tokenizer.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    model = out / "model.safetensors"
    save_checkpoint(weights, model, metadata=meta)
    return dict(tokenizer=tr.digest(tokenizer), sha256=tr.digest(model))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("checkpoint", "references", "noise", "teachers", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--corpus", type=Path, default=HERE / "corpus/ja-mosezu.jsonl")
    parser.add_argument("--piece", help="Also export a checkpoint with this alternate spelling")
    parser.add_argument("--schedule", type=int, default=160)
    parser.add_argument("--step", type=int, required=True)
    parser.add_argument("--mix", type=float, default=1.)
    parser.add_argument("--lr", type=float, default=.03)
    parser.add_argument("--penalty", type=float, default=.006)
    args = parser.parse_args()
    if not (0 < args.step <= args.schedule and 0 < args.mix <= 1 and args.lr > 0 and args.penalty >= 0):
        parser.error("Check training schedule, mix, learning rate and penalty")
    if HERE.parents[2] in args.out.resolve().parents or args.out.exists():
        parser.error("Use a new output directory outside the source repository")
    voice = resolve(args.references, "dandy")
    if voice.seed != 42 or tr.digest(args.noise) != NOISE:
        parser.error("Expected 128 frames of seed-42 noise")
    word, items = examples(args.corpus)
    # Match the CPU codec settings used to screen the original teacher clips.
    torch.set_num_threads(5)
    torch.set_num_interop_threads(1)
    torch.manual_seed(SEED)
    ref, clips = latents(items, args.teachers, voice)
    noise = torch.from_numpy(np.fromfile(args.noise, dtype="<f4").reshape(128, 32))
    torch.set_num_threads(4)
    torch.manual_seed(SEED)
    model, tokenizer = tr.load_model(args.checkpoint)
    ids = tokenizer.encode(word, add_bos=False).tolist()
    if len(ids) != 1:
        parser.error("Expected a single vocabulary item")
    row = fit(model, tokenizer, items, ids[0], voice, ref, clips, noise, args)
    parent = tr.digest(args.checkpoint / "model.safetensors")
    args.out.mkdir(parents=True, exist_ok=False)
    patch = args.out / "updated-rows.safetensors"
    save_file({str(ids[0]): row}, patch, metadata={"parent": parent, "key": KEY, "method": "replace"})
    exported = {}
    if args.piece is not None:
        texts = [json.loads(s)["display_text"] for s in args.corpus.read_text(encoding="utf-8").splitlines()]
        exported = append_piece(args.checkpoint, args.out, word, ids[0], args.piece, row.numpy(), texts)
    tr.write_json(args.out / "provenance.json", {
        "parent": parent, "key": KEY, "word": word, "token": ids[0], "seed": SEED, "noise": NOISE,
        "teachers": len(items), "corpus": tr.digest(args.corpus), "reference": tr.digest(voice.reference),
        "step": args.step, "schedule": args.schedule, "mix": args.mix, "lr": args.lr, "penalty": args.penalty,
        "rowsha": tr.digest(patch), "trainer": tr.digest(Path(__file__)),
        **exported,
    })


if __name__ == "__main__":
    main()
