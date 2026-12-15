"""Replace 50 or 100 synthetic clips with separate FLEURS train recordings."""
import argparse
import hashlib
import json
from pathlib import Path

from safetensors.torch import load_file, save_file
import torch

from fleurs_data import recordings, references
from kikimimi import load_release
from prepare import kana, reading, waveform
from round100 import panels


@torch.inference_mode()
def cache(root):
    model = load_release(root)
    import hira

    vocab = {c: i + 1 for i, c in enumerate(hira.CHARS)}
    previous = json.loads((root / "windows.json").read_text())
    groups = {r["group"] for r in previous}
    readings = {r["ref"] for r in previous}
    waveforms = {hashlib.sha256(pcm).digest() for _, pcm in recordings(root)}
    refs = references(root, "train")
    features, rows, captured = {}, [], []
    model.blocks[-2].register_forward_pre_hook(lambda _, args: captured.append(args[0]))
    # Fixed archive order. Use each sentence at most once, with no filtering
    # based on how easy it is for the recognizer to transcribe.
    for key, samples in recordings(root, "train"):
        text = refs[key]
        group = hashlib.sha256(text.encode()).hexdigest()
        digest = hashlib.sha256(samples).digest()
        if group in groups or digest in waveforms:
            continue
        ref = kana(reading(text))
        if ref in readings:
            continue
        groups.add(group)
        waveforms.add(digest)
        readings.add(ref)
        target = [vocab[c] for c in ref]
        x, _ = waveform(samples, 16000)
        n = len(x) // 640 - 1
        if not target or len(target) + sum(a == b for a, b in zip(target, target[1:])) > n:
            raise ValueError(key)
        model(x[None], torch.tensor([len(x)]))
        name = f"realtrain-{key}"
        features[name] = captured.pop()[0, :n].clone().contiguous()
        rows.append(dict(name=name, group=group, ref=ref, target=target, seconds=len(samples) / 16000))
        if len(rows) == 100:
            break
    if len(rows) != 100:
        raise ValueError("Not enough distinct real training clips")
    save_file(features, root / "realtrain.safetensors")
    (root / "realtrain.json").write_text(json.dumps(rows, ensure_ascii=False))
    print("FLEURS train", len(rows), sum(r["seconds"] for r in rows))


def training_set(root, count):
    rows = panels(root)["train"][:100 - count]
    features = load_file(root / "synthetic.safetensors") if rows else {}
    if count:
        real = json.loads((root / "realtrain.json").read_text())
        rows.extend(real[:count])
        features.update(load_file(root / "realtrain.safetensors"))
    if len(rows) != 100 or len({r["group"] for r in rows}) != 100:
        raise ValueError("Expected 100 different training texts")
    return rows, features


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    torch.set_num_threads(2)
    cache(p.parse_args().root)
