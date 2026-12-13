"""Validate the frozen replacement trial before authorizing an offline training run."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil

from common import PROTOCOL, atomic_json, sha
from corpus import phrase_reading, training_file
from evaluate import duration_check, evaluation_rows, summary
from prepare import verify_split
from revision_data import assert_partitions, records
from run import BINARY, ORIGINAL_GGUF, ORIGINAL_MF
from stream_demo import INSTRUCTIONS
from teacher import score_reading


def review_control(root: Path, tag: str, kind: str, steps: int, model: Path):
    report_path = root / "evaluation" / tag / "summary.json"
    report = json.loads(report_path.read_text())
    refs = {v: sha(root / "references" / f"inference-{v}.wav") for v in INSTRUCTIONS}
    if (not report.get("complete") or report["seed"] != 42 or report["kind"] != kind
            or report["steps"] != steps or report["reference_sha256"] != refs
            or report["sha256"] != sha(model)
            or report["protocol"] not in (PROTOCOL, "voice-matched-all-dev-v2")):
        raise ValueError(f"unexpected or incomplete control: {tag}")
    prior = root / "review" / f"raw-{tag}.json"
    if not prior.exists():
        shutil.copyfile(report_path, prior)
    elif json.loads(prior.read_text())["sha256"] != report["sha256"]:
        raise ValueError("changed control model")
    expected = [(row, voice) for row in evaluation_rows(kind) for voice in INSTRUCTIONS]
    rows = report["results"]
    changed = 0
    for row, (template, voice) in zip(rows, expected, strict=True):
        if (any(row[k] != value for k, value in template.items()) or row["voice"] != voice
                or row["instructions"] != INSTRUCTIONS[voice] or row["seed"] != 42 or row["steps"] != steps
                or row["screening"] != "kana-whisper" or row["audio_sha256"] != sha(Path(row["audio"]))):
            raise ValueError(f"mismatched control row: {row['id']}")
        score = score_reading(row["asr_text"], row["reading"], phrase_reading(row["phrase_group"]))
        changed += any(row[k] != v for k, v in score.items())
        row.update(score)
    report.update(summary(rows), protocol=PROTOCOL)
    report["by_split"] = {split: summary([r for r in rows if r["split"] == split])
                          for split in sorted({r["split"] for r in rows})}
    if kind == "dev":
        report["duration_vs_held_out_teacher"] = duration_check(rows, root / "valid-manifest.jsonl")
    if report["missing_signal"]:
        raise ValueError("missing control signal")
    report.setdefault("rescored_rows_changed", changed)
    atomic_json(report_path, report)
    return {k: v for k, v in report.items() if k not in ("results", "by_split")}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--parent", type=Path, required=True)
    args = parser.parse_args()
    root = args.root.resolve()
    if (root / "status.json").exists():
        raise RuntimeError("do not revise approval for an active or completed experiment")
    assert_partitions()
    train, valid = [records(root / f"{split}-manifest.jsonl") for split in ("train", "valid")]
    verify_split(train, valid)
    dataset = json.loads((root / "dataset-summary.json").read_text())
    latent_digests = json.loads((root / "review/latent-digests.json").read_text())
    if (len(train) != dataset["train_clips"] or len(valid) != dataset["valid_clips"]
            or dataset["training_sha256"] != sha(root / "train-manifest.jsonl")
            or dataset["validation_sha256"] != sha(root / "valid-manifest.jsonl")
            or len(latent_digests) != len(train) + len(valid)):
        raise ValueError("manifest changed since curation")
    for row in train + valid:
        if (sha(Path(row["latent_path"])) != latent_digests[row["latent_path"]]
                or sha(Path(row["audio"])) != row["audio_sha256"] or row["timing"]["review"]):
            raise ValueError("latent or waveform failed verification")
    for voice, digest in dataset["voices_sha256"].items():
        if sha(root / "references" / f"inference-{voice}.wav") != digest:
            raise ValueError("changed reference voice")
    previous = json.loads((args.parent / "status.json").read_text())
    end = datetime.fromisoformat(previous["deadline_at"])
    if (previous["status"] == "running" or (end - datetime.now(timezone.utc)).total_seconds() <= 120
            or shutil.disk_usage(root).free < 100 * 1024**3):
        raise RuntimeError("previous trial running, expired deadline, or insufficient storage")
    ref = root / "reference-mf-1000"
    snapshot = json.loads((ref / "snapshot.json").read_text())
    for filename, digest in snapshot["sha256"].items():
        if sha(ref / filename) != digest:
            raise ValueError("incumbent artifact changed")
    stream = json.loads((root / "review/stream/summary.json").read_text())
    if (stream["model"] != snapshot["sha256"]["candidate-F16.gguf"] or len(stream["records"]) != 12
            or any(r["cancelled"] or not r["warmup"] or r["steps"] != 4 or
                   r["activity"]["onset_s"] is None for r in stream["records"])):
        raise ValueError("stream comparison incomplete")
    controls = {
        "rf": review_control(root, "rf-control", "rf-dev", 40, root / "gguf/rf-control/candidate-F16.gguf"),
        "previous_rf": review_control(root, "previous-rf-dev", "rf-dev", 40, root / "gguf/previous-rf/candidate-F16.gguf"),
        "mf": review_control(root, "baseline-dev", "dev", 4, Path(ORIGINAL_GGUF)),
    }
    files = [
        "train-manifest.jsonl", "valid-manifest.jsonl", "dataset-summary.json",
        "review/post-trim.json", "review/latent-digests.json", "review/stream/summary.json",
        "evaluation/baseline-dev/summary.json", "evaluation/rf-control/summary.json",
        "evaluation/previous-rf-dev/summary.json",
        "reference-mf-1000/candidate-F16.gguf", "models/irodori-rf/model.safetensors",
        "models/kana-whisper-ggml/ggml-model.bin", "source-v4/irodori_tts/optim.py",
        "source-v4/configs/train_v4_small_lora.yaml", "source-v4/configs/train_v4_small_meanflow.yaml",
        "source-v4/train.py", "source-v4/convert_checkpoint_to_safetensors.py", "converter/upstream_convert.py",
        ORIGINAL_GGUF, ORIGINAL_MF, BINARY, str(training_file()),
    ]
    for pattern in ("runner/*", "references/inference-*.wav"):
        files += [str(p.relative_to(root)) for p in root.glob(pattern) if p.is_file()]
    digests = {name: sha(root / name) for name in files}
    approval = dict(ready=True, protocol=PROTOCOL, deadline_at=previous["deadline_at"],
                    reviewed_at=datetime.now(timezone.utc).isoformat(), parent=str(args.parent),
                    scope="offline training only", human_review="pending", controls=controls,
                    training_file=str(training_file()),
                    stream=stream["metrics"], sha256=digests)
    atomic_json(root / "review/ready.json", approval)
    print(json.dumps({k: v for k, v in approval.items() if k != "sha256"}, ensure_ascii=False))


if __name__ == "__main__":
    main()
