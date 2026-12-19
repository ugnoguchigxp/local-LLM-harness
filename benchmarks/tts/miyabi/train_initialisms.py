"""Distil kana readings into isolated Miyabi text embeddings, offline.

Use the same v4.1 MF environment as train_chunkwise.py. The input corpus records
the voice / prompt pairs that passed synthesis and transcription screening.
The output contains replacement rows for a specific parent, never a live model.
"""

from __future__ import annotations

import argparse
import json
import math
import random
from pathlib import Path

import numpy as np
import soundfile as sf
import torch
from irodori_tts.duration import build_duration_features
from irodori_tts.text_normalization import normalize_text
from safetensors.torch import save_file

import train_chunkwise as tr
import voice_presets

HERE = Path(__file__).resolve().parent
MANIFEST = HERE / "corpus/ja-initialisms-train.jsonl"
PARENT = "cab37667ce001eb7e36081f00718cd4b968cbddae77c39eba3a18e79511cf150"
NOISE = "9a5a8f4c4173211e0ff9bea4d8c8984299dd5641b8bc636a1afff77fc941354b"
KEY = "pretrained_text_backbone.backbone.embeddings.tok_embeddings.weight"
SEED = 20261217
VOICES = ("lady", "dandy")
BATCH = 20


def examples():
    groups = {}
    items = []
    for line in MANIFEST.read_text(encoding="utf-8").splitlines():
        row = json.loads(line)
        word = row["keyword"]
        identity = (word, row["token_id"])
        if row["split"] != "train" or groups.setdefault(row["group_id"], identity) != identity:
            raise ValueError(f"Invalid training group at {row['id']}")
        raw, kana = row["display_text"], row["spoken_text"]
        if raw.count(word) != 1 or raw.replace(word, row["keyword_reading"]) != kana:
            raise ValueError(f"Unexpected pronunciation pair at {row['id']}")
        for voice in row["teacher_voices"]:
            items.append((row["token_id"], VOICES.index(voice), normalize_text(raw), normalize_text(kana)))
    ids = {groups[k][1]: groups[k][0] for k in sorted(groups)}
    if len(groups) != 100 or len(ids) != 100 or len(set(ids.values())) != 100:
        raise ValueError("Expected exactly 100 distinct single-token initialisms")
    return ids, items


@torch.no_grad()
def references(voices):
    codec = tr.DACVAECodec.load(repo_id=str(tr.CODEC), device="cpu", dtype=torch.float32)
    refs = []
    for voice in voices:
        if voice.seed != 42:
            raise ValueError("The supplied native noise is specific to voice seed 42")
        x, sr = sf.read(voice.reference, always_2d=True, dtype="float32")
        refs.append(codec.encode_waveform(torch.from_numpy(x.T.copy()).unsqueeze(0), sr)[0, :150].clone())
    return refs


def encode(tokenizer, texts):
    ids, mask = tokenizer.batch_encode(texts)
    aux = build_duration_features(
        texts, token_counts=mask.sum(1), max_text_len=128, has_speaker=[True] * len(texts)
    )
    return ids.cuda(), mask.cuda(), aux.cuda()


def amp():
    return torch.autocast("cuda", dtype=torch.bfloat16, cache_enabled=False)


def prepare(model, tok, refs, voices, ids, items, seed_noise):
    raw = encode(tok, [r[2] for r in items])
    kana = encode(tok, [r[3] for r in items])
    for token_id, word in ids.items():
        if tok.encode(word, add_bos=False).tolist() != [token_id]:
            raise ValueError(f"Token changed for {word}")
    for row, x, y in zip(items, raw[0].tolist(), kana[0].tolist(), strict=True):
        if [t for t in x if t in ids] != [row[0]] or any(t in ids for t in y):
            raise ValueError(f"Shared or missing training token in {row[2]}")
    return distillation_losses(model, tok, refs, voices, items, seed_noise, raw, kana)


def distillation_losses(model, tok, refs, voices, items, seed_noise, raw, kana):
    """Match the frozen kana teacher's first MeanFlow step and phrase duration."""
    with torch.no_grad(), amp():
        style = tr.encode(model, tok, ["です。"] * len(voices), [v.instructions for v in voices], refs)[2:]
    speaker = torch.tensor([r[1] for r in items], device="cuda")
    # Ordinary dialogue100 uses three steps for lady and two for dandy.
    intervals = torch.tensor([1 / 3, 0.5], device="cuda")[speaker]

    def condition(batch, ix):
        x, mask, aux = (a[ix] for a in batch)
        # Keep the embedding gradient through the otherwise frozen text backbone.
        hidden = model.pretrained_text_backbone(x, mask)
        text = model.text_norm(model.text_encoder(lambda states, _: states, hidden, mask))
        s, sm, c, cm = (a[speaker[ix]] for a in style)
        duration = model.predict_duration_log_frames(
            text_state=text, text_mask=mask, speaker_state=s, speaker_mask=sm, has_speaker=sm.any(1),
            caption_state=c, caption_mask=cm, has_caption=cm.any(1), duration_features=aux,
            detach_condition=False,
        )
        return (text, mask, s, sm, c, cm), duration.float()

    def velocity(cond, ix):
        dt = intervals[ix]
        return model.forward_with_encoded_conditions(
            noise.expand(len(ix), -1, -1), torch.ones_like(dt), *cond,
            latent_mask=valid[ix], context_kv_cache=tr.project(model, cond), delta_t=dt,
        ).float()

    # Cache the frozen teacher before installing any embedding hook.
    indices = torch.arange(len(items), device="cuda")
    with torch.no_grad(), amp():
        duration = torch.cat([condition(kana, part)[1] for part in indices.split(2 * BATCH)])
        lengths = duration.expm1().round().long().clamp(min=20)
        frames = int(lengths.max())
        if frames > len(seed_noise):
            raise ValueError("Teacher phrase exceeds the available native noise")
        noise = seed_noise[:frames].cuda().unsqueeze(0)
        valid = torch.arange(frames, device="cuda")[None, :] < lengths[:, None]
        target = torch.cat([velocity(condition(kana, part)[0], part) for part in indices.split(BATCH)])
        if not torch.isfinite(target).all():
            raise ValueError("Non-finite teacher velocity")

    def losses(ix):
        with amp():
            cond, prediction = condition(raw, ix)
            estimate = velocity(cond, ix)
        return tr.mse_per_utterance(estimate, target[ix], valid[ix]).mean(), (duration[ix] - prediction).abs().mean()

    return losses


