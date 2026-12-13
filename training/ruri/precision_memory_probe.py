"""Check whether freed CPU loading buffers explain FP16 process memory usage."""

import argparse
import ctypes
import gc
import json
import os
from pathlib import Path
import subprocess
import sys

from compare_precision import snapshot, write_json


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--precision", choices=("fp32", "fp16"))
    args = parser.parse_args()
    if not args.precision:
        for precision in ("fp32", "fp16"):
            subprocess.run([sys.executable, __file__, "--precision", precision], check=True)
        return
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    torch.set_num_threads(2)
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cuda.enable_flash_sdp(False)
    torch.backends.cuda.enable_mem_efficient_sdp(False)
    torch.backends.cuda.enable_math_sdp(True)
    root = Path(os.environ["RURI_TRAIN_ROOT"])
    model_path = root / "outputs/kit-top6-conversation20/runs/k10-real-conv20-s0"
    tokenizer = AutoTokenizer.from_pretrained(model_path, local_files_only=True, fix_mistral_regex=False)
    model = AutoModelForSequenceClassification.from_pretrained(
        model_path, local_files_only=True, dtype=getattr(torch, "float32" if args.precision == "fp32" else "float16"),
        attn_implementation="sdpa", reference_compile=False,
    ).to("cuda").eval()
    enc = tokenizer(["こんにちは", "明日の天気を教えて"], ["会話を返す", "天気を検索する"],
                    padding=True, return_tensors="pt").to("cuda")
    with torch.inference_mode():
        for _ in range(3):
            expected = model(**enc).logits.float().tolist()
    torch.cuda.synchronize()
    before = snapshot(torch, 4092)
    gc.collect()
    allocator = ctypes.CDLL("libc.so.6")
    allocator.malloc_trim.argtypes = [ctypes.c_size_t]
    allocator.malloc_trim.restype = ctypes.c_int
    trim_result = allocator.malloc_trim(0)
    after = snapshot(torch, 4092)
    with torch.inference_mode():
        observed = model(**enc).logits.float().tolist()
    assert expected == observed, "Loading-buffer release changed model output"
    result = {"precision": args.precision, "before_trim": before, "after_trim": after,
              "malloc_trim_result": trim_result, "output_unchanged": True,
              "note": "One-time explicit CPU allocator trim in a measurement process; no production service changed."}
    write_json(root / "reports/precision-comparison-20261103" / f"{args.precision}-loading-buffers.json", result)
    print(json.dumps({"precision": args.precision,
                      "before_pss": before["process"]["Pss_bytes"],
                      "after_pss": after["process"]["Pss_bytes"],
                      "gpu_driver": after["gpu_driver_used_bytes"]}), flush=True)


if __name__ == "__main__":
    main()
