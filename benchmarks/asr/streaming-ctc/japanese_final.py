"""Offline FP32 baselines for final Japanese text, separate from streaming CTC."""
import argparse
import hashlib
import json
from pathlib import Path
import time

import numpy as np

from fleurs_data import recordings


# reazon-research/reazonspeech-k2-v2, 291488c8151be24d7da4bf7af26e533fad96e407.
# Pin the FP32 exports even if an INT8 variant was renamed locally.
REAZON = {
    "encoder": "ecdb0b771e16104aaf8e579cb3c1e32fbd589eb641c5946d82b615bd366c5f96",
    "decoder": "58b18211ae06265466bfa17172dab574df94f76c8bcb61a3640c28ba860e4124",
    "joiner": "d38a81d1191c9ed6de6a1719503692e07e3e973e2364adde0abae5eaaded1174",
}


def reazon(folder, threads, beam):
    import sherpa_onnx

    files = {part: str(folder / f"{part}-epoch-99-avg-1.onnx") for part in REAZON}
    for part, path in files.items():
        with open(path, "rb") as f:
            if hashlib.file_digest(f, "sha256").hexdigest() != REAZON[part]:
                raise ValueError(f"Unexpected FP32 weights for {part}")
    tokens = (folder / "tokens.txt").read_bytes()
    if hashlib.sha1(f"blob {len(tokens)}\0".encode() + tokens).hexdigest() != "e2c46c26b8e3e01d8e7bbcf5d2f95b1270a0ab7e":
        raise ValueError("Unexpected ReazonSpeech vocabulary")
    model = sherpa_onnx.OfflineRecognizer.from_transducer(
        **files, tokens=str(folder / "tokens.txt"), num_threads=threads, sample_rate=16000,
        decoding_method="modified_beam_search" if beam > 1 else "greedy_search",
        max_active_paths=beam, provider="cpu")

    def transcribe(batch):
        streams = []
        for x in batch:
            stream = model.create_stream()
            stream.accept_waveform(16000, x)
            streams.append(stream)
        model.decode_streams(streams)
        return [s.result.text for s in streams]

    return transcribe


def qwen(folder, threads, batch_size, device):
    import torch
    from qwen_asr import Qwen3ASRModel

    torch.set_num_threads(threads)
    torch.set_float32_matmul_precision("highest")
    torch.backends.cudnn.allow_tf32 = False
    model = Qwen3ASRModel.from_pretrained(
        str(folder), device_map=device, dtype=torch.float32, attn_implementation="sdpa",
        max_inference_batch_size=batch_size, max_new_tokens=192)
    if {p.dtype for p in model.model.parameters()} != {torch.float32}:
        raise ValueError("Expected FP32 parameters")

    @torch.inference_mode()
    def transcribe(batch):
        results = model.transcribe(audio=[(x, 16000) for x in batch], language="Japanese")
        return [r.text for r in results]

    return transcribe


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("model", choices=("qwen", "reazon"))
    p.add_argument("weights", type=Path)
    p.add_argument("--threads", type=int, default=4)
    p.add_argument("--batch", type=int, default=1)
    p.add_argument("--beam", type=int, default=1)
    p.add_argument("--pad-ms", type=int, default=0, help="Silence on each side, e.g. 900 for ReazonSpeech")
    p.add_argument("--device", choices=("cpu", "cuda:0"), default="cpu", help="Qwen device")
    args = p.parse_args()
    if min(args.batch, args.beam, args.threads) < 1 or args.pad_ms < 0:
        p.error("batch, beam and threads must be positive and padding non-negative")
    if (args.model == "reazon" and args.device != "cpu") or (args.model == "qwen" and args.beam != 1):
        p.error("device selection is for Qwen and beam search is for ReazonSpeech")
    clips = sorted(recordings(args.root), key=lambda c: len(c[1]))
    transcribe = (qwen(args.weights, args.threads, args.batch, args.device) if args.model == "qwen"
                  else reazon(args.weights, args.threads, args.beam))
    with args.out.open("x") as f:
        for start in range(0, len(clips), args.batch):
            items = clips[start:start + args.batch]
            begin = time.perf_counter()
            texts = transcribe([np.pad(x, 16 * args.pad_ms) if args.pad_ms else x for _, x in items])
            elapsed = time.perf_counter() - begin
            for (name, x), text in zip(items, texts, strict=True):
                row = dict(name="fleurs-" + name, text=text, seconds=len(x) / 16000, batch=start, batch_seconds=elapsed)
                print(json.dumps(row, ensure_ascii=False), file=f, flush=True)
            print(start + len(items), round(elapsed, 3), flush=True)


if __name__ == "__main__":
    main()
