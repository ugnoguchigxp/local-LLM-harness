"""Reuse the exact 100/100/32/266 panels for the single-model Qwen experiment."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
from scipy.signal import resample_poly

from fleurs_data import recordings, references
from prepare import synthetic, waveform
from round100 import panels


def staged(root):
    meta = json.loads((root / "clips.json").read_text())
    with np.load(root / "audio.npz") as audio:
        for r in meta:
            yield r, audio[r["name"]]


def prepare(source, out, experiments):
    previous = {r["name"]: r for r in json.loads((source / "windows.json").read_text())}
    train_order = {r["name"]: i for i, r in enumerate(panels(source)["train"])}
    meta, clips = [], {}
    for split, key, text, _, (pcm, rate) in synthetic(experiments):
        name = f"{split}-{key}"
        if name not in previous:
            continue
        row = previous[name]
        if row["group"] != hashlib.sha256(text.encode()).hexdigest():
            raise ValueError(name)
        if rate != 16000:
            pcm = resample_poly(pcm, 16000, rate).astype("float32")
        _, onset = waveform(pcm, 16000)
        if row["onset"] != onset:
            raise ValueError("Unexpected onset")
        meta.append(dict(name=name, panel=row["panel"], text=text, kana=row["ref"], onset=onset,
                         order=train_order.get(name), seconds=len(pcm) / 16000))
        clips[name] = pcm
    refs = references(source)
    for key, pcm in recordings(source):
        name = f"fleurs-{key}"
        row = previous[name]
        text = refs[key]
        if row["group"] != hashlib.sha256(text.encode()).hexdigest():
            raise ValueError(name)
        meta.append(dict(name=name, panel="fleurs", text=text, kana=row["ref"], onset=row["onset"],
                         order=None, seconds=len(pcm) / 16000))
        clips[name] = pcm
    if len(meta) != 498 or set(clips) != set(previous):
        raise ValueError("Different evaluation panel")
    train = [r for r in meta if r["order"] is not None]
    if len(train) != 100 or {r["text"] for r in train} & {r["text"] for r in meta if r["order"] is None}:
        raise ValueError("Invalid train split")
    print(len(clips), sum(r["seconds"] for r in train))
    np.savez(out / "audio.npz", **clips)
    (out / "clips.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("source", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--experiments", type=Path, default=Path("/srv/ai/experiments"))
    args = p.parse_args()
    prepare(args.source, args.out, args.experiments)
