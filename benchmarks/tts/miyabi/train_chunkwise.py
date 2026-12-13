"""Local Miyabi experiment. Distil a 4-step MF checkpoint into a 2-step student.

Use the pinned upstream environment. A separate directory holds every generated
artifact. The frozen teacher is run once, before any student update.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import random
import shutil
import time
from pathlib import Path
from unittest.mock import patch

import torch
from irodori_tts import model as dit
from irodori_tts.codec import DACVAECodec
from irodori_tts.inference_runtime import _load_checkpoint_from_safetensors
from irodori_tts.tokenizer import PretrainedTextTokenizer

CODEC = Path("/srv/ai/models/Aratako/Semantic-DACVAE-Japanese-32dim/weights.pth")
SEED = 1213
DEVICE = "cuda"


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def write_json(path, payload):
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    tmp.replace(path)


def load_model(checkpoint):
    state, cfg, _, backbone = _load_checkpoint_from_safetensors(checkpoint / "model.safetensors")
    cfg = dit.ModelConfig(**cfg)
    if (cfg.flow_parameterization, cfg.latent_patch_size, cfg.latent_dim) != ("meanflow", 1, 32):
        raise ValueError("Expected the unpatched 25 Hz MeanFlow model")
    model = dit.TextToLatentRFDiT(
        cfg, pretrained_backbone_config=backbone, load_pretrained_backbone_weights=False
    )
    model.load_state_dict(state, assign=True)
    model.eval().requires_grad_(False).to(DEVICE)
    tokenizer = PretrainedTextTokenizer.from_pretrained(
        str(checkpoint / "tokenizer"), local_files_only=True
    )
    return model, tokenizer


def speaker_name(row):
    return row["speaker_id"].removeprefix("qwen-").removeprefix("fictional-").removeprefix("replay-")


@torch.no_grad()
def references(source, names):
    import soundfile as sf

    codec = DACVAECodec.load(repo_id=str(CODEC), device="cpu", dtype=torch.float32)
    if codec.sample_rate != 48000 or codec.model.hop_length != 1920:
        raise ValueError("Unexpected codec")
    result = {}
    for name in sorted(names):
        path = source / "references" / f"inference-{name}.wav"
        wav, sr = sf.read(path, always_2d=True, dtype="float32")
        z = codec.encode_waveform(torch.from_numpy(wav.T).unsqueeze(0), sr)
        result[name] = z[0, :150].clone()
    return result


def encode(model, tok, texts, prompts, refs):
    ids, text_mask = tok.batch_encode(texts)
    cap_ids, cap_mask = tok.batch_encode(prompts)
    lengths = torch.tensor([len(z) for z in refs])
    ref = torch.nn.utils.rnn.pad_sequence(refs, batch_first=True)
    mask = torch.arange(ref.size(1))[None, :] < lengths[:, None]
    values = (ids, text_mask, ref, mask, cap_ids, cap_mask)
    return model.encode_conditions(*(x.to(DEVICE) for x in values))


def velocity(model, x, cond, t, dt, valid, kv):
    ts = x.new_full((len(x),), t)
    return model.forward_with_encoded_conditions(
        x, ts, *cond, latent_mask=valid, context_kv_cache=kv, delta_t=torch.full_like(ts, dt)
    )


def project(model, cond):
    return model.build_context_kv_cache(cond[0], cond[2], cond[4])


def take_batch(batch):
    return tuple(t.to(DEVICE) for t in batch)


@torch.no_grad()
def prepare(args):
    data = {}
    metadata = json.loads((args.source / "dataset-summary.json").read_text())
    for split, key in (("train", "training_sha256"), ("valid", "validation_sha256")):
        manifest = args.source / f"{split}-manifest.jsonl"
        if digest(manifest) != metadata[key]:
            raise ValueError(f"Manifest changed: {manifest}")
        data[split] = [json.loads(line) for line in manifest.read_text().splitlines()]
    if {r["text"] for r in data["train"]} & {r["text"] for r in data["valid"]}:
        raise ValueError("Text overlap between splits")
    names = {speaker_name(r) for split in data.values() for r in split}
    for name in names:
        if (
            digest(args.source / "references" / f"inference-{name}.wav")
            != metadata["voices_sha256"][name]
        ):
            raise ValueError(f"Reference changed: {name}")
    refs = references(args.source, names)
    model, tok = load_model(args.checkpoint)
    info = {
        "teacher": digest(args.checkpoint / "model.safetensors"),
        "seed": SEED,
        "batch": args.batch,
        "references": sorted(names),
        "codec": digest(CODEC),
    }
    start = time.monotonic()
    for split, rows in data.items():
        # Recorded durations are supervision for training. Live inference predicts
        # each committed phrase's duration without access to the reference text's audio.
        rows.sort(key=lambda r: r["num_frames"])
        batches = []
        for i in range(0, len(rows), args.batch):
            part = rows[i : i + args.batch]
            n = max(row["num_frames"] for row in part)
            lengths = torch.tensor([row["num_frames"] for row in part], device=DEVICE)
            mask = torch.arange(n, device=DEVICE)[None, :] < lengths[:, None]
            x = torch.randn(len(part), n, 32, device=DEVICE)
            path = [x]
            with torch.autocast(DEVICE, dtype=torch.bfloat16):
                cond = encode(
                    model,
                    tok,
                    [r["text"] for r in part],
                    [r["caption"][0] for r in part],
                    [refs[speaker_name(r)] for r in part],
                )
                kv = project(model, cond)
                for j in range(4):
                    x = x - velocity(model, x, cond, 1 - j / 4, 0.25, mask, kv) / 4
                    if j in (1, 3):
                        path.append(x)
            if not torch.isfinite(x).all():
                raise ValueError("Teacher produced invalid audio features")
            batches.append(tuple(t.cpu() for t in (*path, mask, *cond)))
            if i == 0 or (i // args.batch + 1) % 10 == 0:
                print(split, i + len(part), round(time.monotonic() - start, 2), flush=True)
        info[split] = {"n": len(rows), "manifest": digest(args.source / f"{split}-manifest.jsonl")}
        torch.save(batches, args.out / f"{split}.pt")
    write_json(args.out / "teacher.json", info)


def block_mask(valid, cond, block):
    """Only the audio keys have a time axis. Text is one already committed phrase."""
    n = valid.size(1)
    kv = torch.cat((valid, cond[1], cond[3], cond[5]), dim=1)
    keep = kv[:, None, None, :].expand(-1, 1, n, -1).clone()
    if block:
        pos = torch.arange(n, device=valid.device) // block
        keep[..., :n] &= pos[None, :] <= pos[:, None]
    return keep


def student(model, batch, block):
    x, _, _, valid, *cond = batch
    mask = block_mask(valid, cond, block)
    kv = project(model, cond)

    def masked(q, k, v, plan):
        return dit.masked_sdpa(q, k, v, mask)

    # Use the actual first-step estimate as the input to step two during training.
    # Stop the second gradient at the midpoint, which has its own teacher target.
    with patch.object(dit, "context_attention", masked):
        mid = x - velocity(model, x, cond, 1.0, 0.5, valid, kv) / 2
        end = mid.detach() - velocity(model, mid.detach(), cond, 0.5, 0.5, valid, kv) / 2
    return mid, end


def mse_per_utterance(actual, target, mask):
    squared = (actual.float() - target.float()).square().mean(-1)
    return (squared * mask).sum(-1) / mask.sum(-1)


@torch.no_grad()
def validate(model, batches, blocks):
    scores = {}
    for block in blocks:
        errors = []
        for b in batches:
            with torch.autocast(DEVICE, dtype=torch.bfloat16):
                _, end = student(model, b, block)
            errors.append(mse_per_utterance(end, b[2], b[3]))
        scores[str(block)] = torch.cat(errors).mean().item()
    return scores


def train(args):
    teacher = json.loads((args.cache / "teacher.json").read_text())
    if digest(args.checkpoint / "model.safetensors") != teacher["teacher"]:
        raise ValueError("Teacher does not match the initial checkpoint")
    model, _ = load_model(args.checkpoint)
    # Keep text/speaker/caption, their projections, the duration head and codec fixed.
    chosen = {
        n: p
        for n, p in model.named_parameters()
        if n.startswith("delta_cond_module.")
        or (
            n.startswith("blocks.")
            and any(k in n for k in (".attention.wq.", ".attention.wo.", "_adaln."))
        )
    }
    for p in chosen.values():
        p.requires_grad_(True)
    opt = torch.optim.AdamW(chosen.values(), lr=args.lr, weight_decay=0.01)
    rng = random.Random(SEED)
    batches = {}
    for key in ("train", "valid"):
        if teacher[key]["manifest"] != digest(args.source / f"{key}-manifest.jsonl"):
            raise ValueError("Data changed after preparing the teacher")
        data = torch.load(args.cache / f"{key}.pt", map_location="cpu", weights_only=True)
        batches[key] = [take_batch(b) for b in data]
    n = len(batches["train"])
    blocks = (0, 48)
    baseline = validate(model, batches["valid"], blocks)
    log = {
        "teacher": teacher,
        "parameters": sum(p.numel() for p in chosen.values()),
        "lr": args.lr,
        "mask_schedule": args.blocks,
        "epochs": args.epochs,
        "baseline": baseline,
        "history": [],
    }
    print("initial", baseline, log["parameters"])
    step = 0
    start = time.monotonic()
    for epoch in range(1, args.epochs + 1):
        order = list(range(n))
        rng.shuffle(order)
        losses = []
        for i in order:
            block = args.blocks[step % len(args.blocks)]
            batch = batches["train"][i]
            opt.zero_grad(set_to_none=True)
            with torch.autocast(DEVICE, dtype=torch.bfloat16):
                mid, end = student(model, batch, block)
            m = mse_per_utterance(mid, batch[1], batch[3])
            e = mse_per_utterance(end, batch[2], batch[3])
            loss = ((m + 0.001).sqrt() + (e + 0.001).sqrt()).mean()
            loss.backward()
            torch.nn.utils.clip_grad_norm_(chosen.values(), 1.0, error_if_nonfinite=True)
            opt.step()
            step += 1
            losses.append(float(loss.detach()))
            if step == 1 or step % 20 == 0:
                print(
                    "step",
                    step,
                    "block",
                    block,
                    "loss",
                    round(losses[-1], 5),
                    "elapsed",
                    round(time.monotonic() - start, 2),
                )
        valid = validate(model, batches["valid"], blocks)
        score = sum(valid[k] / baseline[k] for k in valid) / len(valid)
        row = {
            "epoch": epoch,
            "step": step,
            "loss": sum(losses) / len(losses),
            "valid": valid,
            "relative": score,
        }
        print("validation", row)
        log["history"].append(row)
        log["selected"] = min(log["history"], key=lambda r: r["relative"])["step"]
        torch.save(
            {
                "step": step,
                "weights": {k: v.detach().cpu() for k, v in chosen.items()},
                "teacher": teacher["teacher"],
            },
            args.out / f"step-{step}.pt",
        )
        resume = args.out / "optimizer.tmp"
        torch.save(
            {
                "step": step,
                "epoch": epoch,
                "optimizer": opt.state_dict(),
                "order_rng": rng.getstate(),
                "torch_rng": torch.get_rng_state(),
                "gpu_rng": torch.cuda.get_rng_state(),
            },
            resume,
        )
        resume.replace(args.out / "optimizer.pt")
        write_json(args.out / "metrics.json", log)


def export(args):
    from safetensors import safe_open
    from safetensors.torch import load_file, save_file

    log = json.loads((args.out / "metrics.json").read_text())
    step = args.step or log["selected"]
    saved = torch.load(args.out / f"step-{step}.pt", weights_only=True, map_location="cpu")
    file = args.checkpoint / "model.safetensors"
    if digest(file) != saved["teacher"]:
        raise ValueError("Incompatible base weights")
    with safe_open(str(file), framework="pt") as f:
        metadata = f.metadata()
    state = load_file(file)
    for name, weights in saved["weights"].items():
        if weights.shape != state[name].shape or not torch.isfinite(weights).all():
            raise ValueError(f"Invalid parameter {name}")
        state[name] = weights
    target = args.out / f"export-{step}"
    target.mkdir()
    shutil.copytree(args.checkpoint / "tokenizer", target / "tokenizer")
    save_file(state, target / "model.safetensors", metadata=metadata)
    write_json(
        target / "origin.json",
        {
            "parent": saved["teacher"],
            "step": step,
            "sha256": digest(target / "model.safetensors"),
            "inference_steps": 2,
        },
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("task", choices=["prepare", "train", "export"])
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--checkpoint", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--batch", type=int, default=8)
    parser.add_argument("--cache", type=Path)
    parser.add_argument("--blocks", type=int, nargs="+", default=[0, 48, 0, 64, 0, 32])
    parser.add_argument("--epochs", type=int, default=4)
    parser.add_argument("--lr", type=float, default=1.5e-5)
    parser.add_argument("--step", type=int)
    args = parser.parse_args()
    if args.task == "train" and args.cache is None:
        parser.error("--cache must point to a prepared teacher")
    if args.batch < 1 or args.epochs < 1 or min(args.blocks) < 0:
        parser.error("Invalid batch size, epoch count or block size")
    torch.manual_seed(SEED)
    args.out.mkdir(parents=True, exist_ok=True)
    if args.task == "export":
        export(args)
    elif args.task == "train":
        if any(args.out.iterdir()):
            parser.error("Use a fresh output directory")
        train(args)
    elif args.task == "prepare":
        if any(args.out.iterdir()):
            parser.error("Use a fresh output directory")
        prepare(args)


if __name__ == "__main__":
    main()
