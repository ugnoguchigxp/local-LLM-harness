"""Re-audit a fixed clean snapshot and build a training-only supplement."""
from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path

from common import atomic_json, sha
from corpus import build_corpus, phrase_reading, training_scripts
from prepare import verify_split
from revision_corpus import HELD_OUT, PANEL
from teacher import score_reading, screen
from stream_demo import INSTRUCTIONS
from voices import ADDED, RESERVED


def records(path: Path):
    return [json.loads(line) for line in path.read_text().splitlines()]


def assert_partitions() -> None:
    scripts = training_scripts()
    groups = [
        [r["text"] for r in build_corpus()],
        [text for _, text, _ in scripts["adapt"]],
        [text for text, _ in scripts["retain"]],
        [text for _, text, _ in HELD_OUT],
        [text for _, text, _ in PANEL],
    ]
    if len(set().union(*groups)) != sum(map(len, groups)) or set(ADDED) & set(RESERVED):
        raise ValueError("overlapping speech scripts or voices")


def edge_checks(clean: Path, root: Path) -> None:
    # Inspect the longest cuts and a range of weak initial consonants, across
    # both speakers. No holdout text or reference is used for these decisions.
    checks = {}
    rows = records(clean / "train-manifest.jsonl")
    for voice in ("qwen-fictional-female", "qwen-fictional-male"):
        edited = sorted((r for r in rows if r["speaker_id"] == voice and
                         r["timing"]["head_cut_s"] > 0), key=lambda r: -r["timing"]["head_cut_s"])
        selected = {}
        for row in edited:
            selected.setdefault(row["context_group"], row)
        for row in list(selected.values()):
            rec = json.loads(Path(row["source_record"]).read_text())
            waveform = Path(row["audio"])
            result = screen(waveform, rec["reading"], phrase_reading(rec["phrase_group"]),
                            transcript_dir=root / "review" / "transcripts")
            checks[row["audio_sha256"]] = {**result, "text": row["text"], "speaker": voice,
                                           "cut_s": row["timing"]["head_cut_s"]}
            print(voice, row["text"], result["accepted"], result.get("asr_text"), flush=True)
    if len(checks) < 8:
        raise ValueError("insufficient post-trim coverage")
    atomic_json(root / "review" / "post-trim.json", checks)


