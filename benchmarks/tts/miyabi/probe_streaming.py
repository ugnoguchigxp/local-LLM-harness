"""CPU checks for Miyabi streaming feasibility using saved trial data.

Run with the trial's venv and v4 source on PYTHONPATH. Only reads local files.
The fixed lengths below test dependencies, not the pronunciation of a sentence.
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from unittest.mock import patch


def read_latent(row):
    import torch

    x = torch.load(row["latent_path"], map_location="cpu", weights_only=True)
    if x.shape != (row["num_frames"], 32) or not torch.isfinite(x).all():
        raise ValueError(f"Unexpected trial latent: {row['latent_path']}")
    return x.unsqueeze(0)


def check_pairs(rows):
    import torch
    from irodori_tts.codec import patchify_latent, unpatchify_latent

    frames = pairs = odd = 0
    for row in rows:
        x = read_latent(row)
        n = x.size(1)
        # Upstream patchify drops an incomplete patch. Preserve the last frame.
        packed = patchify_latent(torch.nn.functional.pad(x, (0, 0, 0, n % 2)), 2)
        if not torch.equal(unpatchify_latent(packed, 2, 32)[:, :n], x):
            raise ValueError(f"Pairing changed a latent: {row['latent_path']}")
        frames += n
        pairs += packed.size(1)
        odd += n % 2
    return {"clips": len(rows), "frames": frames, "pairs": pairs, "odd_clips": odd}


def check_prefix(checkpoint, row):
    import irodori_tts.model as dit
    import torch
    from irodori_tts.inference_runtime import _load_checkpoint_from_safetensors
    from irodori_tts.tokenizer import PretrainedTextTokenizer

    weights, config, _, backbone = _load_checkpoint_from_safetensors(
        checkpoint / "model.safetensors"
    )
    cfg = dit.ModelConfig(**config)
    if (cfg.flow_parameterization, cfg.latent_dim, cfg.latent_patch_size) != ("meanflow", 32, 1):
        raise ValueError("Expected the v4.1 Small-MF trial checkpoint")
    model = dit.TextToLatentRFDiT(
        cfg, pretrained_backbone_config=backbone, load_pretrained_backbone_weights=False
    ).eval()
    model.load_state_dict(weights, assign=True)
    tok = PretrainedTextTokenizer.from_pretrained(
        str(checkpoint / "tokenizer"), local_files_only=True
    )

    # Variants 1 and 2 change only future text or only future noise respectively.
    # The last row encodes just the common prefix, independently of both endings.
    prefix = "お待たせしました。"
    a, b = prefix + "明日は晴れです。", prefix + "今日は雨です。"
    ids, text_mask = tok.batch_encode([a, b, a, prefix])
    visible = int(text_mask[-1].sum())
    if not torch.all(ids[:, :visible] == ids[-1, :visible]):
        raise ValueError("The common prefix has different token boundaries")
    caption_ids, caption_mask = tok.batch_encode([row["caption"][0]] * 4)
    ref = read_latent(row)
    text, tm, speaker, sm, caption, cm = model.encode_conditions(
        text_input_ids=ids,
        text_mask=text_mask,
        caption_input_ids=caption_ids,
        caption_mask=caption_mask,
        ref_latent=ref.expand(4, -1, -1),
        ref_mask=torch.ones(4, ref.size(1), dtype=torch.bool),
    )
    frames, block = 16, 4
    rng = torch.Generator().manual_seed(42)
    noise = torch.randn(1, frames, 32, generator=rng).repeat(4, 1, 1)
    noise[2, block:] = torch.randn(frames - block, 32, generator=rng)

    def chunked_attention(q, k, v, plan):
        # JointAttention keys are [audio, text, reference, caption]. Release
        # the remaining text only from the second block on. Preserve padding.
        positions = torch.arange(frames) // block
        allowed = plan.kv_mask[:, None, :].expand(-1, frames, -1).clone()
        allowed[:, :, :frames] &= positions[None, :] <= positions[:, None]
        allowed[:, :block, frames + visible : frames + ids.size(1)] = False
        return dit.masked_sdpa(q, k, v, allowed[:, None, :, :])

    def sample(x, states, batch=slice(None)):
        kv = model.build_context_kv_cache(states[batch], speaker[batch], caption[batch])
        for step in range(4):
            velocity = model.forward_with_encoded_conditions(
                x_t=x,
                t=torch.full((len(x),), 1 - step / 4),
                delta_t=torch.full((len(x),), 0.25),
                text_state=states[batch],
                text_mask=tm[batch],
                speaker_state=speaker[batch],
                speaker_mask=sm[batch],
                caption_state=caption[batch],
                caption_mask=cm[batch],
                context_kv_cache=kv,
            )
            x = x - velocity / 4
        if not torch.isfinite(x).all():
            raise ValueError("Non-finite MeanFlow output")
        return x

    def differences(x):
        return {
            label: [float((x[0, part] - x[j, part]).abs().max()) for j in (1, 2)]
            for label, part in (("first", slice(None, block)), ("rest", slice(block, None)))
        }

    baseline = differences(sample(noise, text))
    with patch.object(dit, "context_attention", chunked_attention):
        masked = differences(sample(noise, text))
        frozen = text.clone()
        frozen[:, :visible] = text[-1:, :visible]
        result = sample(noise, frozen)
    guarded = differences(result)
    # Remove future audio entirely and use the prefix-only row for a second check.
    alone = sample(noise[-1:, :block], text, slice(-1, None))
    torch.testing.assert_close(alone, result[:1, :block], atol=1e-4, rtol=1e-4)
    if min(baseline["first"]) <= 1e-6 or min(guarded["rest"]) <= 1e-6:
        raise ValueError("An input perturbation had no effect on the control")
    if masked["first"][1] > 1e-6:
        raise ValueError("Block masking leaked future audio noise")
    if max(guarded["first"]) > 1e-6:
        raise ValueError("A future input changed the first block")
    return {
        "order": ["text", "noise"],
        "baseline": baseline,
        "masked": masked,
        "frozen": guarded,
        "standalone_max_abs": float((alone - result[:1, :block]).abs().max()),
    }


def check_decoder(codec_path, rows):
    import torch
    from irodori_tts.codec import DACVAECodec

    codec = DACVAECodec.load(
        repo_id=str(codec_path.resolve(strict=True)), device="cpu", dtype=torch.float32
    )
    hop = int(codec.model.hop_length)

    def first_block(z):
        pcm = codec.decode_latent(z)[0, 0]
        if len(pcm) != z.size(1) * hop or not torch.isfinite(pcm).all():
            raise ValueError("Invalid decoder output")
        return pcm[: 4 * hop]

    errors = []
    for row in rows:
        x = read_latent(row)[:, :20]
        if x.size(1) < 20:
            raise ValueError("Decoder comparison needs 20 frames")
        reference = first_block(x)
        errors.append(
            {
                extra: float((first_block(x[:, : 4 + extra]) - reference).abs().max())
                for extra in (0, 4, 6, 8)
            }
        )
    return {"sample_rate": codec.sample_rate, "hop": hop, "max_abs_by_extra_frames": errors}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Local MF trial directory")
    parser.add_argument("--codec", type=Path, help="Optional local DACVAE weights.pth")
    args = parser.parse_args()
    os.environ.update(
        HF_HUB_OFFLINE="1",
        IRODORI_ATTENTION_BACKEND="sdpa",
        CUDA_VISIBLE_DEVICES="",
        ROCR_VISIBLE_DEVICES="",
        HIP_VISIBLE_DEVICES="",
    )
    import torch

    torch.set_num_threads(1)
    data = {}
    for split in ("train", "valid"):
        manifest = args.root / f"{split}-manifest.jsonl"
        data[split] = [json.loads(line) for line in manifest.read_text().splitlines()]
    if len(data["train"]) < 4 or not data["valid"]:
        parser.error("Expected at least four training rows and one validation row")
    with torch.no_grad():
        report = {split: check_pairs(rows) for split, rows in data.items()}
        report["prefix"] = check_prefix(args.root / "reference-mf-1000", data["train"][0])
        if args.codec:
            report["decoder"] = check_decoder(args.codec, data["train"][:4])
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
