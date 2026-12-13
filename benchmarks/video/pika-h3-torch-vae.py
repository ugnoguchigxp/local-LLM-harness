#!/usr/bin/env python3
"""Decode an sd.cpp H3 latent with the installed Diffusers VAE, preserving source weights."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import struct
import subprocess
import time

import numpy as np
import torch
from diffusers import AutoencoderKLMiniMaxH3
from safetensors import safe_open
from torch.nn.attention import SDPBackend, sdpa_kernel


def converted_state(weights: Path, expected: dict) -> dict:
    state = {}
    with safe_open(str(weights), framework="pt", device="cpu") as source:
        for key in source.keys():
            if not key.startswith(("decoder.", "post_quant_conv.")) or key == "decoder.mask_token":
                continue
            k = key.replace("decoder.x_embedder.", "decoder.proj_in.")
            k = k.replace(".attn.to_out.", ".attn.to_out.0.")
            k = k.replace(".ff.w1.", ".ff.net.0.proj.").replace(".ff.w2.", ".ff.net.2.")
            value = source.get_tensor(key)
            if ".attn.to_qkv." in key:
                # Comfy stores [head, q|k|v, head_dim], Diffusers uses three projections.
                packed = value.reshape(32, 3, 64, *value.shape[1:])
                for i, branch in enumerate(("q", "k", "v")):
                    name = k.replace(".to_qkv.", ".to_" + branch + ".")
                    state[name] = packed[:, i].reshape(2048, *value.shape[1:]).contiguous().float()
            elif ".ff.w1." in key:
                # Original/Comfy gate|value -> Diffusers value|gate.
                gate, hidden = value.chunk(2, dim=0)
                state[k] = torch.cat((hidden, gate), dim=0).float()
            else:
                state[k] = value.float()
    missing = set(expected) - set(state)
    extra = set(state) - set(expected)
    wrong = [k for k in state if k in expected and state[k].shape != expected[k].shape]
    if missing or extra or wrong:
        raise RuntimeError(f"VAE conversion mismatch: missing={missing}, extra={extra}, shapes={wrong}")
    return state


def read_latent(path: Path) -> torch.Tensor:
    with path.open("rb") as stream:
        ndim, length, dtype = struct.unpack("<iii", stream.read(12))
        if dtype != 0 or ndim != 5:
            raise RuntimeError("expected 5D float32 H3 tensor")
        shape = struct.unpack("<" + "i" * ndim, stream.read(ndim * 4))
        stream.read(length)
        values = np.frombuffer(stream.read(), dtype="<f4").copy()
    # sd.cpp is [W,H,T,C,B] with W contiguous; Torch is [B,C,T,H,W].
    return torch.from_numpy(values.reshape(tuple(reversed(shape))))[:, :24].contiguous()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--latent", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--audio-source", type=Path)
    parser.add_argument("--still", action="store_true")
    args = parser.parse_args()
    started = time.monotonic()
    args.output.mkdir(parents=True, exist_ok=True)
    config = json.loads(args.config.read_text())
    with torch.device("meta"):
        model = AutoencoderKLMiniMaxH3.from_config(config)
    # The decoder never uses encoder/quant_conv, so keep them out of RAM/GPU.
    del model.encoder
    del model.quant_conv
    state = converted_state(args.weights, model.state_dict())
    count = len(state)
    model.load_state_dict(state, strict=True, assign=True)
    del state
    # Nonpersistent buffers are absent from state_dict and still on meta after assign=True.
    rotary_dim = int(config["decoder_attention_head_dim"] * config["decoder_rope_dim_ratio"])
    model.decoder.rope.inv_freq = 1.0 / config["decoder_rope_theta"] ** torch.arange(
        0, 1, 6 / rotary_dim, dtype=torch.float32)
    if any(value.is_meta for value in model.buffers()):
        raise RuntimeError("unmaterialized VAE buffer")
    model.requires_grad_(False).eval().to(device="cuda", dtype=torch.float32)
    torch.set_num_threads(8)
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.cuda.reset_peak_memory_stats()
    normalized = read_latent(args.latent).to(device="cuda", dtype=torch.float32)
    if args.still:
        normalized = normalized[:, :, :1].repeat(1, 1, 5, 1, 1)
    mean = torch.tensor(config["latents_mean"], device="cuda").view(1, 24, 1, 1, 1)
    std = torch.tensor(config["latents_std"], device="cuda").view(1, 24, 1, 1, 1)
    load_seconds = time.monotonic() - started
    with torch.inference_mode(), sdpa_kernel(SDPBackend.MATH):
        if args.still:
            pixels = model._decode_clip(normalized * std + mean)[0, :, 3:4].float()
        else:
            pixels = model.decode(normalized * std + mean, return_dict=False)[0][0].float()
        pixel_mean = torch.tensor([0.485, 0.456, 0.406], device="cuda").view(3, 1, 1, 1)
        pixel_std = torch.tensor([0.229, 0.224, 0.225], device="cuda").view(3, 1, 1, 1)
        pixels = (pixels * pixel_std + pixel_mean).clamp(0, 1)
        if not bool(torch.isfinite(pixels).all()):
            raise RuntimeError("nonfinite decoded pixels")
        frames = pixels.permute(1, 2, 3, 0).mul(255).round().to(torch.uint8).cpu().numpy()
    peak = torch.cuda.max_memory_allocated()
    decode_seconds = time.monotonic() - started - load_seconds
    if args.still:
        from PIL import Image
        Image.fromarray(frames[0]).save(args.output / "torch-roundtrip.png")
        target = args.output / "torch-roundtrip.png"
    else:
        target = args.output / "pika-q6-5s.mp4"
        command = ["ffmpeg", "-nostdin", "-v", "error", "-n", "-f", "rawvideo", "-pix_fmt", "rgb24",
                   "-s", f"{frames.shape[2]}x{frames.shape[1]}", "-r", "24", "-i", "pipe:0"]
        if args.audio_source:
            command.extend(["-i", str(args.audio_source), "-map", "0:v:0", "-map", "1:a:0",
                            "-c:a", "aac", "-b:a", "192k"])
        command.extend(["-t", "5", "-c:v", "libx264", "-crf", "18", "-pix_fmt", "yuv420p",
                        "-movflags", "+faststart", str(target)])
        subprocess.run(command, input=frames.tobytes(), check=True)
    report = {"target": str(target), "torch": torch.__version__, "hip": torch.version.hip,
              "mappedTensors": count, "precision": "f32 arithmetic; upcast existing F16 source weights",
              "loadSeconds": load_seconds, "decodeSeconds": decode_seconds,
              "totalSeconds": time.monotonic() - started, "peakGpuAllocatedBytes": peak,
              "decodedFrames": int(frames.shape[0]), "width": int(frames.shape[2]), "height": int(frames.shape[1]),
              "sourceLatent": str(args.latent), "sourceWeights": str(args.weights)}
    (args.output / "torch-report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report), flush=True)


if __name__ == "__main__":
    main()
