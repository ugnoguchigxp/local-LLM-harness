"""Compare fixed-weight FP32/FP16 inference in separate short-lived processes."""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import statistics
import subprocess
import sys
import time


def write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def process_memory(pid):
    path = Path(f"/proc/{pid}/smaps_rollup")
    if not path.exists():
        return None
    values = {}
    for line in path.read_text().splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[2] == "kB":
            values[parts[0].rstrip(":") + "_bytes"] = int(parts[1]) * 1024
    return values


def snapshot(torch, expression_pid):
    driver = json.loads(subprocess.check_output(
        ["rocm-smi", "--showpids", "--json"], text=True
    ))
    entry = driver["system"].get(f"PID{os.getpid()}")
    return {
        "process": process_memory(os.getpid()),
        "expression_process": process_memory(expression_pid),
        "gpu_driver_used_bytes": int(entry.split(",")[2].strip()) if entry else None,
        "cuda_allocated_bytes": torch.cuda.memory_allocated(),
        "cuda_reserved_bytes": torch.cuda.memory_reserved(),
        "cuda_peak_allocated_bytes": torch.cuda.max_memory_allocated(),
    }


def worker(args):
    import torch
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    if not torch.version.hip or not torch.cuda.is_available():
        raise RuntimeError("This comparison requires the existing ROCm GPU environment")
    torch.set_num_threads(2)
    torch.manual_seed(0)
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cuda.enable_flash_sdp(False)
    torch.backends.cuda.enable_mem_efficient_sdp(False)
    torch.backends.cuda.enable_math_sdp(True)
    torch.cuda.init()
    baseline = snapshot(torch, args.expression_pid)
    dtype = torch.float32 if args.worker == "fp32" else torch.float16
    tokenizer = AutoTokenizer.from_pretrained(
        args.model, local_files_only=True, trust_remote_code=False, fix_mistral_regex=False
    )
    model = AutoModelForSequenceClassification.from_pretrained(
        args.model, local_files_only=True, trust_remote_code=False,
        dtype=dtype, attn_implementation="sdpa", reference_compile=False,
    ).to("cuda").eval()
    parameter_dtypes = sorted({str(p.dtype) for p in model.parameters()})
    if parameter_dtypes != [str(dtype)]:
        raise RuntimeError(f"Unexpected model parameter types: {parameter_dtypes}")
    warm_input = tokenizer(
        ["こんにちは", "明日の天気を教えて"], ["会話を返す", "天気を検索する"],
        truncation=True, max_length=512, padding=True, return_tensors="pt",
    ).to("cuda")
    with torch.inference_mode():
        for _ in range(3):
            model(**warm_input)
        torch.cuda.synchronize()
        warm = snapshot(torch, args.expression_pid)
        del warm_input
        rows = [json.loads(line) for line in args.rows.read_text().splitlines()]
        docs = json.loads(args.rows.with_name("docs.json").read_text())
        latencies = []
        results = {}
        max_tokens = 0
        for index, row in enumerate(rows, 1):
            started = time.perf_counter()
            enc = tokenizer(
                [row["text"][:400]] * len(row["cands"]),
                [docs[candidate] for candidate in row["cands"]],
                truncation=True, max_length=512, padding=True, return_tensors="pt",
            ).to("cuda")
            logits = model(**enc).logits[:, 0].float()
            if not torch.isfinite(logits).all():
                raise RuntimeError(f"Non-finite output for {row['id']}")
            # Keep postprocessing identical in both modes; avoid rounding sigmoid to FP16.
            scores = logits.sigmoid().tolist()
            raw_logits = logits.tolist()
            torch.cuda.synchronize()
            latencies.append(1000 * (time.perf_counter() - started))
            max_tokens = max(max_tokens, enc["input_ids"].shape[1])
            results[row["id"]] = {
                "scores": dict(zip(row["cands"], scores)),
                "logits": dict(zip(row["cands"], raw_logits)),
            }
            del enc, logits
            if index % 100 == 0:
                print(args.worker, index, "/", len(rows), flush=True)
        after_dataset = snapshot(torch, args.expression_pid)
    write_json(args.out / f"{args.worker}.json", {
        "precision": args.worker, "device": torch.cuda.get_device_name(),
        "torch": torch.__version__, "parameter_dtypes": parameter_dtypes,
        "parameter_count": sum(p.numel() for p in model.parameters()),
        "parameter_bytes": sum(p.numel() * p.element_size() for p in model.parameters()),
        "baseline": baseline, "after_short_warmup": warm, "after_dataset": after_dataset,
        "max_tokens_observed": max_tokens, "input_rows": len(rows),
        "candidate_pairs": sum(len(row["cands"]) for row in rows),
        "latency_median_ms": statistics.median(latencies),
        "latency_p95_ms": sorted(latencies)[int(len(latencies) * 0.95)],
        "results": results,
    })
    print(args.worker, "complete", flush=True)


