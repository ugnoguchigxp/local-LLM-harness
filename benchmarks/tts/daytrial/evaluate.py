"""Paired Vulkan evaluation; human naturalness scores are deliberately left pending."""
from __future__ import annotations

import argparse
import json
import time
import wave
from pathlib import Path

from common import atomic_json
from corpus import PHRASES, build_corpus
from stream_demo import SpeechWorker
from teacher import screen


def evaluation_rows(kind: str) -> list[dict]:
    rows = build_corpus()
    if kind == "dev":
        return [row for row in rows if row["split"] == "train" and
                row["context_group"] == 5 and row["phrase_group"] % 5 == 1][:10]
    selected = [row for row in rows if row["split"] == "unseen_phrase" and row["context_group"] == 7]
    selected += [row for row in rows if row["split"] == "unseen_context" and
                 row["context_group"] == 6 and row["phrase_group"] % 5 == 1]
    selected += [row for row in rows if row["split"] == "unseen_context" and
                 row["context_group"] == 7 and row["phrase_group"] >= 52]
    return selected


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--steps", type=int, default=4)
    parser.add_argument("--kind", choices=["dev", "test"], default="test")
    args = parser.parse_args()
    import numpy as np
    out = args.root / "evaluation" / args.tag
    out.mkdir(parents=True, exist_ok=True)
    voices = {name: str(args.root / "references" / f"inference-{name}.wav") for name in ("female", "male")}
    worker = SpeechWorker(out / "worker.log", args.model, voices)
    report = {"model": args.model, "steps": args.steps, "kind": args.kind,
              "scorer": "same Whisper/G2P family as filtering; not an independent pronunciation or MOS evaluation",
              "human_review": "pending", "results": []}
    try:
        for row in evaluation_rows(args.kind):
            for voice in voices:
                path = out / f"{row['id']}-{voice}.wav"
                started, first, pcm = time.perf_counter(), None, bytearray()
                for chunk in worker.synthesize(row["text"], path.stem, steps=args.steps, voice=voice):
                    if first is None:
                        first = time.perf_counter() - started
                    pcm.extend(chunk)
                elapsed = time.perf_counter() - started
                if not pcm:
                    raise RuntimeError("empty evaluation audio")
                with wave.open(str(path), "wb") as handle:
                    handle.setnchannels(1)
                    handle.setsampwidth(2)
                    handle.setframerate(worker.sample_rate)
                    handle.writeframes(pcm)
                metrics = screen(path, row["reading"], PHRASES[row["phrase_group"]][1])
                if "phoneme_error_rate" not in metrics:
                    metrics["phoneme_error_rate"] = 1.0
                report["results"].append({**row, "voice": voice, "audio": str(path),
                                          "first_pcm_seconds": first, "generation_seconds": elapsed,
                                          "rtf": elapsed / metrics["seconds"], **metrics})
                per = [r["phoneme_error_rate"] for r in report["results"] if "phoneme_error_rate" in r]
                report["mean_phoneme_error_rate"] = float(np.mean(per)) if per else None
                report["screen_pass_fraction"] = sum(r["accepted"] for r in report["results"]) / len(report["results"])
                report["first_pcm_p95_seconds"] = float(np.percentile([r["first_pcm_seconds"] for r in report["results"]], 95))
                report["rtf_p95"] = float(np.percentile([r["rtf"] for r in report["results"]], 95))
                atomic_json(out / "summary.json", report)
                print(json.dumps({"tag": args.tag, "text": row["text"], "voice": voice,
                                  "PER": metrics.get("phoneme_error_rate"), "first_pcm": first}, ensure_ascii=False), flush=True)
        report["complete"] = True
        atomic_json(out / "summary.json", report)
    finally:
        worker.close()


if __name__ == "__main__":
    main()
