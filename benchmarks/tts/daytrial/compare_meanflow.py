"""Compare the previous MF-1000 and both new students after selection, on identical inputs."""
from __future__ import annotations

import argparse
import json
import os
import random
import re
import statistics
import subprocess
import sys
import wave
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

from common import PROTOCOL, atomic_json, sha
from evaluate import render, summary
from listen import listening_form, write_form
from panel import CONTROL, score
from revision_corpus import PANEL
from run import check_pair
from samples import PROMPTS
from stream_demo import INSTRUCTIONS, SpeechWorker
from stream_review import CASES

LABELS = {"reference": "前回の1000更新版", "step500": "今回の500更新版", "step1000": "今回の1000更新版"}
READINGS = {
    "conversation": "オハヨウゴザイマス。キョウワスコシヒエマスネ。アタタカイオチャデモノミナガラ、ユックリハジメマショウ。",
    "guidance": "ゴヨヤクアリガトウゴザイマス。ウケツケワゴゴサンジカラデス。イリグチノミギガワデ、オナマエヲオシラセクダサイ。",
    "readings": "シガツツイタチノヨテイヲカクニンシマス。チョウフクシタコウモクヲセイリシテ、ダイタイアントシンチョクジョウキョウヲキョウユウシマス。",
}


def benchmark_rows():
    tasks = [
        dict(group=group, key=key, text=text, reading=reading, voice=voice)
        for group, prompts in (
            ("sample", [(k, text, READINGS[k]) for k, (_, text) in PROMPTS.items()]),
            ("conversation", PANEL),
        )
        for key, text, reading in prompts for voice in INSTRUCTIONS
    ]
    random.Random(42).shuffle(tasks)
    return tasks + [dict(group="control", key=k, text=text, reading=reading, voice=v)
                    for k, text, reading in CONTROL for v in INSTRUCTIONS]


def read(path):
    return json.loads(path.read_text())


def models_and_holdout(root):
    state = read(root / "status.json")
    if (state["protocol"] != PROTOCOL or state["status"] != "completed-with-human-review-pending"
            or state.get("evaluation_incomplete") or state["evaluated_round"] != 2):
        raise ValueError("expected two completed rounds and frozen selection")
    paths = {"reference": root / "reference-mf-1000/candidate-F16.gguf",
             "step500": root / "gguf/round-1/candidate-F16.gguf",
             "step1000": root / "gguf/round-2/candidate-F16.gguf"}
    selected = f"step{state['best_round'] * 500}"
    hashes = {tag: sha(path) for tag, path in paths.items()}
    if (hashes["reference"] != state["distillation"]["reference_sha256"]
            or hashes[selected] != sha(root / "best-mf/candidate-F16.gguf")):
        raise ValueError("model changed after selection")
    for i, key in enumerate(("step500", "step1000"), 1):
        for part in ("dev", "conversation"):
            dev = read(root / f"evaluation/round-{i}-{part}/summary.json")
            if not dev["complete"] or dev["steps"] != 4 or dev["sha256"] != hashes[key]:
                raise ValueError("wrong student in development result")
    held = {tag: [] for tag in ("reference", "candidate", "original")}
    for seed in (42, 137):
        reports = {tag: read(root / f"evaluation/held-{tag}-{seed}/summary.json") for tag in held}
        student = reports["candidate"]
        for tag, report in reports.items():
            check_pair(student, report)
            if report["kind"] != "held-out" or report["seed"] != seed or report["n"] != 16 or report["steps"] != 4:
                raise ValueError("incomplete held-out comparison")
            if tag != "original" and report["sha256"] != hashes["reference" if tag == "reference" else selected]:
                raise ValueError("model changed during held-out comparison")
            held[tag].extend(report["results"])
    return paths, hashes, selected, held