def assemble(clean: Path, root: Path) -> None:
    import soundfile as sf
    import torch
    from irodori_tts.codec import DACVAECodec
    from irodori_tts.text_normalization import normalize_text
    if (root / "rf-lora").exists() or (root / "mf-train").exists():
        raise RuntimeError("dataset frozen after training starts")
    torch.set_num_threads(6)
    checks = json.loads((root / "review/post-trim.json").read_text())
    if len(checks) < 8 or sum(r["accepted"] for r in checks.values()) < .8 * len(checks):
        raise RuntimeError("recheck word boundaries before training")
    valid = records(clean / "valid-manifest.jsonl")
    train = []
    # Old replay shares all scripts with Qwen and used a male caption for
    # female references. Regenerate replay from a disjoint script instead.
    for row in records(clean / "train-manifest.jsonl") + valid:
        if not row["speaker_id"].startswith("qwen-fictional-"):
            continue
        if not checks.get(row["audio_sha256"], {"accepted": True})["accepted"]:
            continue
        source = json.loads(Path(row["source_record"]).read_text())
        if (source["context_group"] != row["context_group"] or source["split"] != "train"
                or source["text"] != row["text"] or "qwen-fictional-" + source["speaker_id"] != row["speaker_id"]
                or row["timing"]["review"]):
            raise ValueError("invalid source split")
        chosen = next(a for a in source["attempts"] if a["accepted"])
        score = score_reading(chosen["asr_text"], source["reading"], phrase_reading(source["phrase_group"]))
        if not score["accepted"] or sha(Path(chosen["audio"])) != row["source_audio_sha256"]:
            raise ValueError(f"source recheck failed: {row['text']}")
        row["caption"] = [source["voice_caption"]]
        if source["context_group"] < 5:
            train.append(row)
    initial_count = len(train)
    codec = DACVAECodec.load("/srv/ai/models/Aratako/Semantic-DACVAE-Japanese-32dim/weights.pth",
                            device="cpu", dtype=torch.float32)
    latents = root / "latents"
    latents.mkdir(exist_ok=True)
    details = []
    additions = sorted((root / "supplement").glob("*.json"))
    additions = [f for f in additions if not f.name.endswith(".attempt.json")]
    scripts = training_scripts()
    if len(additions) != 2 * (len(scripts["adapt"]) + len(scripts["retain"])):
        raise RuntimeError("supplement incomplete")
    seen = set()
    for path in additions:
        item = json.loads(path.read_text())
        key = item["speaker_id"], item["text"]
        if key in seen:
            raise ValueError("duplicate supplement record")
        seen.add(key)
        if item["source"] == "qwen":
            valid_item = ((item["kind"], item["text"], item["reading"]) in scripts["adapt"]
                          and ADDED.get(item["speaker_id"]) == item["caption"])
        else:
            valid_item = (item["source"] == "replay" and (item["text"], item["reading"]) in scripts["retain"]
                          and INSTRUCTIONS.get(item["speaker_id"]) == item["caption"])
        if not valid_item:
            raise ValueError(f"unexpected script or voice: {path}")
        if not item["accepted"]:
            continue
        score = score_reading(item["asr_text"], item["reading"], item["reading"])
        if not score["accepted"] or score["phoneme_error_rate"] != 0 or item["timing"]["review"]:
            raise ValueError(f"unapproved additional record: {path}")
        audio, rate = sf.read(item["audio"], dtype="float32")
        tensor = codec.encode_waveform(torch.from_numpy(audio).reshape(1, -1), rate)[0].cpu()
        latent_path = latents / f"{item['audio_sha256']}.pt"
        torch.save(tensor, latent_path)
        train.append(dict(text=normalize_text(item["text"]), caption=[item["caption"]],
                          speaker_id=item["source"] + "-" + item["speaker_id"], num_frames=len(tensor),
                          latent_path=str(latent_path), source_record=str(path), audio=item["audio"],
                          audio_sha256=item["audio_sha256"], timing=item["timing"], human_review="pending"))
        details.append(item)
    verify_split(train, valid)
    if any(r["context_group"] != 5 for r in valid):
        raise ValueError("invalid validation split")
    if len({r["audio_sha256"] for r in train}) != len(train):
        raise ValueError("duplicate training audio")
    latent_hashes = {}
    for row in train + valid:
        if sha(Path(row["audio"])) != row["audio_sha256"]:
            raise ValueError("waveform digest mismatch")
        latent = torch.load(row["latent_path"], weights_only=True)
        if not row["num_frames"] or latent.shape != (row["num_frames"], 32) or not torch.isfinite(latent).all():
            raise ValueError("invalid latent")
        latent_hashes[row["latent_path"]] = sha(Path(row["latent_path"]))
    atomic_json(root / "review/latent-digests.json", latent_hashes)
    for voice in ADDED | RESERVED:
        meta = json.loads((root / "references" / f"{voice}.json").read_text())
        if not meta["accepted"] or (voice in RESERVED) != meta["held_out"]:
            raise ValueError("voice separation failure")
    refs = {name: sha(root / "references" / f"inference-{name}.wav")
            for name in ("male", "female", *ADDED, *RESERVED)}
    if len(set(refs.values())) != len(refs):
        raise ValueError("duplicate voice reference")
    counts = Counter(d["speaker_id"] for d in details)
    categories = Counter(d["kind"] for d in details)
    if (min(counts[v] for v in ADDED) < 8 or min(counts[v] for v in ("female", "male")) < 4
            or any(categories[k] == 0 for k in ("long", "homograph", "conversation", "counter", "latin"))):
        raise RuntimeError(f"insufficient verified diversity: {counts} {categories}")
    for split, rows in (("train", train), ("valid", valid)):
        path = root / f"{split}-manifest.jsonl"
        new = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)
        temp = path.with_suffix(".tmp")
        temp.write_text(new)
        temp.replace(path)
    summary = dict(train_clips=len(train), valid_clips=len(valid), initial_qwen=initial_count,
                   train_minutes=sum(r["num_frames"] for r in train)/1500, extra_counts=counts,
                   unique_texts=len({r["text"] for r in train}), categories=categories,
                   voices_sha256=refs, long_texts=[r["text"] for r in details if r["kind"] == "long"],
                   training_sha256=sha(root / "train-manifest.jsonl"),
                   validation_sha256=sha(root / "valid-manifest.jsonl"), human_review="pending")
    atomic_json(root / "dataset-summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False))



if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--clean", type=Path, required=True)
    parser.add_argument("--check-edges", action="store_true")
    args = parser.parse_args()
    assert_partitions()
    if args.check_edges:
        edge_checks(args.clean, args.root)
    else:
        assemble(args.clean, args.root)
