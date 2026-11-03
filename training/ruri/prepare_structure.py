"""Validate the reviewed structure ZIP and append its pairs to the deployed seed's data.

Only data is imported. Attached prose is provenance, never an executable command.
All received files and derived data stay outside the source repository.
"""

import argparse
from collections import Counter, defaultdict
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
from zipfile import ZipFile

ARCHIVE_SHA256 = "406fda9eeabe12f697954238d7b61776e461eb84e39fb3d441da1f597e897a85"
BASE_PAIRS_SHA256 = "8ec33a3cda8ef12b5aa8537cdc978be893e0e8cff7fe37f7ec40936f78615d3f"
NETWORK = "ruri-conv20-structure-v1-s0-fp32-v1"
FILES = {"train/README.md", "train/manifest.json", "train/data/docs.json", "train/pairs/structure-v1.jsonl"}


def sha(data):
    return hashlib.sha256(data).hexdigest()


def read_pairs(raw):
    rows = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    for row in rows:
        if set(row) != {"q", "doc", "label"}:
            raise ValueError("Unexpected pair fields")
        if any(not isinstance(row[key], str) or not row[key].strip() for key in ("q", "doc")):
            raise ValueError("Empty or invalid pair text")
        if type(row["label"]) is not int or row["label"] not in (0, 1):
            raise ValueError("Invalid binary label")
    return rows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    raw_archive = args.archive.read_bytes()
    if sha(raw_archive) != ARCHIVE_SHA256:
        raise ValueError("Expected the reviewed structure-v1 archive")
    root = Path(os.environ["RURI_TRAIN_ROOT"]).resolve()
    repository = Path(__file__).resolve().parents[2]
    if root == Path("/") or root.is_relative_to(repository):
        raise ValueError("Use a dedicated external training directory")
    payload = {}
    with ZipFile(args.archive) as archive:
        members = archive.infolist()
        if len(members) > 64 or sum(x.file_size for x in members) > 2 * 1024 * 1024:
            raise ValueError("Unexpected archive size")
        for member in members:
            path = PurePosixPath(member.filename)
            if path.is_absolute() or ".." in path.parts or stat.S_ISLNK(member.external_attr >> 16):
                raise ValueError("Unsafe archive member")
            if member.is_dir() or (path.parts and path.parts[0] == "__MACOSX"):
                continue
            if member.filename not in FILES or member.filename in payload:
                raise ValueError("Unexpected or duplicate archive member")
            payload[member.filename] = archive.read(member)
    if set(payload) != FILES:
        raise ValueError("Missing input files")
    docs = json.loads(payload["train/data/docs.json"])
    previous_docs = json.loads((root / "received/ruri_finetune_kit/data/docs.json").read_text())
    if len(docs) != 6 or len(set(docs.values())) != len(docs):
        raise ValueError("Expected six distinct cards")
    if any(previous_docs.get(key) != value for key, value in docs.items()):
        raise ValueError("Card text changed from the previous training kit")
    id_by_doc = {value: key for key, value in docs.items()}
    added = read_pairs(payload["train/pairs/structure-v1.jsonl"])
    grouped = defaultdict(list)
    for row in added:
        if row["doc"] not in id_by_doc:
            raise ValueError("Unknown candidate card")
        grouped[row["q"]].append(row)
    gold = Counter()
    for rows in grouped.values():
        if len({row["doc"] for row in rows}) != len(rows) or sum(row["label"] for row in rows) != 1:
            raise ValueError("Each new query needs distinct candidates and exactly one positive")
        gold[id_by_doc[next(row["doc"] for row in rows if row["label"])]] += 1
    supplied = json.loads(payload["train/manifest.json"])
    if (len(added), len(grouped), sum(gold.values()), dict(gold)) != (290, 63, 63, supplied["per_gold"]):
        raise ValueError("Pair counts disagree with the reviewed input")
    base_path = root / "data/conversation20/k10-real-conv20-s0.jsonl"
    base_raw = base_path.read_bytes()
    if sha(base_raw) != BASE_PAIRS_SHA256 or not base_raw.endswith(b"\n"):
        raise ValueError("Previous seed-0 dataset does not match")
    base = read_pairs(base_raw)
    if len(base) != 811 or {row["q"] for row in base} & grouped.keys():
        raise ValueError("Unexpected base size or new query overlaps")
    combined = base + added
    labels = {}
    for row in combined:
        key = (row["q"], row["doc"])
        if key in labels and labels[key] != row["label"]:
            raise ValueError("Conflicting labels")
        labels[key] = row["label"]
    # Compare inputs only: no evaluation labels are consumed or used for training.
    evaluation = [json.loads(line) for line in (root / "received/ruri_finetune_kit/data/rows.jsonl").read_text().splitlines()]
    eval_texts = {row["text"][:400] for row in evaluation}
    overlap = sorted(set(grouped) & eval_texts)
    if overlap:
        raise ValueError("New queries exactly overlap existing evaluation inputs")
    warnings = []
    if supplied["nearest_eval_cosine"]["max"] >= 0.97:
        warnings.append("Supplier's cosine max=0.9804 conflicts with its >=0.97 exclusion rule; source evaluation/embedding files were not supplied, so semantic leakage is unverified.")
    destination = root / "data/structure-v1"
    received = root / "received/structure-v1-20261103"
    combined_raw = base_raw + payload["train/pairs/structure-v1.jsonl"].rstrip(b"\n") + b"\n"
    assert read_pairs(combined_raw) == combined
    report = {
        "network": NETWORK, "archive_sha256": ARCHIVE_SHA256,
        "source_files_sha256": {name: sha(data) for name, data in payload.items()},
        "base_pairs_sha256": sha(base_raw), "combined_pairs_sha256": sha(combined_raw),
        "base_pairs": len(base), "added_pairs": len(added), "added_queries": len(grouped),
        "added_gold_counts": dict(gold), "combined_pairs": len(combined),
        "combined_positives": sum(row["label"] for row in combined),
        "existing_duplicate_pairs_preserved": len(combined) - len(labels),
        "new_query_overlap_with_base": 0, "exact_overlap_with_previous_394_inputs": len(overlap),
        "heldout_accuracy_available": False, "warnings": warnings,
        "attachment_deployment_request_executed": False,
        "recipe": {"initialization": "pinned-original-base", "seed": 0, "layers": 6,
                   "epochs": 2, "batch_size": 16, "max_length": 256, "precision": "fp32",
                   "lr": 2e-5, "weight_decay": 0.01, "steps": 138, "warmup_steps": 13},
    }
    # Refuse to overwrite any different received or generated artifact.
    writes = {received / name.removeprefix("train/"): data for name, data in payload.items()}
    writes[destination / "k10-real-conv20-structure-v1-s0.jsonl"] = combined_raw
    writes[destination / "manifest.json"] = (json.dumps(report, ensure_ascii=False, indent=2) + "\n").encode()
    for path, data in writes.items():
        if path.exists() and path.read_bytes() != data:
            raise ValueError(f"Refusing to overwrite existing artifact: {path}")
        if not path.resolve().is_relative_to(root):
            raise ValueError("Output escapes training storage")
    for path, data in writes.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
