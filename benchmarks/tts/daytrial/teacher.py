"""Offline Qwen teacher, with resumable outputs and conservative ASR screening.

ASR screening is provisional: it cannot certify lexical pitch accent and can
silently normalize a mispronunciation. Human listening remains a separate gate.
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import os
import re
import subprocess
import time
from pathlib import Path

from common import atomic_json, edit_distance
from corpus import build_corpus, phrase_reading, write_corpus


def phonemes(text: str, *, suffix_size: int = 0) -> list[str]:
    import pyopenjtalk
    return normalize_phones(pyopenjtalk.g2p(text).split(), suffix_size=suffix_size)


def normalize_phones(tokens: list[str], *, suffix_size: int = 0) -> list[str]:
    result = []
    boundary = True
    remaining = sum(p not in {"pau", "sil"} for p in tokens)
    for phone in tokens:
        if phone in {"pau", "sil"}:
            boundary = True
            continue
        phone = {"I": "i", "U": "u"}.get(phone, phone)
        if not boundary and remaining != suffix_size and (
                (result[-1] == "o" and phone == "u") or (result[-1] == "e" and phone == "i")):
            phone = result[-1]
        result.append(phone)
        remaining -= 1
        boundary = False
    return result


def score_reading(transcript: str, expected: str, target: str | None = None) -> dict:
    phrase = phonemes(target) if target else []
    # ASR sometimes omits punctuation, e.g. デイチ instead of デ、イチ.
    # At a known phrase start the イ cannot lengthen the previous デ.
    suffix = len(phrase) if target and expected.rstrip("。！？!?").endswith(target) else 0
    reference = phonemes(expected, suffix_size=suffix)
    actual = phonemes(transcript, suffix_size=suffix)
    per = edit_distance(actual, reference) / max(1, len(reference))
    exact = not phrase or any(actual[i:i + len(phrase)] == phrase
                              for i in range(len(actual) - len(phrase) + 1))
    return {"phoneme_error_rate": per, "target_phonemes_exact": exact,
            "accepted": per <= .03 and exact}


def screen(path: Path, expected_reading: str, target_reading: str | None = None,
           *, transcript_dir: Path | None = None) -> dict:
    import numpy as np
    import pyopenjtalk
    import soundfile as sf
    audio, sr = sf.read(path, dtype="float32")
    duration = len(audio) / sr
    kana_model = os.environ.get("TTS_KANA_MODEL")
    metrics = {"seconds": duration, "finite": bool(np.isfinite(audio).all()),
               "peak": float(np.max(np.abs(audio))) if len(audio) else 0,
               "rms": float(np.sqrt(np.mean(audio**2))) if len(audio) else 0,
               "clipping_fraction": float(np.mean(np.abs(audio) >= 32767 / 32768)) if len(audio) else 0,
               "human_review": "pending", "screening": "kana-whisper" if kana_model else "unprompted-whisper-plus-g2p"}
    if (not metrics["finite"] or not 1 <= duration <= 25 or not 0.01 < metrics["peak"] < 1
            or metrics["rms"] < 0.002 or metrics["clipping_fraction"] > 0.001):
        return {**metrics, "accepted": False, "reason": "waveform"}
    # Keep recognition out of the GPU used by the teacher. No request to a
    # production Provider, and no target-text prompt supplied to Whisper.
    with path.open("rb") as handle:
        metrics["audio_sha256"] = hashlib.file_digest(handle, "sha256").hexdigest()
    prefix = (transcript_dir or path.parent) / path.stem
    prefix.parent.mkdir(parents=True, exist_ok=True)
    with prefix.with_suffix(".asr.log").open("w") as log:
        subprocess.run([
            "/srv/ai/apps/whisper.cpp/build/bin/whisper-cli",
            "-m", kana_model or "/srv/ai/models/whisper-large-v3-turbo-ggml/ggml-large-v3-turbo-q5_0.bin",
            "-f", str(path), "-ng", "-t", "6", "-l", "ja", "-nt", "-np",
            "-otxt", "-of", str(prefix), "-bs", "1", "-bo", "1",
        ], stdout=log, stderr=subprocess.STDOUT, check=True, timeout=120)
    transcript = prefix.with_suffix(".txt").read_text().strip()
    normalize = lambda s: re.sub(r"[^ァ-ヺー]", "", pyopenjtalk.g2p(s, kana=True))
    expected = normalize(expected_reading)
    actual = normalize(transcript)
    cer = edit_distance(expected, actual) / max(1, len(expected))
    # Kana spelling differs for the same sound (キョウ / キョー). Score
    # phoneme tokens as the admission gate; retain kana CER as a diagnostic.
    return {**metrics, "asr_text": transcript, "asr_reading": actual,
            "expected_reading": expected, "kana_cer": cer,
            **score_reading(transcript, expected_reading, target_reading), "reason": "provisional-asr-screen"}


def prepare_qwen(path: str):
    import torch
    from qwen_tts import Qwen3TTSModel
    model = Qwen3TTSModel.from_pretrained(path, device_map="cuda:0",
                                         dtype=torch.bfloat16, attn_implementation="sdpa")
    codec = model.model.speech_tokenizer
    codec.model.to("cpu")
    codec.device = torch.device("cpu")
    return model


def configure_sampling(seed: int) -> None:
    import torch
    torch.set_num_threads(8)
    torch.manual_seed(seed)
    native = torch.multinomial

    def multinomial(probabilities, num_samples, replacement=False, *, generator=None, out=None):
        if probabilities.device.type == "cuda":
            sampled = native(probabilities.float().cpu(), num_samples, replacement).to(probabilities.device)
            if out is not None:
                out.copy_(sampled)
                return out
            return sampled
        return native(probabilities, num_samples, replacement, generator=generator, out=out)

    torch.multinomial = multinomial


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--seconds", type=float, default=6 * 3600)
    args = parser.parse_args()
    import numpy as np
    import soundfile as sf
    import torch
    configure_sampling(20261212)
    root = args.root
    root.mkdir(parents=True, exist_ok=True)
    (root / "teacher-finished.json").unlink(missing_ok=True)
    (root / "teacher").mkdir(exist_ok=True)
    (root / "references").mkdir(exist_ok=True)
    write_corpus(root / "corpus.jsonl")
    reference_text = "こんにちは。今日はよく晴れていますね。少し休んでから、ゆっくり一緒に始めましょう。"
    voices = {
        "female": "日本語を母語とする成人女性の声。落ち着いた中音域で、標準語を明瞭に、ごく自然な会話の調子で話す。感情表現は控えめ。",
        "male": "日本語を母語とする成人男性の声。穏やかな中低音で、標準語を明瞭に、ごく自然な会話の調子で話す。感情表現は控えめ。",
    }
    if not all((root / "references" / f"{voice}.wav").exists() for voice in voices):
        model = prepare_qwen("/srv/ai/models/qwen-tts/Qwen3-TTS-12Hz-1.7B-VoiceDesign")
        for voice, instruction in voices.items():
            path = root / "references" / f"{voice}.wav"
            if path.exists():
                continue
            wavs, sr = model.generate_voice_design(text=reference_text, language="Japanese",
                                                   instruct=instruction, max_new_tokens=700)
            sf.write(path, wavs[0], sr, subtype="PCM_16")
            atomic_json(path.with_suffix(".json"), {"text": reference_text, "voice_caption": instruction})
        del model
        gc.collect()
        torch.cuda.empty_cache()
    # A malformed reference must not be silently reused to generate a dataset.
    for voice in voices:
        path = root / "references" / f"{voice}.wav"
        metrics = screen(path, "コンニチワ。キョウワヨクハレテイマスネ。スコシヤスンデカラ、ユックリイッショニハジメマショウ。")
        atomic_json(path.with_suffix(".screen.json"), metrics)
        if not metrics["accepted"]:
            raise RuntimeError(f"reference failed provisional screening: {voice}: {metrics}")
        # Inference uses the same fixed four-second reference for the baseline
        # and candidate. Training limits reference context to six seconds.
        audio, sr = sf.read(path, dtype="float32")
        sf.write(root / "references" / f"inference-{voice}.wav", audio[:4 * sr], sr, subtype="PCM_16")
    model = prepare_qwen(str(root / "models/qwen-base"))
    prompts = {voice: model.create_voice_clone_prompt(ref_audio=str(root / "references" / f"{voice}.wav"),
                                                     ref_text=reference_text, x_vector_only_mode=False)
               for voice in voices}
    rows = build_corpus()
    # Interleave groups so a deadline cannot leave only a narrow word category.
    import random
    random.Random(20261212).shuffle(rows)
    rows = [row for row in rows if row["split"] == "train"]
    if args.limit:
        rows = rows[:args.limit]
    stop = time.monotonic() + args.seconds
    for index, row in enumerate(rows):
        for voice in voices:
            stem = root / "teacher" / f"{row['id']}-{voice}"
            record_path = stem.with_suffix(".json")
            if record_path.exists():
                continue
            if time.monotonic() >= stop:
                return
            accepted = False
            attempts = []
            for mode, synthesis_text in (("original", row["text"]), ("kana", row["reading"])):
                start = time.perf_counter()
                wavs, sr = model.generate_voice_clone(text=synthesis_text, language="Japanese",
                                                      voice_clone_prompt=prompts[voice],
                                                      max_new_tokens=650, do_sample=False)
                wave = np.asarray(wavs[0], dtype=np.float32)
                path = Path(str(stem) + f"-{mode}.wav")
                sf.write(path, wave, sr, subtype="PCM_16")
                # A target-word error should trigger the kana retry even if the
                # whole-utterance error rate is just under the cutoff.
                metrics = screen(path, row["reading"], phrase_reading(row["phrase_group"]))
                attempt = {"mode": mode, "audio": str(path), "synthesis_text": synthesis_text,
                           "generation_seconds": time.perf_counter() - start, **metrics}
                attempts.append(attempt)
                if metrics["accepted"]:
                    accepted = True
                    break
            record = {**row, "speaker_id": voice, "voice_caption": voices[voice],
                      "style_caption": "落ち着いた自然な標準語の会話。感情表現は控えめ。",
                      "accepted": accepted, "attempts": attempts}
            atomic_json(record_path, record)
            print(json.dumps({"row": index, "id": row["id"], "voice": voice,
                              "accepted": accepted, "attempts": len(attempts),
                              "seconds": attempts[-1]["seconds"]}, ensure_ascii=False), flush=True)
    atomic_json(root / "teacher-finished.json", {"rows_requested": len(rows), "voices": list(voices),
                                               "full_corpus": not bool(args.limit)})


if __name__ == "__main__":
    main()
