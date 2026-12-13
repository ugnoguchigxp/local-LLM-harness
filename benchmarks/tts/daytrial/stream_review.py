"""Compare actual streamed output with and without phrase pacing on one device."""
from __future__ import annotations

import argparse
import json
import statistics
import subprocess
import sys
import wave
from pathlib import Path

from common import atomic_json, sha
from listen import review_form
from teacher import screen

CASES = {
    "polite": "お待たせしました。明日の予定をお知らせします。少し時間がありますので、先にお昼にしませんか？",
    "continuous": "もし週末に時間があったら一緒に駅前の新しいパン屋さんまで歩いてみませんか",
}
READINGS = {
    "polite": "オマタセシマシタ。アシタノヨテイオオシラセシマス。スコシジカンガアリマスノデ、サキニオヒルニシマセンカ？",
    "continuous": "モシシュウマツニジカンガアッタライッショニエキマエノアタラシイパンヤサンマデアルイテミマセンカ",
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    records = []
    for case, text in [*CASES.items(), ("stall", CASES["polite"])]:
        for voice in ("female", "male"):
            for enabled in ((False, True) if voice == "female" else (True, False)):
                tag = f"{case}-{voice}-{'paced' if enabled else 'raw'}"
                out = args.out / tag
                command = [sys.executable, str(Path(__file__).with_name("stream_demo.py")),
                           "--voice", voice, "--reference", str(args.root / "references" / f"inference-{voice}.wav"),
                           "--out", str(out), "--model", str(args.model), "--steps", "4", "--warmup",
                           "--text", text, "--pcm-stdout"]
                if case == "stall":
                    command += ["--characters-per-second", "14", "--pause-after", str(text.index("。") + 1),
                                "--pause-seconds", ".65"]
                if enabled:
                    command += ["--pace", "--soft-breaks", "--bridge-wait"]
                process = subprocess.run(command, stdout=subprocess.PIPE, check=True, timeout=90)
                result = json.loads((out / "events.json").read_text())
                chunks = result.pop("events")
                phrases = dict((r["phrase_index"], r["phrase"]) for r in chunks)
                if "".join(phrases.values()) != text or result["estimated_signal_from_first_character_s"] is None:
                    raise RuntimeError("lost text or no signal")
                with wave.open(str(out / "stream.wav")) as f:
                    if f.readframes(f.getnframes()) != process.stdout:
                        raise RuntimeError("PCM stream differs from WAV")
                records.append(dict(tag=tag, case=case, phrases=list(phrases.values()), **result))
                print(tag, result["estimated_signal_from_first_character_s"], result["activity"], flush=True)
    # Recognition is deliberately outside the latency benchmark.
    scored = {}
    for row in records:
        path = args.out / row["tag"] / "stream.wav"
        reading = READINGS["polite" if row["case"] == "stall" else row["case"]]
        key = sha(path), reading
        if key not in scored:
            scored[key] = screen(path, reading)
        row["screening"] = scored[key]
    metrics = {}
    for flag, stalled in ((False, False), (True, False), (False, True), (True, True)):
        rows = [r for r in records if r["pace"] == flag and (r["case"] == "stall") == stalled]
        key = ("stall_" if stalled else "") + ("paced" if flag else "raw")
        metrics[key] = {
            "n": len(rows),
            "median_commit_s": statistics.median(r["estimated_signal_from_phrase_commit_s"] for r in rows),
            "median_first_input_s": statistics.median(r["estimated_signal_from_first_character_s"] for r in rows),
            "exact_readings": sum(r["screening"].get("phoneme_error_rate") == 0 for r in rows),
            "max_commit_s": max(r["estimated_signal_from_phrase_commit_s"] for r in rows),
            "max_bridge_s": max(r["bridge_seconds"] for r in rows),
            "max_unbridged_deficit_s": max(r["deficit_without_bridge_s"] for r in rows),
            "max_buffer_deficit_s": max(r["playback_deficit_including_input_wait_seconds"] for r in rows),
            "max_pause_s": max(r["activity"]["pause_s"] for r in rows)}
    atomic_json(args.out / "summary.json", dict(model=sha(args.model), metrics=metrics, records=records,
                                               device_playback_measured=False, human_review="pending"))
    review_form(args.root, args.out)


if __name__ == "__main__":
    main()
