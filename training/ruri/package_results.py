"""Validate the three k10 runs and create portable score/model ZIP archives."""

from datetime import datetime, timezone
import argparse
import hashlib
import json
import math
import os
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

import numpy as np
from safetensors import safe_open


def sha256(path):
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--conversation20', action='store_true')
    args = parser.parse_args()
    root = Path(os.environ["RURI_TRAIN_ROOT"])
    source = Path(__file__).resolve().parent
    experiment = "kit-top6-conversation20" if args.conversation20 else "kit-top6"
    run_prefix = "k10-real-conv20-s" if args.conversation20 else "k10-real-s"
    delivery = "delivery-conversation20-20261103" if args.conversation20 else "delivery-k10-20261103"
    archive_prefix = "ruri-conversation20" if args.conversation20 else "ruri-k10"
    condition = "k10-real, conversation queries 20 instead of 10, seeds 0/1/2, top six layers" if args.conversation20 else "k10-real, seeds 0/1/2, top six layers"
    runs = root / "outputs" / experiment / "runs"
    data = root / "received" / "ruri_finetune_kit"
    pair_directory = root / "data/conversation20" if args.conversation20 else data / "pairs"
    data_manifest = json.loads((pair_directory / "manifest.json").read_text()) if args.conversation20 else None
    rows = [json.loads(line) for line in (data / "data/rows.jsonl").read_text().splitlines()]
    candidates = {row["id"]: set(row["cands"]) for row in rows}
    config = json.loads((source / "model.json").read_text())
    base_weights = root / "models" / f"{config['model_id'].split('/')[-1]}-{config['revision']}" / "model.safetensors"
    scores = [runs / "zs.json"]
    records = []
    models = []
    for seed in range(3):
        directory = runs / f"{run_prefix}{seed}"
        meta_path = directory / "meta.json"
        meta = json.loads(meta_path.read_text())
        expected = {"seed": seed, "full": False, "layers": 6, "epochs": 2,
                    "lr": 2e-5, "bs": 16, "max_length": 256, "precision": "fp32",
                    "base_model": config["model_id"], "revision": config["revision"],
                    "trainable_params": 57224449, "attention": "sdpa-math", "device": "cuda"}
        if args.conversation20:
            expected["data_condition"] = "conversation20"
        for name, value in expected.items():
            if meta[name] != value:
                raise ValueError(f"{directory.name}: unexpected {name}: {meta[name]}")
        if len(meta["loss"]) != 2 or not all(math.isfinite(loss) for loss in meta["loss"]):
            raise ValueError(f"{directory.name}: invalid epoch losses")
        pair_path = pair_directory / f"{directory.name}.jsonl"
        record = {"run": directory.name, "metadata": meta,
                  "pairs_sha256": sha256(pair_path),
                  "pairs": len(pair_path.read_text().splitlines()),
                  "model_sha256": sha256(directory / "model.safetensors")}
        if args.conversation20:
            record["data_preparation"] = data_manifest["runs"][directory.name]
            if record["pairs_sha256"] != record["data_preparation"]["pairs_sha256"]:
                raise ValueError("Prepared dataset hash differs from its manifest")
            if record["data_preparation"]["conversation_queries_after"] != 20:
                raise ValueError("Expected 20 distinct conversation queries")
            previous_directory = root / "outputs/kit-top6/runs" / f"k10-real-s{seed}"
            record["previous_model_sha256"] = sha256(previous_directory / "model.safetensors")
            if record["previous_model_sha256"] == record["model_sha256"]:
                raise ValueError("Conversation20 checkpoint equals the previous checkpoint")
        changed = []
        with safe_open(base_weights, framework="numpy") as original, safe_open(
            directory / "model.safetensors", framework="numpy"
        ) as trained:
            if set(original.keys()) != set(trained.keys()):
                raise ValueError(f"{directory.name}: model parameter names differ")
            for name in original.keys():
                before, after = original.get_tensor(name), trained.get_tensor(name)
                if before.shape != after.shape or not np.isfinite(after).all():
                    raise ValueError(f"{directory.name}: invalid weights: {name}")
                differs = not np.array_equal(before, after)
                frozen = name.startswith("model.embeddings.") or (
                    name.startswith("model.layers.") and int(name.split(".")[2]) < 19
                )
                if frozen and differs:
                    raise ValueError(f"{directory.name}: frozen parameter changed: {name}")
                if differs:
                    changed.append(name)
        for layer in range(19, 25):
            if not any(name.startswith(f"model.layers.{layer}.") for name in changed):
                raise ValueError(f"{directory.name}: layer {layer} did not change")
        if not any(not name.startswith("model.") for name in changed):
            raise ValueError(f"{directory.name}: classification head did not change")
        record["weight_validation"] = {"finite": True, "frozen_parameters_unchanged": True,
                                       "updated_parameters": changed}
        records.append(record)
        scores.extend([directory / "scores.json", meta_path])
        for filename in ("model.safetensors", "config.json", "tokenizer.json",
                         "tokenizer_config.json", "special_tokens_map.json"):
            path = directory / filename
            if not path.is_file():
                raise FileNotFoundError(path)
            models.append(path)
        if (directory / "tokenizer.model").is_file():
            models.append(directory / "tokenizer.model")

    for path in scores:
        if path.name == "meta.json":
            continue
        result = json.loads(path.read_text())
        if set(result["rr"]) != set(candidates):
            raise ValueError(f"{path}: score IDs differ from input")
        for row_id, values in result["rr"].items():
            if set(values) != candidates[row_id] or not all(
                isinstance(value, (int, float)) and math.isfinite(value) and 0 <= value <= 1
                for value in values.values()
            ):
                raise ValueError(f"{path}: invalid candidate scores for {row_id}")
        for metric in ("ms_p50", "ms_p95", "ms_mean"):
            if not math.isfinite(result[metric]) or result[metric] < 0:
                raise ValueError(f"{path}: invalid latency")

    manifest = {
        "created_at": datetime.now(timezone.utc).isoformat(),
        "model": config, "training_condition": condition,
        "evaluation_inputs": len(rows), "candidate_scores_per_model": sum(len(r["cands"]) for r in rows),
        "evaluation_composition_note": "Kit README describes dev 177 + test 217; rows contain neither split nor labels.",
        "evaluation_labels_available": False, "runs": records,
        "files_sha256": {str(path.relative_to(runs)): sha256(path) for path in scores + models},
    }
    output = root / "outputs" / delivery
    output.mkdir(parents=True, exist_ok=True)
    manifest_path = output / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n")
    readme = output / "README.html"
    readme_text = '''<article lang="ja">
<h1>Ruri reranker k10追加学習の返却物</h1>
<p>各ツール最大10件の実発話、seed 0・1・2の3本。元モデルはcl-nagoya/ruri-v3-reranker-310m。
上位6層・final_norm・分類ヘッドをFP32、batch 16、2 epoch、AdamW lr 2e-5、BCEで学習した。</p>
<p>runs/zs.jsonが追加学習前、runs/k10-real-s0〜s2のscores.jsonが学習後の394件分のスコア。
meta.jsonに各条件とlossを記録した。394件には提供者説明上dev 177件とtest 217件を含む。
正解ラベルは受領しておらず精度は算出していない。
3 seedは同列の試行であり、最良モデルの選別は行っていない。</p>
<p>results.zipにはスコアと記録、models.zipには加えて3本の完全なモデルとTokenizerが入る。
models.zipを展開したディレクトリからの読込み例:</p>
<pre><code>from transformers import AutoTokenizer, AutoModelForSequenceClassification
path = "runs/k10-real-s0"
tokenizer = AutoTokenizer.from_pretrained(path, local_files_only=True, fix_mistral_regex=False)
model = AutoModelForSequenceClassification.from_pretrained(
    path, local_files_only=True, attn_implementation="sdpa", reference_compile=False
)
</code></pre>
<p>manifest.jsonに入力・モデル・スコアのSHA-256、reproducibilityに実行コードと依存定義、
provenanceに受領キット・元モデルのハッシュを保存した。学習データと元モデルの重みは同梱していない。</p>
</article>\n'''
    if args.conversation20:
        readme_text = readme_text.replace("k10追加学習", "会話20種類への増量学習")
        readme_text = readme_text.replace("各ツール最大10件の実発話、", "各ツール最大10件を維持し、会話発話だけ10種類から20種類に増やした条件、")
        readme_text = readme_text.replace("k10-real-s", run_prefix)
        readme_text = readme_text.replace("<p>manifest.json", "<p>前回の学習ペアをすべて保持し、別seedでもともと学習用だった会話発話を10種類ずつ追加した。元モデルから2 epoch学習し直しており、前回checkpointからの継続ではない。data-preparation.jsonに出所と入力hashを記録した。</p>\n<p>manifest.json")
    readme.write_text(readme_text)
    files = [(path, "runs/" + str(path.relative_to(runs))) for path in scores]
    files.append((manifest_path, "manifest.json"))
    files.append((readme, "README.html"))
    for filename in ("model.json", "pyproject.toml", "uv.lock", ".python-version",
                     "env.sh", "setup.sh", "run.sh", "prepare_model.py", "import_kit.py", "smoke.py",
                     "package_results.py", "prepare_conversation20.py", "run_conversation20.sh",
                     "kit/train.py", "kit/score.py", "kit/runtime.py", "kit/run_all.sh"):
        files.append((source / filename, "reproducibility/" + filename))
    for filename in ("kit-manifest.json", "model-manifest.json", "runtime-smoke.json"):
        files.append((root / "reports" / filename, "provenance/" + filename))
    if args.conversation20:
        files.append((pair_directory / "manifest.json", "data-preparation.json"))
        for seed in range(3):
            previous = root / "outputs/kit-top6/runs" / f"k10-real-s{seed}"
            for name in ("scores.json", "meta.json"):
                files.append((previous / name, f"comparison/k10-real-s{seed}/{name}"))
    archives = []
    for name, include_models in ((archive_prefix + "-results.zip", False), (archive_prefix + "-models.zip", True)):
        path = output / name
        temporary = path.with_suffix(".zip.tmp")
        members = files + ([(p, "runs/" + str(p.relative_to(runs))) for p in models] if include_models else [])
        with ZipFile(temporary, "w", ZIP_DEFLATED, compresslevel=1, allowZip64=True) as archive:
            for member, archive_name in members:
                archive.write(member, archive_name)
        with ZipFile(temporary) as archive:
            damaged = archive.testzip()
            if damaged is not None:
                raise ValueError(f"ZIP integrity check failed: {damaged}")
            if set(archive.namelist()) != {name for _, name in members}:
                raise ValueError("ZIP file list mismatch")
        temporary.replace(path)
        archives.append({"path": str(path), "bytes": path.stat().st_size, "sha256": sha256(path)})
        print(json.dumps(archives[-1]), flush=True)
    report = root / "reports" / ("conversation20-delivery.json" if args.conversation20 else "k10-delivery.json")
    report.write_text(json.dumps({"status": "passed", "archives": archives, "manifest": str(manifest_path)}, indent=2) + "\n")
    (output / "SHA256SUMS").write_text("".join(
        f"{archive['sha256']}  {Path(archive['path']).name}\n" for archive in archives
    ))
    print(f"Verified delivery: {report}")


if __name__ == "__main__":
    main()