def generate(out, models, voices):
    results = []
    for tag, model in models.items():
        worker = SpeechWorker(out / f"{tag}.log", str(model), voices)
        try:
            for voice in voices:
                for _ in worker.synthesize("こんにちは。音声の準備をしています。", f"warm-{voice}", voice=voice):
                    pass
            for task in benchmark_rows():
                dest = out / f"{tag}-{task['group']}-{task['key']}-{task['voice']}.wav"
                timing = render(worker, task["text"], dest, task["voice"], 4, 42)
                results.append({**task, **timing, "model": tag, "audio_sha256": sha(dest)})
            print("Rendered", tag, flush=True)
        finally:
            worker.close()
    return results


def stream_cases(out, models, voices):
    rows = []
    # Rotate the model order across prompts so the same model does not always run first.
    tags = list(models)
    for case, text in CASES.items():
        for v, voice_path in voices.items():
            phrases = None
            for tag in tags:
                dest = out / "streams" / f"{tag}-{case}-{v}"
                command = [sys.executable, str(Path(__file__).with_name("stream_demo.py")),
                           "--model", str(models[tag]), "--out", str(dest), "--voice", v,
                           "--reference", voice_path, "--text", text, "--characters-per-second", "30",
                           "--steps", "4", "--warmup", "--pace", "--soft-breaks", "--bridge-wait", "--pcm-stdout"]
                pcm = subprocess.run(command, stdout=subprocess.PIPE, timeout=90, check=True).stdout
                row = read(dest / "events.json")
                parts = list({e["phrase_index"]: e["phrase"] for e in row.pop("events")}.values())
                if (row["cancelled"] or row["estimated_signal_from_first_character_s"] is None or
                        "".join(parts) != text or (phrases is not None and parts != phrases)):
                    raise ValueError("mismatched stream input or missing audio")
                phrases = parts
                wav = dest / "stream.wav"
                with wave.open(str(wav)) as f:
                    if pcm != f.readframes(f.getnframes()):
                        raise ValueError("corrupted stream")
                rows.append(dict(row, group="stream", key=case, model=tag, phrases=parts,
                                 audio=str(wav), audio_sha256=sha(wav)))
                print("Streamed", tag, case, v, flush=True)
            tags = tags[1:] + tags[:1]
    return rows


def metrics(rows):
    result = summary(rows)
    for key in ("seconds", "generation_seconds", "rtf", "first_pcm_seconds", "pause_s", "onset_s", "tail_s"):
        result[key + "_median"] = statistics.median(r[key] for r in rows)
    result["within_500ms"] = sum(r["signal_start_s"] is not None and r["signal_start_s"] <= .5 for r in rows)
    def no_punctuation(text):
        return re.sub(r"[。、「」！？!?\s]", "", text)
    result["punctuation_only"] = sum(r["phoneme_error_rate"] > 0 and
                                     no_punctuation(r.get("asr_text", "")) == no_punctuation(r["reading"])
                                     for r in rows)
    result["max_deficit_s"] = max(r["buffer_deficit_s"] for r in rows)
    return result


def streaming_metrics(rows):
    return dict(n=len(rows),
                first_character_s=statistics.median(r["estimated_signal_from_first_character_s"] for r in rows),
                commit_s=statistics.median(r["estimated_signal_from_phrase_commit_s"] for r in rows),
                max_deficit_s=max(r["playback_deficit_including_input_wait_seconds"] for r in rows),
                max_bridge_s=max(r["bridge_seconds"] for r in rows))