def digest(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def main():
    root = Path(os.environ["RURI_TRAIN_ROOT"]).resolve()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, default=root / "outputs/kit-top6-conversation20/runs/k10-real-conv20-s0")
    parser.add_argument("--rows", type=Path, default=root / "received/ruri_finetune_kit/data/rows.jsonl")
    parser.add_argument("--out", type=Path, default=root / "reports/precision-comparison-20261103")
    parser.add_argument("--expression-pid", type=int, default=4092)
    parser.add_argument("--worker", choices=("fp32", "fp16"))
    args = parser.parse_args()
    args.out = args.out.resolve()
    if not args.out.is_relative_to(root) or args.out == root:
        parser.error("Results must be inside the external runtime directory")
    args.out.mkdir(parents=True, exist_ok=True)
    if args.worker:
        worker(args)
        return
    weights_hash = digest(args.model / "model.safetensors")
    for precision in ("fp32", "fp16"):
        subprocess.run([
            sys.executable, str(Path(__file__).resolve()), "--worker", precision,
            "--model", str(args.model), "--rows", str(args.rows), "--out", str(args.out),
            "--expression-pid", str(args.expression_pid),
        ], check=True)
    import numpy as np

    fp32, fp16 = [json.loads((args.out / f"{precision}.json").read_text()) for precision in ("fp32", "fp16")]
    assert set(fp32["results"]) == set(fp16["results"])
    differences = []
    logit_differences = []
    changes = []
    complete_order_matches = 0
    for row_id, row32 in fp32["results"].items():
        row16 = fp16["results"][row_id]
        assert set(row32["scores"]) == set(row16["scores"])
        for candidate, value in row32["scores"].items():
            differences.append(abs(value - row16["scores"][candidate]))
            logit_differences.append(abs(row32["logits"][candidate] - row16["logits"][candidate]))
        order32 = sorted(row32["scores"], key=row32["scores"].get, reverse=True)
        order16 = sorted(row16["scores"], key=row16["scores"].get, reverse=True)
        complete_order_matches += order32 == order16
        if order32[0] != order16[0]:
            changes.append({"id": row_id, "fp32_top": order32[0], "fp16_top": order16[0]})
    summary = {
        "observed_at": datetime.now(timezone.utc).isoformat(),
        "model": str(args.model), "model_sha256": weights_hash,
        "weights_unchanged": weights_hash == digest(args.model / "model.safetensors"),
        "input_sha256": digest(args.rows), "docs_sha256": digest(args.rows.with_name("docs.json")),
        "script_sha256": digest(Path(__file__)),
        "evaluation_labels_available": False,
        "comparison_is_numerical_agreement_not_accuracy": True,
        "rows": len(fp32["results"]), "candidate_pairs": len(differences),
        "top1_agreement": 1 - len(changes) / len(fp32["results"]),
        "top1_changes": changes, "complete_order_matches": complete_order_matches,
        "score_absolute_difference": {"mean": float(np.mean(differences)), "p95": float(np.percentile(differences, 95)), "max": max(differences)},
        "logit_absolute_difference": {"mean": float(np.mean(logit_differences)), "max": max(logit_differences)},
        "modes": {mode: {key: value for key, value in data.items() if key != "results"} for mode, data in (("fp32", fp32), ("fp16", fp16))},
        "memory_notes": "Process PSS and GPU driver accounting can overlap on UMA. Torch allocated/reserved are within driver memory; do not sum them again. Sequential processes, short warmup then 394 kit rows, no training or service changes.",
    }
    if not summary["weights_unchanged"]:
        raise RuntimeError("Source weights changed during comparison")
    write_json(args.out / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2), flush=True)


if __name__ == "__main__":
    main()
