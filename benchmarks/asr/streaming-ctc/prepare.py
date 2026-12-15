"""Cache frozen Kikimimi features outside the repository for the latency experiment."""
import argparse
import hashlib
import json
from pathlib import Path
import unicodedata

import numpy as np
from scipy.signal import resample_poly
import soundfile as sf
import torch
from safetensors.torch import save_file

from fleurs_data import recordings, references
from kikimimi import checksum, load_release


def kana(text):
    text = unicodedata.normalize("NFKC", text)
    out = "".join(chr(ord(c) - 96) if "ァ" <= c <= "ヴ" else c for c in text)
    return "".join(c for c in out if "ぁ" <= c <= "ゔ" or c == "ー")


def synthetic(root):
    # These labels are provisional kana-whisper transcripts from the earlier TTS trial.
    for split in ("train", "valid"):
        path = root / "miyabi-meanflow-20261213" / f"{split}-manifest.jsonl"
        for line in path.read_text().splitlines():
            row = json.loads(line)
            src = json.loads(Path(row["source_record"]).read_text())
            accepted, = [a for a in src.get("attempts", [src]) if a["accepted"]]
            if accepted["phoneme_error_rate"] != 0 or checksum(Path(row["audio"])) != row["audio_sha256"]:
                raise ValueError(row["audio"])
            yield split, row["audio_sha256"], row["text"], accepted["asr_text"], sf.read(row["audio"], dtype="float32")
    yield from miyabi(root)


def miyabi(root):
    folder = root / "miyabi-phrase-20261214-xROtBBx0"
    metrics = json.loads((folder / "panel-metrics.json").read_text())["items"]
    for row in json.loads((folder / "natural/runs.json").read_text()):
        key = f"natural/{row['voice']}-{row['k']}.wav"
        path = folder / key
        if checksum(path) != metrics[key]["sha256"]:
            raise ValueError(path)
        yield "miyabi", path.name, row["text"], metrics[key]["reading"], sf.read(path, dtype="float32")


def reading(text):
    import pyopenjtalk

    return "".join(w["pron"] for w in pyopenjtalk.run_frontend(text))


def fleurs(root):
    refs = references(root)
    for key, samples in recordings(root):
        text = refs.pop(key)
        yield "fleurs", key, text, reading(text), (samples, 16000)
    if refs:
        raise ValueError("Unpaired FLEURS transcripts")


def waveform(samples, rate):
    if rate != 16000:
        samples = resample_poly(samples, 16000, rate).astype("float32")
    # Match the previous 320 ms pre-roll. Only consume complete 40 ms pushes.
    x = np.pad(samples, (5120, 10240 + (-len(samples)) % 640))
    active = np.flatnonzero(np.mean(x.reshape(-1, 160) ** 2, axis=1) >= .0001)
    if not len(active):
        raise ValueError("Silent clip")
    return torch.from_numpy(x), int(active[0] * 10)


@torch.no_grad()
def prepare(root, experiments):
    model = load_release(root)
    import hira
    vocab = {c: i + 1 for i, c in enumerate(hira.CHARS)}
    captured = []
    model.blocks[-2].register_forward_pre_hook(lambda _, args: captured.append(args[0]))
    train_texts, train_wavs = set(), set()
    for dataset in (synthetic(experiments), fleurs(root)):
        cache, meta = {}, []
        for split, key, text, reading, audio in dataset:
            x, onset = waveform(*audio)
            ref = kana(reading)
            group = hashlib.sha256(text.encode()).hexdigest()
            digest = hashlib.sha256(x.numpy().tobytes()).hexdigest()
            if split == "train":
                train_texts.add(group)
                train_wavs.add(digest)
            elif group in train_texts or digest in train_wavs:
                raise ValueError(f"Split overlap in {key}")
            # The streaming front end holds back one 40 ms step until more PCM arrives.
            n = len(x) // 640 - 1
            logits, _ = model(x[None], torch.tensor([len(x)]))
            name = f"{split}-{key}"
            cache[name] = captured.pop()[0, :n].clone().contiguous()
            target = [vocab[c] for c in ref]
            if not target or len(target) + sum(a == b for a, b in zip(target, target[1:])) > n:
                raise ValueError(f"Invalid reference for {name}")
            meta.append(dict(name=name, split=split, group=group, onset=onset, ref=ref, target=target,
                             base=logits[0, :n].argmax(-1).tolist(), seconds=len(audio[0]) / audio[1]))
            if len(meta) % 100 == 0:
                print(split, len(meta), flush=True)
        part = "real" if split == "fleurs" else "synthetic"
        save_file(cache, root / f"{part}.safetensors")
        (root / f"{part}.json").write_text(json.dumps(meta, ensure_ascii=False))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("--experiments", type=Path, default=Path("/srv/ai/experiments"))
    args = p.parse_args()
    torch.set_num_threads(2)
    prepare(args.root.resolve(), args.experiments)
