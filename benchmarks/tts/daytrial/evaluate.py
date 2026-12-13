"""Paired Vulkan evaluation; human naturalness scores are deliberately left pending."""
from __future__ import annotations

import argparse
import hashlib
import json
import time
import wave
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from audio_quality import activity, playout
from common import PROTOCOL, atomic_json
from corpus import build_corpus, phrase_reading
from revision_corpus import HELD_OUT, PANEL
from stream_demo import INSTRUCTIONS, SpeechWorker
from teacher import screen


def evaluation_rows(kind: str) -> list[dict]:
    if kind == "dev":
        return [{**row, "split": "dev"} for row in build_corpus()
                if row["split"] == "train" and row["context_group"] == 5]
    if kind == "rf-dev":
        return [row for row in evaluation_rows("dev") if row["phrase_group"] in
                (1, 11, 17, 22, 26, 31, 44, 53)]
    if kind == "conversation-dev":
        return [dict(id=f"conversation-{category}", text=text, reading=reading, category=category,
                     split="conversation_dev") for category, text, reading in PANEL]
    if kind == "held-out":
        return [dict(id=f"held-{i:02}", text=text, reading=reading, category=category,
                     split="unseen_text_and_reference") for i, (category, text, reading) in enumerate(HELD_OUT)]
    if kind != "test":
        raise ValueError(kind)
    rows = build_corpus()
    selected = [row for row in rows if row["split"] == "unseen_phrase" and row["context_group"] == 7]
    selected += [row for row in rows if row["split"] == "unseen_context" and
                 row["context_group"] == 6 and row["phrase_group"] % 5 == 1]
    selected += [row for row in rows if row["split"] == "unseen_context" and
                 row["context_group"] == 7 and row["phrase_group"] >= 52]
    return selected


