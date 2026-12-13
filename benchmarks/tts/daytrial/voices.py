"""Design fictional training and held-out voices in separate namespaces."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from audio_quality import trim_quiet_edges
from common import atomic_json
from teacher import configure_sampling, prepare_qwen, screen

ADDED = {
    "clear-female": "日本語を母語とする成人女性。明るく透明感のある中高音で、少し速めに、自然な標準語で話す。",
    "light-male": "日本語を母語とする成人男性。軽やかな中音域で、やや速めに、親しみやすい自然な標準語で話す。",
}
RESERVED = {
    "held-female": "日本語を母語とする落ち着いた大人の女性。やや低めの柔らかな声で、穏やかに標準語で話す。",
    "held-male": "日本語を母語とする中年の男性。低くよく通る声で、ゆっくりと丁寧な標準語で話す。",
}
REFERENCE = "こんにちは。風が気持ちいいですね。散歩に出かけてみませんか。"
READING = "コンニチワ。カゼガキモチイイデスネ。サンポニデカケテミマセンカ。"


def main() -> None:
    import torch
    import soundfile as sf
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    args = parser.parse_args()
    configure_sampling(20261213)
    folder = args.root / "references"
    folder.mkdir(parents=True, exist_ok=True)
    model = prepare_qwen("/srv/ai/models/qwen-tts/Qwen3-TTS-12Hz-1.7B-VoiceDesign")
    for number, (name, instruction) in enumerate((ADDED | RESERVED).items()):
        meta = folder / f"{name}.json"
        if meta.exists() and json.loads(meta.read_text())["accepted"]:
            continue
        for attempt in range(5):
            seed = 20261213 + number * 100 + attempt
            torch.manual_seed(seed)
            waves, sr = model.generate_voice_design(text=REFERENCE, language="Japanese",
                                                   instruct=instruction, max_new_tokens=360)
            path = folder / f"{name}-{attempt}.wav"
            sf.write(path, waves[0], sr, subtype="PCM_16")
            audio, _ = sf.read(path, dtype="float32")
            clean, timing = trim_quiet_edges(audio, sr)
            if timing["review"] or len(clean) < 4 * sr:
                continue
            selected = folder / f"{name}.wav"
            sf.write(selected, clean, sr, subtype="PCM_16")
            metrics = screen(selected, READING, READING)
            print(name, seed, metrics.get("asr_text"), metrics["accepted"], flush=True)
            if metrics["accepted"]:
                sf.write(folder / f"inference-{name}.wav", clean[:4 * sr], sr, subtype="PCM_16")
                atomic_json(meta, {**metrics, "text": REFERENCE, "caption": instruction, "seed": seed,
                                   "timing": timing, "held_out": name in RESERVED})
                break
        else:
            raise RuntimeError(f"reference failed review: {name}")


if __name__ == "__main__":
    main()
