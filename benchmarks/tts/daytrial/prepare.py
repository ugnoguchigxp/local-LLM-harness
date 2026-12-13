"""Convert provisionally screened audio to Miyabi training latents with the v4 codec."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from audio_quality import trim_quiet_edges
from common import atomic_json
from corpus import build_corpus, phrase_reading
from teacher import score_reading, screen


def verify_split(train: list[dict], valid: list[dict]) -> None:
    for field in ("text", "audio_sha256", "latent_path"):
        if {x[field] for x in train} & {x[field] for x in valid}:
            raise ValueError(f"training and validation share {field}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, help="separate preparation from an existing trial")
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    import soundfile as sf
    import torch
    from irodori_tts.codec import DACVAECodec
    from irodori_tts.text_normalization import normalize_text
    torch.set_num_threads(8)
    root = (args.output_dir or args.root).resolve()
    if (root / "mf-train").exists() or (root / "rf-lora").exists():
        raise RuntimeError("use a fresh output directory for an existing trial")
    approved = {row["id"]: row for row in build_corpus() if row["split"] == "train"}
    latent_dir = root / "latents"
    latent_dir.mkdir(parents=True, exist_ok=True)
    (root / "clean-audio").mkdir(exist_ok=True)
    codec = DACVAECodec.load(
        "/srv/ai/models/Aratako/Semantic-DACVAE-Japanese-32dim/weights.pth",
        device="cpu", dtype=torch.float32)
    train, valid, qwen_train, checks = [], [], [], []
    for path in sorted((args.root.resolve() / "teacher").glob("*.json")):
        record = json.loads(path.read_text())
        expected_row = approved.get(record["id"])
        if not expected_row or any(record.get(k) != v for k, v in expected_row.items()):
            raise ValueError(f"unrecognized or held-out teacher record: {path}")
        if not record["accepted"]:
            continue
        chosen = next(x for x in record["attempts"] if x["accepted"])
        # A full-utterance PER threshold can hide a one-phoneme error in the
        # target phrase. Require the target phrase itself to match exactly.
        target_reading = phrase_reading(record["phrase_group"])
        if chosen.get("screening") == "kana-whisper" and chosen.get("asr_text"):
            # The immutable clip already has an unprompted kana transcript.
            # Re-score that transcript instead of running the same ASR twice.
            recheck = {**chosen, **score_reading(chosen["asr_text"], record["reading"], target_reading),
                       "reused_kana_transcript": True}
        else:
            recheck = screen(Path(chosen["audio"]), record["reading"], target_reading,
                             transcript_dir=root / "rescored")
        atomic_json(root / "curation-recheck" / path.name, recheck)
        if not recheck["accepted"]:
            continue
        source = Path(chosen["audio"])
        audio, sr = sf.read(source, dtype="float32")
        audio, check = trim_quiet_edges(audio, sr)
        checks.append({"record": path.name, **check})
        if check["review"]:
            continue
        with source.open("rb") as handle:
            raw_sha = hashlib.file_digest(handle, "sha256").hexdigest()
        if chosen.get("audio_sha256", raw_sha) != raw_sha:
            raise ValueError(f"teacher audio changed after screening: {source}")
        waveform = source
        if check["head_cut_s"] or check["tail_cut_s"]:
            waveform = root / "clean-audio" / f"{path.stem}.wav"
            sf.write(waveform, audio, sr, subtype="PCM_16")
        with waveform.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        # A previous untrimmed latent must never mask an edit to the waveform.
        latent_path = latent_dir / f"{path.stem}-{digest}.pt"
        if latent_path.exists():
            latent = torch.load(latent_path, weights_only=True)
        else:
            latent = codec.encode_waveform(torch.from_numpy(audio).reshape(1, -1), sr)[0].cpu()
        if latent.ndim != 2 or not len(latent) or latent.shape[1] != 32 or not torch.isfinite(latent).all():
            raise RuntimeError(f"invalid latent: {path}")
        if not latent_path.exists():
            temporary = latent_path.with_suffix(".pt.tmp")
            torch.save(latent, temporary)
            temporary.replace(latent_path)
        item = {"text": normalize_text(record["text"]), "latent_path": str(latent_path),
                "num_frames": len(latent), "speaker_id": record.get("source_kind", "qwen-fictional") + "-" + record["speaker_id"],
                "caption": [record["voice_caption"] + record["style_caption"]],
                "source_record": str(path), "human_review": "pending"}
        item.update(audio=str(waveform), audio_sha256=digest, source_audio_sha256=raw_sha,
                    phrase_group=record["phrase_group"], context_group=record["context_group"],
                    timing=check, transcript_scope="original waveform before edge trim")
        (valid if record["context_group"] == 5 and not args.pilot else train).append(item)
        if record.get("source_kind", "qwen-fictional") == "qwen-fictional" and record["context_group"] < 5:
            qwen_train.append(record)
        print("ENCODED", path.stem, len(latent), flush=True)
    verify_split(train, valid)
    atomic_json(root / "timing-checks.json", checks)
    atomic_json(root / "dataset-summary.json", {
        "pilot": args.pilot,
        "train_clips": len(train), "valid_clips": len(valid),
        "unique_training_texts": len({row["text"] for row in train}),
        "timing_quarantined": sum(bool(row["review"]) for row in checks),
        "trimmed_train_clips": sum(row["audio_sha256"] != row["source_audio_sha256"] for row in train),
        "train_edge_seconds_removed": sum(row["timing"]["head_cut_s"] + row["timing"]["tail_cut_s"] for row in train),
        "train_audio_hours": sum(row["num_frames"] for row in train) / 25 / 3600,
        "qwen_train_clips": len(qwen_train),
        "qwen_phrase_groups": len({row["phrase_group"] for row in qwen_train}),
        "split": "context-group-5-withheld-before-training; external evaluation also holds out entire phrases",
        "screening_limitations": "Whisper/G2P can normalize wrong readings; pitch accent and naturalness require listening",
    })
    if (len(train) < 2 if args.pilot else
            len(train) < 32 or len(valid) < 4 or len(qwen_train) < 64 or
            len({row["phrase_group"] for row in qwen_train}) < 12):
        raise RuntimeError("too few screened clips for a meaningful training/validation split")
    for name, rows in (("train", train), ("valid", valid)):
        manifest = root / f"{name}-manifest.jsonl"
        temp = manifest.with_suffix(".tmp")
        temp.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
        temp.replace(manifest)


if __name__ == "__main__":
    main()