def render(worker: SpeechWorker, text: str, path: Path, voice: str, steps: int, seed: int = 42) -> dict:
    import numpy as np
    events, pcm = [], bytearray()
    started = time.perf_counter()
    for chunk in worker.synthesize(text, path.stem, steps=steps, voice=voice, seed=seed):
        events.append({"arrival": time.perf_counter() - started, "samples": len(chunk) // 2})
        pcm.extend(chunk)
    elapsed = time.perf_counter() - started
    if not pcm:
        raise RuntimeError("empty evaluation audio")
    sr = worker.sample_rate
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(sr)
        handle.writeframes(pcm)
    signal = activity(np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768, sr)
    seconds = len(pcm) / (2 * sr)
    return {"voice": voice, "audio": str(path), "seed": seed, "steps": steps, "seconds": seconds,
            "instructions": INSTRUCTIONS[voice], "first_pcm_seconds": events[0]["arrival"],
            "generation_seconds": elapsed, "rtf": elapsed / seconds, **signal,
            **playout(events, sr, signal["onset_s"])}


def summary(rows: list[dict]) -> dict:
    import numpy as np
    starts = [r["signal_start_s"] for r in rows if r["signal_start_s"] is not None]
    # These timing flags surface possible discontinuities for listening. They
    # cannot establish that a given pause, accent or voice sounds natural.
    flags = [r for r in rows if r["onset_s"] is None or r["tail_s"] > .8 or
             r["onset_s"] > .5 or r["pause_s"] > 1.1 or r["buffer_deficit_s"] > .02]
    return {"n": len(rows), "missing_signal": len(rows) - len(starts),
            "timing_flags": len(flags),
            "exact_readings": sum(r["phoneme_error_rate"] == 0 for r in rows),
            "signal_start_median_s": float(np.median(starts)) if starts else None,
            "mean_phoneme_error_rate": float(np.mean([r["phoneme_error_rate"] for r in rows])),
            "screen_pass_fraction": sum(r["accepted"] for r in rows) / len(rows),
            "first_pcm_p95_seconds": float(np.percentile([r["first_pcm_seconds"] for r in rows], 95)),
            "signal_start_p95_s": float(np.percentile(starts, 95)) if len(starts) == len(rows) else None,
            "rtf_p95": float(np.percentile([r["rtf"] for r in rows], 95))}


def duration_check(rows: list[dict], manifest: Path) -> dict:
    """Use held-out clips for diagnostics only, without replaying them as voice prompts."""
    import statistics
    refs = {}
    for line in manifest.read_text().splitlines():
        ref = json.loads(line)
        if ref["context_group"] != 5:
            raise ValueError("expected a held-out context")
        key = (ref["phrase_group"], ref["speaker_id"].split("-")[-1])
        if key in refs:
            raise ValueError("ambiguous validation reference")
        refs[key] = ref["num_frames"] / 25
    differences = [r["seconds"] - refs[(r["phrase_group"], r["voice"])] for r in rows
                   if (r["phrase_group"], r["voice"]) in refs]
    if len(differences) != len(refs) or not differences:
        raise ValueError("development evaluation did not cover the validation manifest")
    return {"matched": len(differences), "median_bias_s": statistics.median(differences),
            "median_absolute_difference_s": statistics.median(map(abs, differences))}


def score_recording(row: dict) -> dict:
    target = phrase_reading(row["phrase_group"]) if "phrase_group" in row else row["reading"]
    metrics = screen(Path(row["audio"]), row["reading"], target)
    metrics.setdefault("phoneme_error_rate", 1.)
    return {**row, **metrics}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--steps", type=int, default=4)
    parser.add_argument("--kind", choices=["dev", "test", "rf-dev", "conversation-dev", "held-out"], default="test")
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--asr-jobs", type=int, default=1, choices=range(1, 5))
    args = parser.parse_args()
    out = args.root / "evaluation" / args.tag
    out.mkdir(parents=True, exist_ok=True)
    prefix = "held-" if args.kind == "held-out" else ""
    voices = {name: str(args.root / "references" / f"inference-{prefix}{name}.wav") for name in INSTRUCTIONS}
    with Path(args.model).open("rb") as handle:
        digest = hashlib.file_digest(handle, "sha256").hexdigest()
    worker = SpeechWorker(out / "worker.log", args.model, voices)
    report = {"model": args.model, "sha256": digest, "steps": args.steps, "kind": args.kind,
              "protocol": PROTOCOL, "seed": args.seed,
              "reference_sha256": {k: hashlib.sha256(Path(v).read_bytes()).hexdigest() for k, v in voices.items()},
              "scorer": "same Whisper/G2P family as filtering; not an independent pronunciation or MOS evaluation",
              "human_review": "pending", "results": []}
    def record(scored):
        report["results"].append(scored)
        atomic_json(out / "summary.json", report)
        print(json.dumps({"tag": args.tag, "text": scored["text"], "voice": scored["voice"],
                          "PER": scored["phoneme_error_rate"], "first_pcm": scored["first_pcm_seconds"]},
                         ensure_ascii=False), flush=True)

    rendered = []
    try:
        for voice in voices:
            for _ in worker.synthesize("こんにちは。", f"warm-{voice}", voice=voice, steps=args.steps):
                pass
        for row in evaluation_rows(args.kind):
            for voice in voices:
                path = out / f"{row['id']}-{voice}.wav"
                timing = render(worker, row["text"], path, voice, args.steps, args.seed)
                if args.asr_jobs == 1:
                    record(score_recording({**row, **timing}))
                else:
                    rendered.append({**row, **timing})
    finally:
        worker.close()
    # Never run background recognition while measuring synthesis latency.
    if rendered:
        report["asr_jobs_after_render"] = args.asr_jobs
        with ProcessPoolExecutor(max_workers=args.asr_jobs) as pool:
            for scored in pool.map(score_recording, rendered):
                record(scored)
    report.update(summary(report["results"]))
    report["by_split"] = {split: summary([r for r in report["results"] if r["split"] == split])
                          for split in sorted({r["split"] for r in report["results"]})}
    if args.kind == "dev":
        report["duration_vs_held_out_teacher"] = duration_check(report["results"], args.root / "valid-manifest.jsonl")
    report["complete"] = True
    atomic_json(out / "summary.json", report)


if __name__ == "__main__":
    main()
