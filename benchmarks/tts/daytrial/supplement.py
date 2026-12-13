"""Generate and validate the additional training subset before committing any weights."""
from __future__ import annotations

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from audio_quality import trim_quiet_edges
from common import atomic_json
from corpus import training_scripts
from stream_demo import INSTRUCTIONS, SpeechWorker
from teacher import configure_sampling, prepare_qwen, screen
from voices import ADDED, REFERENCE


def check(stem: Path, row: dict, mode: str, wave, rate: int):
    import soundfile as sf
    raw = stem.with_name(stem.name + "-" + mode + "-raw.wav")
    sf.write(raw, wave, rate, subtype="PCM_16")
    clean, timing = trim_quiet_edges(sf.read(raw, dtype="float32")[0], rate)
    path = stem.with_name(stem.name + "-" + mode + ".wav")
    sf.write(path, clean, rate, subtype="PCM_16")
    metrics = ({"accepted": False, "reason": "timing"} if timing["review"]
               else screen(path, row["reading"], row["reading"]))
    result = {**row, "audio": str(path), "timing": timing, "mode": mode, **metrics}
    atomic_json(stem.with_suffix(".json"), result)
    atomic_json(path.with_suffix(".attempt.json"), result)
    print(stem.name, mode, result["accepted"], result.get("asr_text", timing["review"]), flush=True)
    return result["accepted"]


def qwen(root: Path, pool):
    import torch
    adapt = training_scripts()["adapt"]
    configure_sampling(20261213)
    model = prepare_qwen(str(root / "models/qwen-base"))
    prompts = {v: model.create_voice_clone_prompt(ref_audio=str(root / "references" / f"{v}.wav"),
               ref_text=REFERENCE, x_vector_only_mode=False) for v in ADDED}
    jobs = []
    for i, (kind, text, reading) in enumerate(adapt):
        for v, caption in ADDED.items():
            stem = root / "supplement" / f"qwen-{i:02}-{v}"
            if stem.with_suffix(".json").exists() and json.loads(stem.with_suffix(".json").read_text())["accepted"]:
                continue
            row = dict(speaker_id=v, caption=caption, text=text, reading=reading, kind=kind, source="qwen")
            jobs.append((stem, row))
    for mode in ("original", "kana"):
        results = []
        for index, (stem, row) in enumerate(jobs):
            tor_seed = 347000 + int(stem.name.split("-")[1]) * 2 + list(ADDED).index(row["speaker_id"])
            torch.manual_seed(tor_seed)
            spoken = row["text"] if mode == "original" else row["reading"]
            waves, sr = model.generate_voice_clone(text=spoken, language="Japanese", max_new_tokens=540,
                         voice_clone_prompt=prompts[row["speaker_id"]], do_sample=False)
            results.append(pool.submit(check, stem, {**row, "seed": tor_seed}, mode, waves[0], sr))
            if index >= 3:
                results[index - 3].result()
        jobs = [job for job, future in zip(jobs, results) if not future.result()]


def replay(root: Path, pool):
    import numpy as np
    retain = training_scripts()["retain"]
    voices = {v: str(root / "references" / f"inference-{v}.wav") for v in INSTRUCTIONS}
    worker = SpeechWorker(root / "logs" / "replay-worker.log", voices=voices)
    futures = []
    try:
        for i, (text, reading) in enumerate(retain):
            for v in voices:
                stem = root / "supplement" / f"replay-{i:02}-{v}"
                if stem.with_suffix(".json").exists():
                    continue
                pcm = b"".join(worker.synthesize(text, stem.name, voice=v))
                wave = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768
                row = dict(speaker_id=v, caption=INSTRUCTIONS[v], text=text, reading=reading,
                           kind="retention", source="replay", seed=42)
                futures.append(pool.submit(check, stem, row, "original", wave, worker.sample_rate))
    finally:
        worker.close()
    for future in futures:
        future.result()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--kind", choices=("qwen", "replay"), required=True)
    args = parser.parse_args()
    (args.root / "supplement").mkdir(exist_ok=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        (qwen if args.kind == "qwen" else replay)(args.root, pool)