def make_listening(out, rows, selected, conditions):
    dest = out / "listening"
    pairs, clip, group = listening_form(dest)
    index = {(r["model"], r["group"], r["key"], r["voice"]): r for r in rows}
    if len(index) != len(rows):
        raise ValueError("ambiguous recording")
    for part, title in (("stream", "文字ストリーム"), ("sample", "長めの試聴文"), ("conversation", "短い会話")):
        for student in (selected, "step500" if selected == "step1000" else "step1000"):
            examples = []
            for (model, kind, key, voice), left in index.items():
                if model != "reference" or kind != part:
                    continue
                right = index[student, kind, key, voice]
                if left["text"] != right["text"]:
                    raise ValueError("listening scripts differ")
                sides = [clip(LABELS[r["model"]], Path(r["audio"]), r["audio_sha256"]) for r in (left, right)]
                examples.append((left["text"], voice, *sides))
            group(f"{title} · 前回と{LABELS[student]}", examples)
    for model in LABELS:
        examples = []
        for v in INSTRUCTIONS:
            left, right = [index[model, "control", key, v] for key in ("raw", "kana")]
            examples.append((left["text"], v, clip("漢字", Path(left["audio"]), left["audio_sha256"]),
                             clip("かな", Path(right["audio"]), right["audio_sha256"])))
        group(f"漸進的 · {LABELS[model]}", examples)
    write_form(dest, pairs, conditions)
    return len(pairs)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", required=True, type=Path)
    args = parser.parse_args()
    root = args.root.resolve()
    paths, digests, selected, held = models_and_holdout(root)
    voices = {v: str(root / "references" / f"inference-{v}.wav") for v in INSTRUCTIONS}
    recognizer = root / "models/kana-whisper-ggml/ggml-model.bin"
    os.environ["TTS_KANA_MODEL"] = str(recognizer)
    out = root / "comparison"
    out.mkdir(exist_ok=True)
    conditions = dict(models=digests, selected=selected, seed=42, steps=4, protocol=PROTOCOL,
                      voices={k: sha(Path(v)) for k, v in voices.items()}, instructions=INSTRUCTIONS,
                      scorer=sha(recognizer), script=sha(Path(__file__)), tasks=benchmark_rows())
    manifest = out / "conditions.json"
    if manifest.exists() and read(manifest) != conditions:
        raise ValueError("comparison conditions changed")
    atomic_json(manifest, conditions)
    # Finish all latency measurements before starting CPU recognition.
    cache = out / "rendered.json"
    if not cache.exists():
        audio = generate(out, paths, voices)
        streams = stream_cases(out, paths, voices)
        atomic_json(cache, dict(rendered=audio, streams=streams))
    data = read(cache)
    if any(sha(Path(row["audio"])) != row["audio_sha256"] for row in data["rendered"] + data["streams"]):
        raise ValueError("comparison recording changed")
    targets = []
    for row in data["rendered"]:
        path = Path(row["audio"]).with_suffix(".json")
        if not path.exists():
            targets.append(row)
    with ProcessPoolExecutor(max_workers=4) as pool:
        for row in pool.map(score, targets):
            atomic_json(Path(row["audio"]).with_suffix(".json"), row)
    scored = []
    for row in data["rendered"]:
        saved = read(Path(row["audio"]).with_suffix(".json"))
        if any(saved[k] != value for k, value in row.items()):
            raise ValueError("score does not correspond to recording")
        scored.append(saved)
    result = {}
    for model in paths:
        items = [r for r in scored if r["model"] == model]
        utterances = [r for r in items if r["group"] != "control"]
        streams = [r for r in data["streams"] if r["model"] == model]
        if len(utterances) != 22 or len(streams) != 4:
            raise ValueError("missing comparison data")
        result[model] = dict(combined=metrics(utterances), streams=streaming_metrics(streams),
                             samples=metrics([r for r in items if r["group"] == "sample"]),
                             conversation=metrics([r for r in items if r["group"] == "conversation"]),
                             controls={k: metrics([r for r in items if r["key"] == k]) for k in ("raw", "kana")})
        print(model, result[model]["combined"], result[model]["streams"], flush=True)
    count = make_listening(out, scored + data["streams"], selected, conditions)
    atomic_json(out / "summary.json", dict(complete=True, human_review="pending", conditions=conditions,
                                          by_model=result, held_out={k: metrics(v) for k, v in held.items()},
                                          listening_pairs=count, rows=scored, streams=data["streams"]))


if __name__ == "__main__":
    main()
