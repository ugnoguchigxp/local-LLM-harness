"""Compare old/new models on the supplied TRAINING pairs, not held-out accuracy."""

from collections import Counter, defaultdict
import gc
import json
import os
from pathlib import Path
import sys

import torch
import torch.nn.functional as functional

sys.path.insert(0, str(Path(__file__).resolve().parent / "kit"))
from runtime import load_model
from restore_delta import sha256


def score(path, rows, ids):
    tokenizer, model = load_model(path, "cuda")
    model.eval()
    logits = []
    with torch.inference_mode():
        for start in range(0, len(rows), 16):
            batch = rows[start:start + 16]
            encoded = tokenizer([row["q"] for row in batch], [row["doc"] for row in batch],
                                truncation=True, max_length=256, padding=True, return_tensors="pt").to("cuda")
            logits.extend(model(**encoded).logits[:, 0].cpu().tolist())
    values = torch.tensor(logits)
    if not torch.isfinite(values).all():
        raise ValueError("Nonfinite logits")
    grouped = defaultdict(list)
    for row, value in zip(rows, values.sigmoid().tolist(), strict=True):
        grouped[row["q"]].append({"candidate": ids[row["doc"]], "label": row["label"], "score": value})
    correct = Counter()
    total = Counter()
    predictions = []
    for query, candidates in grouped.items():
        gold = next(row["candidate"] for row in candidates if row["label"] == 1)
        selected = max(candidates, key=lambda row: row["score"])["candidate"]
        total[gold] += 1
        correct[gold] += selected == gold
        predictions.append({"q": query, "gold": gold, "top1": selected, "candidates": candidates})
    report = {
        "checkpoint": str(path), "checkpoint_sha256": sha256(path / "model.safetensors"),
        "training_query_top1_correct": sum(correct.values()), "training_queries": len(grouped),
        "by_gold": {key: {"correct": correct[key], "total": total[key]} for key in total},
        "training_pair_bce_eval_mode": functional.binary_cross_entropy_with_logits(
            values, torch.tensor([float(row["label"]) for row in rows])).item(),
        "predictions": predictions,
    }
    del tokenizer, model, encoded
    gc.collect()
    torch.cuda.empty_cache()
    return report


def main():
    root = Path(os.environ["RURI_TRAIN_ROOT"])
    received = root / "received/structure-v1-20261103"
    rows = [json.loads(line) for line in (received / "pairs/structure-v1.jsonl").read_text().splitlines()]
    docs = json.loads((received / "data/docs.json").read_text())
    models = {
        "previous": root / "outputs/kit-top6-conversation20/runs/k10-real-conv20-s0",
        "retrained": root / "outputs/kit-top6-structure-v1/ruri-conv20-structure-v1-s0-fp32-v1",
    }
    report = {"purpose": "Training-fit diagnostic only; these 63 queries and 290 pairs are in the new training set.",
              "heldout_accuracy": None, "candidate_policy": "Only the candidates explicitly supplied per query; 4 or 5, not every available tool.",
              "models": {name: score(path, rows, {value: key for key, value in docs.items()}) for name, path in models.items()}}
    destination = root / "reports/structure-v1/training-fit.json"
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    print(json.dumps({name: {key: value for key, value in result.items() if key != "predictions"} for name, result in report["models"].items()}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
