"""Convert provisionally screened audio to Irodori v4 codec latents."""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

from common import atomic_json, edit_distance
from corpus import PHRASES
from teacher import phonemes, screen


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--pilot", action="store_true")
    args = parser.parse_args()
    import soundfile as sf
    import torch
    from irodori_tts.codec import DACVAECodec
    from irodori_tts.text_normalization import normalize_text
    torch.set_num_threads(8)
    root = args.root
    latent_dir = root / "latents"
    latent_dir.mkdir(exist_ok=True)
    codec = DACVAECodec.load(
        "/srv/ai/models/Aratako/Semantic-DACVAE-Japanese-32dim/weights.pth",
        device="cpu", dtype=torch.float32)
    train, valid, qwen_train = [], [], []
    for path in sorted((root / "teacher").glob("*.json")):
        record = json.loads(path.read_text())
        if not record["accepted"]:
            continue
        chosen = next(x for x in record["attempts"] if x["accepted"])
        # A full-utterance PER threshold can hide a one-phoneme error in the
        # target phrase. Require the target phrase itself to match exactly.
        target_reading = PHRASES[record["phrase_group"]][1]
        if chosen.get("screening") == "kana-whisper" and chosen.get("asr_text"):
            # The immutable clip already has an unprompted kana transcript.
            # Re-score that transcript instead of running the same ASR twice.
            actual, expected = phonemes(chosen["asr_text"]), phonemes(record["reading"])
            target = phonemes(target_reading)
            exact = any(actual[i:i + len(target)] == target
                        for i in range(len(actual) - len(target) + 1))
            per = edit_distance(actual, expected) / max(1, len(expected))
            recheck = {**chosen, "phoneme_error_rate": per, "target_phonemes_exact": exact,
                       "accepted": per <= 0.03 and exact, "reused_kana_transcript": True}
        else:
            recheck = screen(Path(chosen["audio"]), record["reading"], target_reading)
        atomic_json(root / "curation-recheck" / path.name, recheck)
        if not recheck["accepted"]:
            continue
        latent_path = latent_dir / f"{path.stem}.pt"
        if not latent_path.exists():
            audio, sr = sf.read(chosen["audio"], dtype="float32")
            latent = codec.encode_waveform(torch.from_numpy(audio).reshape(1, -1), sr)[0].cpu()
            if latent.ndim != 2 or latent.shape[1] != 32 or not torch.isfinite(latent).all():
                raise RuntimeError(f"invalid latent: {path}")
            temporary = latent_path.with_suffix(".pt.tmp")
            torch.save(latent, temporary)
            temporary.replace(latent_path)
        else:
            latent = torch.load(latent_path, weights_only=True)
        item = {"text": normalize_text(record["text"]), "latent_path": str(latent_path),
                "num_frames": len(latent), "speaker_id": record.get("source_kind", "qwen-fictional") + "-" + record["speaker_id"],
                "caption": [record["voice_caption"] + record["style_caption"]],
                "source_record": str(path), "human_review": "pending"}
        with Path(chosen["audio"]).open("rb") as audio_file:
            item["audio_sha256"] = hashlib.file_digest(audio_file, "sha256").hexdigest()
        (valid if record["context_group"] == 5 and not args.pilot else train).append(item)
        if record.get("source_kind", "qwen-fictional") == "qwen-fictional" and record["context_group"] < 5:
            qwen_train.append(record)
        print("ENCODED", path.stem, len(latent), flush=True)
    for name, rows in (("train", train), ("valid", valid)):
        (root / f"{name}-manifest.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows))
    atomic_json(root / "dataset-summary.json", {
        "pilot": args.pilot,
        "train_clips": len(train), "valid_clips": len(valid),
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


if __name__ == "__main__":
    main()
