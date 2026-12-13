"""Generate paired listening samples and measure warmed, streamed PCM latency."""
from __future__ import annotations

import argparse
import hashlib
import html
import json
import statistics
import time
import wave
from datetime import datetime, timezone
from pathlib import Path

from common import atomic_json
from run import ORIGINAL_GGUF
from stream_demo import INSTRUCTIONS, SpeechWorker

PROMPTS = {
    "conversation": ("日常会話", "おはようございます。今日は少し冷えますね。温かいお茶でも飲みながら、ゆっくり始めましょう。"),
    "guidance": ("案内", "ご予約ありがとうございます。受付は午後三時からです。入口の右側で、お名前をお知らせください。"),
    "readings": ("日付と難しい読み", "四月一日の予定を確認します。重複した項目を整理して、代替案と進捗状況を共有します。"),
}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    args.out.mkdir(parents=True, exist_ok=False)
    voices = {voice: str(args.root / "references" / f"inference-{voice}.wav") for voice in INSTRUCTIONS}
    report = {"created_at": datetime.now(timezone.utc).isoformat(), "steps": 4,
              "latency_scope": "warmed worker PCM receipt; playback and network excluded; concurrent host workload uncontrolled",
              "human_listening": "pending", "models": {}, "results": []}
    for model_name, model in (("baseline", Path(ORIGINAL_GGUF)), ("adapted", args.model)):
        with model.open("rb") as handle:
            digest = hashlib.file_digest(handle, "sha256").hexdigest()
        load_started = time.perf_counter()
        worker = SpeechWorker(args.out / f"{model_name}-worker.log", str(model), voices)
        load_seconds = time.perf_counter() - load_started
        report["models"][model_name] = {"path": str(model), "sha256": digest, "load_seconds": load_seconds}
        try:
            for voice in voices:
                for _ in worker.synthesize("こんにちは。音声の準備をしています。", f"warm-{voice}",
                                           voice=voice, instructions=INSTRUCTIONS[voice]):
                    pass
            for key, (label, text) in PROMPTS.items():
                for voice in voices:
                    request_id = f"{model_name}-{key}-{voice}"
                    pcm, first = bytearray(), None
                    started = time.perf_counter()
                    for chunk in worker.synthesize(text, request_id, voice=voice, instructions=INSTRUCTIONS[voice]):
                        if first is None:
                            first = time.perf_counter() - started
                        pcm.extend(chunk)
                    elapsed = time.perf_counter() - started
                    if not pcm:
                        raise RuntimeError("empty audio")
                    path = args.out / f"{request_id}.wav"
                    with wave.open(str(path), "wb") as handle:
                        handle.setnchannels(1)
                        handle.setsampwidth(2)
                        handle.setframerate(worker.sample_rate)
                        handle.writeframes(pcm)
                    duration = len(pcm) / 2 / worker.sample_rate
                    row = {"model": model_name, "prompt": key, "label": label, "voice": voice, "text": text,
                           "audio": path.name, "audio_seconds": duration, "first_pcm_seconds": first,
                           "generation_seconds": elapsed, "rtf": elapsed / duration}
                    report["results"].append(row)
                    atomic_json(args.out / "summary.json", report)
                    print(json.dumps(row, ensure_ascii=False), flush=True)
        finally:
            worker.close()
        rows = [r for r in report["results"] if r["model"] == model_name]
        report["models"][model_name].update(
            first_pcm_median_seconds=statistics.median(r["first_pcm_seconds"] for r in rows),
            generation_median_seconds=statistics.median(r["generation_seconds"] for r in rows),
            rtf_median=statistics.median(r["rtf"] for r in rows),
            total_audio_seconds=sum(r["audio_seconds"] for r in rows),
            total_generation_seconds=sum(r["generation_seconds"] for r in rows))
    report["complete"] = True
    atomic_json(args.out / "summary.json", report)
    parts = ["<!doctype html><html lang='ja'><meta charset='utf-8'><title>TTS比較サンプル</title>",
             "<h1>元モデルとMF学習1000更新の比較</h1>",
             "<p>男女の固定参照、4ステップ。自然さの評価は試聴で行ってください。速度はモデル読込後のPCM受信時間で、音声再生とネットワークの時間は含みません。同時実行の負荷は固定していません。</p>"]
    for key, (label, text) in PROMPTS.items():
        parts.extend(["<h2>" + label + "</h2><p>" + html.escape(text) + "</p>",
                      "<table><thead><tr><th>声</th><th>元モデル</th><th>学習1000更新</th></tr></thead><tbody>"])
        for voice, name in (("female", "女性"), ("male", "男性")):
            parts.append("<tr><th>" + name + "</th>")
            for model in ("baseline", "adapted"):
                row = next(r for r in report["results"] if r["model"] == model and r["prompt"] == key and r["voice"] == voice)
                parts.append(f"<td><audio controls preload='none' src='{row['audio']}'></audio><p>先頭PCM {row['first_pcm_seconds']:.3f}秒 / 全文生成 {row['generation_seconds']:.3f}秒 / 音声 {row['audio_seconds']:.2f}秒</p></td>")
            parts.append("</tr>")
        parts.append("</tbody></table>")
    parts.append("<h2>速度集計</h2><pre>" + html.escape(json.dumps(report["models"], ensure_ascii=False, indent=2)) + "</pre></html>")
    (args.out / "index.html").write_text("\n".join(parts))


if __name__ == "__main__":
    main()
