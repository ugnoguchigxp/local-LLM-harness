"""Small replay set from the original MF, conditioned on the same fictional voices."""
from __future__ import annotations

import argparse
import wave
from pathlib import Path

from common import atomic_json
from corpus import build_corpus
from stream_demo import SpeechWorker
from teacher import screen


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args()
    root = args.root
    voices = {name: str(root / "references" / f"inference-{name}.wav") for name in ("female", "male")}
    worker = SpeechWorker(root / "preservation-worker.log", voices=voices)
    try:
        rows = [row for row in build_corpus() if row["split"] == "train" and
                row["context_group"] < 5 and row["phrase_group"] >= 40][::2]
        for row in rows:
            for voice in voices:
                stem = root / "teacher" / f"preserve-{row['id']}-{voice}"
                if stem.with_suffix(".json").exists():
                    continue
                pcm = b"".join(worker.synthesize(row["text"], stem.name, voice=voice))
                path = stem.with_suffix(".wav")
                with wave.open(str(path), "wb") as handle:
                    handle.setnchannels(1)
                    handle.setsampwidth(2)
                    handle.setframerate(worker.sample_rate)
                    handle.writeframes(pcm)
                metrics = screen(path, row["reading"])
                atomic_json(stem.with_suffix(".json"), {
                    **row, "source_kind": "irodori-replay", "speaker_id": voice,
                    "voice_caption": "自然な日本語の" + ("女性" if voice == "female" else "男性") + "の声。",
                    "style_caption": "落ち着いた自然な会話。", "accepted": metrics["accepted"],
                    "attempts": [{"audio": str(path), "mode": "original-mf", **metrics}],
                })
                print("REPLAY", stem.name, metrics["accepted"], flush=True)
    finally:
        worker.close()


if __name__ == "__main__":
    main()
