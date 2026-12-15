"""Cache layer-26 inputs of the frozen FP32 0.6B backbone for matched training."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np
from safetensors.torch import save_file
import torch

from fleurs_data import recordings, references
from qwen_adapter import leading
from qwen_ja_data import staged
from qwen_panel import prefix
from qwen_prefix import Recognizer


def examples(root, data, vad, part):
    if part == "synth":
        for row, pcm in staged(root):
            if row["panel"] == "train":
                # The previous experiment used a 320 ms silent pre-roll.
                padded = np.pad(pcm, (5120, 0))
                yield row, pcm, padded, (row["onset"] + 10) * 16
        return
    # Keep the 100 real recordings, their order and their dev exclusions fixed.
    chosen = {r["name"].removeprefix("realtrain-"): (i, r) for i, r in
              enumerate(json.loads((data / "realtrain.json").read_text()))}
    triggers = {r["name"]: r["trigger"] for r in json.loads((vad / "train-vad.json").read_text())}
    refs = references(data, "train")
    for key, pcm in recordings(data, "train", normalize_peak=False):
        if key not in chosen:
            continue
        order, old = chosen.pop(key)
        if old["group"] != hashlib.sha256(refs[key].encode()).hexdigest():
            raise ValueError("Text mismatch")
        row = dict(order=order, name=old["name"], text=refs[key], seconds=old["seconds"])
        full = pcm * (.8 / max(1e-8, np.abs(pcm).max()))
        yield row, full, pcm, triggers[key]
        if not chosen:
            break


def teacher_input(model, x, y):
    # Each output position sees the prompt and only the PRECEDING labels.
    ids = x.input_ids
    if len(y) > 1:
        ids = torch.cat([ids, torch.tensor([y[:-1]], device=ids.device)], -1)
    audio = model.get_audio_features(x.input_features, x.feature_attention_mask)
    embedded = model.get_input_embeddings()(ids)
    return embedded.masked_scatter((ids == model.config.audio_token_id).unsqueeze(-1), audio)


@torch.inference_mode()
def cache(asr, root, data, vad, part):
    net = asr.net
    tok = asr.processor.tokenizer
    if len(net.model.layers) != 28 or net.lm_head.in_features != 1024 or tok.eos_token_id != 151645:
        raise ValueError("Expected Qwen3-ASR-0.6B")
    captured = []
    hook = net.model.layers[-2].register_forward_pre_hook(lambda _, a: captured.append(a[0]))
    rows, feats = [], {}
    for row, pcm, raw, end in examples(root, data, vad, part):
        name = row["name"]
        target = tok.encode(row["text"], add_special_tokens=False) + [tok.eos_token_id]
        first = tok.encode(leading(row["text"]), add_special_tokens=False)[0]
        record = dict(name=name, order=row["order"], seconds=row["seconds"], target=target, first=first)
        for ms in (0, 128, 320):
            sound = pcm if ms == 0 else prefix(raw, end, ms)
            x = asr.inputs(sound)
            emb = teacher_input(net, x, target if ms == 0 else [first])
            hidden = net.model(inputs_embeds=emb, use_cache=False).last_hidden_state
            feats[f"{name}/{ms}"] = captured.pop()[0].cpu().contiguous()
            if row["order"] == 0:
                feats[f"check/{ms}"] = hidden[0].cpu().contiguous()
        rows.append(record)
        if len(rows) % 20 == 0:
            print(part, len(rows), flush=True)
    hook.remove()
    if sorted(r["order"] for r in rows) != list(range(100)):
        raise ValueError("Wrong panel size")
    save_file(feats, root / f"{part}.safetensors")
    (root / f"{part}.json").write_text(json.dumps(sorted(rows, key=lambda r: r["order"])))


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("weights", type=Path)
    p.add_argument("data", type=Path)
    p.add_argument("vad", type=Path)
    p.add_argument("root", type=Path)
    p.add_argument("parts", nargs="+", choices=("synth", "real"))
    args = p.parse_args()
    model = Recognizer(args.weights)
    for part in args.parts:
        cache(model, args.root, args.data, args.vad, part)