def fit_group(embedding, rows, items, losses, rng, steps):
    original = embedding.weight[rows].detach().clone()
    scale = original.square().mean(1, keepdim=True).sqrt()
    delta = torch.nn.Parameter(torch.zeros_like(original))
    lookup = torch.full((embedding.num_embeddings,), -1, device="cuda", dtype=torch.long)
    lookup[rows] = torch.arange(len(rows), device="cuda")
    examples_by_id = {t: [i for i, r in enumerate(items) if r[0] == t] for t in rows}
    remaining = {t: [] for t in rows}

    def sample(token):
        if not remaining[token]:
            remaining[token] = examples_by_id[token].copy()
            rng.shuffle(remaining[token])
        return remaining[token].pop()

    def override(_module, args, output):
        # Index zero contributes exactly zero for every token outside this group.
        changes = torch.nn.functional.pad(delta * scale, (0, 0, 1, 0))
        return output + changes[lookup[args[0]] + 1]

    handle = embedding.register_forward_hook(override)
    try:
        opt = torch.optim.AdamW([delta], lr=0.035, weight_decay=0.001)
        for step in range(1, steps + 1):
            ix = torch.tensor([sample(t) for t in rows], device="cuda")
            opt.param_groups[0]["lr"] = 0.035 * (0.08 + 0.92 * math.cos(0.5 * math.pi * step / steps) ** 2)
            opt.zero_grad(set_to_none=True)
            speech, duration = losses(ix)
            loss = speech + 0.40 * duration + 0.005 * delta.square().mean()
            loss.backward()
            if not (delta.grad.abs().amax(1) > 0).all():
                raise ValueError("Missing gradient for a selected embedding")
            torch.nn.utils.clip_grad_norm_([delta], 0.5, error_if_nonfinite=True)
            opt.step()
            if step == 1 or step % 10 == 0:
                print(step, "velocity", speech.item(), "duration", duration.item(), flush=True)
    finally:
        handle.remove()
    updated = (original + delta * scale).detach().cpu()
    if not torch.isfinite(updated).all() or not torch.equal(original, embedding.weight[rows]):
        raise ValueError("Invalid update or modified parent")
    return {str(t): v for t, v in zip(rows, updated, strict=True)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--checkpoint", type=Path, required=True, help="dialogue100 checkpoint directory")
    parser.add_argument("--references", type=Path, required=True, help="Miyabi avatars/references directory")
    parser.add_argument("--noise", type=Path, required=True, help="Native seed 42 noise, 128 x 32 little-endian floats")
    parser.add_argument("--out", type=Path, required=True, help="New external directory for replacement rows")
    parser.add_argument("--steps", type=int, default=100)
    args = parser.parse_args()
    if args.steps < 1 or HERE.parents[2] in args.out.resolve().parents:
        parser.error("Use a positive step count and an output directory outside the repository")
    if tr.digest(args.checkpoint / "model.safetensors") != PARENT or tr.digest(args.noise) != NOISE:
        parser.error("The screened teachers require the original dialogue100 checkpoint and native seed 42 noise")
    ids, items = examples()
    voices = [voice_presets.resolve(args.references, v) for v in VOICES]
    args.out.mkdir(parents=True, exist_ok=False)
    torch.set_num_threads(4)
    torch.manual_seed(SEED)
    refs = references(voices)
    model, tok = tr.load_model(args.checkpoint)
    noise = torch.from_numpy(np.fromfile(args.noise, dtype="<f4").reshape(128, 32))
    losses = prepare(model, tok, refs, voices, ids, items, noise)
    rng = random.Random(SEED)
    updates = {}
    for start in range(0, len(ids), BATCH):
        rows = list(ids)[start:start + BATCH]
        print("Training", [ids[t] for t in rows], flush=True)
        updates.update(fit_group(model.get_submodule(KEY.removesuffix(".weight")), rows, items, losses, rng, args.steps))
    patch = args.out / "updated-rows.safetensors"
    save_file(updates, patch, metadata={"parent": PARENT, "key": KEY, "method": "replace"})
    tr.write_json(args.out / "provenance.json", {
        "parent": PARENT, "key": KEY, "rowsha": tr.digest(patch), "terms": ids, "steps_per_term": args.steps,
        "teacher_pairs": len(items), "manifest": tr.digest(MANIFEST), "seed": SEED, "noise": NOISE,
        "avatars": tr.digest(HERE / "avatars.json"), "trainer": tr.digest(Path(__file__)),
    })


if __name__ == "__main__":
    main()
