"""Out-of-loop comparison. Keep early stopping and final holdout scores separate."""
from __future__ import annotations

import argparse
import json
import os
import random
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from common import atomic_json, sha
from corpus import build_corpus
from evaluate import render, summary
from revision_corpus import PANEL
from run import ORIGINAL_GGUF
from stream_demo import INSTRUCTIONS, SpeechWorker
from teacher import screen

# A diagnostic intervention on a known dev failure. Never count these as new texts.
CONTROL = [
    ("raw", "準備ができたので、漸進的に改善します。", "ジュンビガデキタノデ、ゼンシンテキニカイゼンシマス。"),
    ("kana", "準備ができたので、ぜんしんてきに改善します。", "ジュンビガデキタノデ、ゼンシンテキニカイゼンシマス。"),
]


def score(row: dict) -> dict:
    result = screen(Path(row["audio"]), row["reading"])
    result.setdefault("phoneme_error_rate", 1.)
    return {**row, **result}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if set(t for _, t, _ in PANEL) & {r["text"] for r in build_corpus()}:
        raise RuntimeError("panel overlaps the original script")
    out = args.out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    kana = args.root / "models/kana-whisper-ggml/ggml-model.bin"
    os.environ["TTS_KANA_MODEL"] = str(kana)
    voices = {v: str(args.root / "references" / f"inference-{v}.wav") for v in INSTRUCTIONS}
    models = {"original": Path(ORIGINAL_GGUF), "candidate": args.model}
    conditions = {"models": {name: sha(f) for name, f in models.items()},
                  "references": {v: sha(Path(f)) for v, f in voices.items()},
                  "instructions": INSTRUCTIONS, "script_sha256": sha(Path(__file__)),
                  "scorer": sha(kana), "seed": 42, "steps": [4, 2, 1]}
    lock = out / "conditions.json"
    if lock.exists() and json.loads(lock.read_text()) != conditions:
        raise RuntimeError("conditions changed, choose a new output directory")
    atomic_json(lock, conditions)
    jobs = [(kind, key, text, reading, voice, steps)
            for kind, script, counts in (("panel", PANEL, (4, 2, 1)), ("control", CONTROL, (4,)))
            for key, text, reading in script for voice in voices for steps in counts]
    random.Random(20261213).shuffle(jobs)
    collected = []
    for name, model in models.items():
        worker = SpeechWorker(out / f"{name}.log", str(model), voices)
        try:
            for voice in voices:
                for _ in worker.synthesize("こんにちは。", f"warm-{voice}", voice=voice):
                    pass
            for kind, key, text, reading, voice, steps in jobs:
                ident = f"{name}-{key}-{voice}-{steps}"
                path = out / f"{ident}.wav"
                record = path.with_suffix(".json")
                if record.exists() and path.exists():
                    row = json.loads(record.read_text())
                    if sha(path) != row["audio_sha256"]:
                        raise RuntimeError(f"audio changed: {path}")
                else:
                    timing = render(worker, text, path, voice, steps)
                    row = dict(model=name, kind=kind, key=key, text=text, reading=reading,
                               audio_sha256=sha(path), **timing)
                    atomic_json(record, row)
                collected.append(row)
        finally:
            worker.close()
    print(f"Rendered {len(collected)} recordings", flush=True)
    unscored = [r for r in collected if "phoneme_error_rate" not in r]
    with ProcessPoolExecutor(max_workers=3) as pool:
        for row in pool.map(score, unscored):
            atomic_json(Path(row["audio"]).with_suffix(".json"), row)
            print(row["model"], row["key"], row["voice"], row["steps"], row["phoneme_error_rate"], flush=True)
    rows = [json.loads(Path(r["audio"]).with_suffix(".json").read_text()) for r in collected]
    result = {f"{name}-{steps}": summary([r for r in rows if r["kind"] == "panel"
              and r["model"] == name and r["steps"] == steps]) for name in models for steps in conditions["steps"]}
    atomic_json(out / "summary.json", {"conditions": conditions, "summary": result, "results": rows,
                "human_review": "pending", "complete": True})
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
