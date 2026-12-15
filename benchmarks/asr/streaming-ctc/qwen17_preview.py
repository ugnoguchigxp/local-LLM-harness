"""Same 100 parents as the LSP trial. Reuse the unmodified 1.7B 80 ms cache."""
import argparse
import json
from pathlib import Path

from safetensors.torch import load_file
import torch

from fleurs_data import references
from qwen17_round import selected
from qwen_adapter import leading, trial
from qwen_panel import prefix
from qwen_prefix import Recognizer


@torch.no_grad()
def recapture(asr, clips):
    return torch.cat([asr.first(prefix(pcm, end, 80))[1].cpu() for _, pcm, end in clips])


def fit(data, vad, weights, features, output, n, update=None):
    output.mkdir()
    cfg = json.loads((features / "config.json").read_text())
    if (Path(cfg["weights"]) != weights or cfg["wait"] != 80 or Path(cfg["vad"]) != vad
            or Path(cfg["data"]) != data or 28 not in cfg["depths"]):
        raise ValueError("Wrong base or timing")
    asr = Recognizer(weights)
    if update:
        from qwen17_train import merge
        merge(asr.net, update)
    tok = asr.processor.tokenizer
    panels = []
    for split in ("train", "dev"):
        names = json.loads((features / f"{split}.json").read_text())
        ids = {name: i for i, name in enumerate(names)}
        refs = references(data, split)
        if len(ids) != len(names) or refs.keys() != ids.keys():
            raise ValueError("Incomplete feature cache")
        clips = selected(data, vad, split, n)
        order = [name for name, _, _ in clips]
        if update:
            x = recapture(asr, clips)
        else:
            x = load_file(features / f"{split}.safetensors")["28"][[ids[k] for k in order]]
        text = [leading(refs[k]) for k in order]
        y = torch.tensor([tok.encode(t, add_special_tokens=False)[0] for t in text])
        panels.append((x, None, y, text))
    trial(output, panels, tok, asr.net.lm_head.weight, n, "d28-")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    for name in ("data", "vad", "weights", "features", "output"):
        p.add_argument(name, type=Path)
    p.add_argument("--limit", type=int, default=100)
    p.add_argument("--update", type=Path)
    a = p.parse_args()
    fit(a.data, a.vad, a.weights, a.features, a.output, a.limit, a.update)
