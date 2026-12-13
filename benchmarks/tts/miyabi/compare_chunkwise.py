"""Controlled Vulkan/worker comparisons for the local chunkwise MeanFlow experiment.

Use the pinned trial's stream_demo.py pointed at the experimental speech.cpp binary.
Recognition runs separately so it cannot affect synthesis timings.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import time
import wave
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np
from audio_quality import activity, playout
from common import atomic_json, sha
from stream_demo import INSTRUCTIONS, SpeechWorker
from teacher import screen
from voices import RESERVED

# model, weight type, MeanFlow evaluations, optimized graph, audio block, initial window
VARIANTS = {
    "selected": ("selected", "f16", 4, 0, 0, 12),
    "latest": ("parent", "f16", 4, 0, 0, 12),
    "graph": ("parent", "f16", 4, 1, 0, 12),
    "q8": ("parent", "q8_0", 4, 1, 0, 8),
    "two": ("parent", "f16", 2, 1, 0, 8),
    "masked": ("parent", "f16", 2, 1, 48, 8),
    "joint": ("joint", "f16", 2, 1, 48, 8),
    "joint64": ("joint", "f16", 2, 1, 64, 8),
    "small": ("joint-small", "f16", 2, 1, 64, 8),
    "full": ("full", "f16", 2, 1, 0, 8),
    "joint-full": ("joint", "f16", 2, 1, 0, 8),
    "full-q8": ("full", "q8_0", 2, 1, 0, 8),
    "joint-q8": ("joint", "q8_0", 2, 1, 48, 8),
}
CASES = [
    ("polite", "お待たせしました。", "オマタセシマシタ。"),
    ("question", "今、少しだけ話せますか？", "イマ、スコシダケハナセマスカ？"),
    ("counter", "切手を一枚、封筒を三枚ください。", "キッテヲイチマイ、フウトウヲサンマイクダサイ。"),
    ("date", "来月の八日は、午前九時に集合です。", "ライゲツノヨウカワ、ゴゼンクジニシュウゴウデス。"),
    (
        "park",
        "雨がやんだら、橋を渡って公園に行こう。",
        "アメガヤンダラ、ハシヲワタッテコウエンニイコウ。",
    ),
    (
        "evening",
        "今日は少し冷えますね。温かいお茶でも飲みながら、ゆっくり始めましょう。",
        "キョウワスコシヒエマスネ。アタタカイオチャデモノミナガラ、ユックリハジメマショウ。",
    ),
]
UNSEEN = [
    ("book", "図書館で借りた本を返してきます。", "トショカンデカリタホンヲカエシテキマス。"),
    ("milk", "牛乳を二本買ってきてくれる？", "ギュウニュウヲニホンカッテキテクレル？"),
    ("lunch", "お昼の休憩は、十二時半からです。", "オヒルノキュウケイワ、ジュウニジハンカラデス。"),
    (
        "station",
        "駅に着いたら、改札を出て、右に曲がってください。",
        "エキニツイタラ、カイサツヲデテ、ミギニマガッテクダサイ。",
    ),
]


def run_variant(args, label, cases, seed):
    directory = args.out / label
    directory.mkdir()
    model, precision, steps, fast, block, first = VARIANTS[label]
    weights = (
        args.root / "checkpoints/candidates/step-0500/candidate-F16.gguf"
        if model == "selected"
        else args.root / model / "gguf" / (precision + ".gguf")
    )
    os.environ.update(
        IRODORI_MF_FUSE=str(fast),
        IRODORI_MF_BLOCK=str(block),
        IRODORI_MF_FIRST=str(first),
        IRODORI_MF_DEBUG_MASK="0",
    )
    prompts = RESERVED if args.unseen else INSTRUCTIONS
    refs = {v: str(args.source / "references" / f"inference-{v}.wav") for v in prompts}
    expected = json.loads((args.source / "dataset-summary.json").read_text())["voices_sha256"]
    if any(sha(Path(p)) != expected[v] for v, p in refs.items()):
        raise ValueError("Voice file changed")
    worker = SpeechWorker(directory / "worker.log", str(weights), refs)
    rows = []
    try:
        if worker.sample_rate != 48000:
            raise ValueError("Unexpected PCM rate")
        if not Path(worker.process.args[0]).samefile(args.root / "build/speech"):
            raise ValueError("Use trial stream_demo.py configured with the experimental binary")
        for voice in refs:
            # Warm voice and instructions, do not reuse text features for other requests.
            options = {"voice": voice, "steps": steps, "instructions": prompts[voice], "seed": seed}
            list(worker.synthesize("こんにちは。", "warm", **options))
            for rep in range(args.repeats):
                for key, text, reading in cases if rep % 2 == 0 else reversed(cases):
                    tag = f"{voice}-{key}"
                    start = time.perf_counter()
                    events = []
                    pcm = []
                    for buf in worker.synthesize(text, tag, **options):
                        events.append({"arrival": time.perf_counter() - start, "samples": len(buf) // 2})
                        pcm.append(buf)
                    elapsed = time.perf_counter() - start
                    raw = b"".join(pcm)
                    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768
                    act = activity(samples, worker.sample_rate)
                    timing = playout(events, worker.sample_rate, act["onset_s"])
                    path = directory / (tag + ".wav")
                    if rep == 0:
                        with wave.open(str(path), "wb") as out:
                            out.setparams((1, 2, 48000, 0, "NONE", "not compressed"))
                            out.writeframes(raw)
                    else:
                        with wave.open(str(path)) as prev:
                            if prev.readframes(prev.getnframes()) != raw:
                                raise ValueError(f"Nonrepeatable PCM: {path}")
                    rows.append(
                        dict(
                            key=key,
                            text=text,
                            reading=reading,
                            voice=voice,
                            seed=seed,
                            rep=rep,
                            wav=path.name,
                            seconds=len(samples) / 48000,
                            first=events[0]["arrival"],
                            rtf=elapsed * 48000 / len(samples),
                            elapsed=elapsed,
                            times=events,
                            **timing,
                            **act,
                        )
                    )
        atomic_json(
            directory / "results.json",
            {
                "variant": VARIANTS[label],
                "rows": rows,
                "prompts": prompts,
                "weights": sha(weights),
                "binary": sha(Path(worker.process.args[0])),
                "voices": {k: sha(Path(v)) for k, v in refs.items()},
            },
        )
    finally:
        worker.close()
    print(
        label,
        "ms",
        round(1000 * statistics.median(r["first"] for r in rows), 2),
        "RTF",
        round(statistics.median(r["rtf"] for r in rows), 4),
        flush=True,
    )


def job(item):
    path, reading = item
    return screen(path, reading)


def score(args):
    work, results = {}, {}
    for label in args.variants:
        directory = args.out / label
        data = json.loads((directory / "results.json").read_text())
        rows = [r for r in data["rows"] if r["rep"] == 0]
        for row in rows:
            path = directory / row["wav"]
            ident = (sha(path), row["reading"])
            work.setdefault(ident, (path, row["reading"]))
            row["hash"] = ident[0]
        results[label] = rows
    cache = {}
    for ident, (path, _) in work.items():
        record = path.with_suffix(".asr.json")
        if record.is_file():
            prior = json.loads(record.read_text())
            if prior["key"] == list(ident):
                cache[ident] = prior["score"]
    needed = [k for k in work if k not in cache]
    print("ASR", len(needed), flush=True)
    with ProcessPoolExecutor(max_workers=args.jobs) as pool:
        for i, (ident, val) in enumerate(
            zip(needed, pool.map(job, [work[k] for k in needed]), strict=True)
        ):
            cache[ident] = val
            atomic_json(work[ident][0].with_suffix(".asr.json"), {"key": ident, "score": val})
            if i % 10 == 0:
                print(i + 1, len(needed), flush=True)
    for label, rows in results.items():
        for r in rows:
            r["score"] = cache[r["hash"], r["reading"]]
        errors = [r["score"].get("phoneme_error_rate", 1) for r in rows]
        print(label, "exact", errors.count(0), "/", len(errors), "PER", round(statistics.mean(errors), 5))
        atomic_json(args.out / label / "scored.json", rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["synthesize", "score"])
    parser.add_argument("--root", required=True, type=Path)
    parser.add_argument("--source", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--variants", nargs="+", choices=VARIANTS, required=True)
    parser.add_argument("--jobs", type=int, default=4)
    parser.add_argument("--repeats", type=int, default=1)
    parser.add_argument("--unseen", action="store_true")
    args = parser.parse_args()
    args.out.mkdir(exist_ok=True, parents=True)
    if args.action == "score":
        score(args)
        return
    cases = UNSEEN if args.unseen else CASES
    texts = {
        json.loads(line)["text"]
        for split in ("train", "valid")
        for line in (args.source / f"{split}-manifest.jsonl").read_text().splitlines()
    }
    if any(text in texts for _, text, _ in cases):
        raise ValueError("Evaluation overlaps training")
    for label in args.variants:
        run_variant(args, label, cases, 73 if args.unseen else 42)


if __name__ == "__main__":
    main()
