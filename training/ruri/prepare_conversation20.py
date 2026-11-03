"""Double distinct conversation queries using only the kit's existing train pairs."""

import hashlib
import json
import os
from pathlib import Path
import random
from collections import defaultdict


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def main():
    root = Path(os.environ["RURI_TRAIN_ROOT"])
    received = root / "received/ruri_finetune_kit"
    manifest = json.loads((received / "pairs/manifest.json").read_text())
    rows = [json.loads(line) for line in (received / "data/rows.jsonl").read_text().splitlines()]
    pool, sources, originals, conversations = {}, defaultdict(list), {}, {}
    positives = set()
    for seed in range(3):
        name = f"k10-real-s{seed}"
        path = received / "pairs" / f"{name}.jsonl"
        pairs = [json.loads(line) for line in path.read_text().splitlines()]
        grouped = defaultdict(list)
        for pair in pairs:
            grouped[pair["q"]].append(pair)
            if pair["label"] == 1:
                positives.add(pair["q"])
        negative_only = {q: group for q, group in grouped.items() if all(p["label"] == 0 for p in group)}
        assert len(negative_only) == manifest[name]["per_tool"]["conversation.respond"] == 10
        originals[seed], conversations[seed] = pairs, negative_only
        allowed_ids = set(manifest[name]["train_ids"])
        for query, group in negative_only.items():
            matching_ids = [row["id"] for row in rows if row["id"] in allowed_ids and row["text"][:400] == query]
            if not matching_ids:
                raise ValueError("Conversation query has no provenance in this seed's train IDs")
            if query in pool:
                assert {(p["doc"], p["label"]) for p in pool[query]} == {(p["doc"], p["label"]) for p in group}
            else:
                pool[query] = group
            sources[query].append({"seed": seed, "train_ids": matching_ids, "pairs_sha256": digest(path)})
    assert not set(pool) & positives
    assert len(pool) == 22
    destination = root / "data/conversation20"
    destination.mkdir(parents=True, exist_ok=True)
    records = {}
    for seed in range(3):
        own = conversations[seed]
        selected = random.Random(seed).sample(sorted(set(pool) - set(own)), 10)
        added_pairs = [pair for query in selected for pair in pool[query]]
        pairs = originals[seed] + added_pairs
        name = f"k10-real-conv20-s{seed}"
        path = destination / f"{name}.jsonl"
        path.write_text("".join(json.dumps(pair, ensure_ascii=False) + "\n" for pair in pairs))
        assert len(set(own) | set(selected)) == 20
        assert pairs[:len(originals[seed])] == originals[seed]
        assert all(p["label"] == 0 and p["q"] not in positives for p in added_pairs)
        records[name] = {
            "seed": seed, "pairs": len(pairs), "original_pairs": len(originals[seed]),
            "conversation_queries_before": 10, "conversation_queries_after": 20,
            "conversation_pairs_before": sum(len(p) for p in own.values()),
            "conversation_pairs_after": sum(len(p) for p in own.values()) + len(added_pairs),
            "positive_pairs": sum(p["label"] == 1 for p in pairs),
            "original_nonconversation_pairs_unchanged": True,
            "added_queries": [{"query_sha256": hashlib.sha256(q.encode()).hexdigest(), "sources": sources[q]} for q in selected],
            "pairs_sha256": digest(path),
        }
        print(name, json.dumps({k: v for k, v in records[name].items() if k != "added_queries"}), flush=True)
    report = {"condition": "Existing conversation queries expanded from 10 to 20 distinct queries per seed",
              "pool_distinct_queries": len(pool), "test_rows_used_for_training": False,
              "selection": "Preserve each seed's 10 queries; sample 10 others from known train pairs with random.Random(seed)",
              "runs": records}
    (destination / "manifest.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
