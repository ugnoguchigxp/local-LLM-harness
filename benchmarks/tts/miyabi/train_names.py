"""Distil Japanese name readings into new, isolated Miyabi vocabulary rows."""

from __future__ import annotations

import argparse
import json
import math
import shutil
import tempfile
from pathlib import Path

import numpy as np
import torch
from irodori_tts.tokenizer import PretrainedTextTokenizer
from safetensors.torch import save_file
from tokenizers import Tokenizer

import train_chunkwise as tr
from name_readings import ELEMENTS, NAMES, PHRASES, TERMS, readings
from train_initialisms import BATCH, KEY, NOISE, VOICES, distillation_losses, encode, references
from train_reading import export_extended
from voice_presets import resolve

HERE = Path(__file__).resolve().parent
PARENT = "ee3f68cf851a382570653373b8a3795090e3e7ca52eae678a554a3715aeec0f1"
TOKENIZER = "f39b9e82d9b3e94b57a4ebaf8c08dcec78757e3f2f8931ace22a2e6042d06667"
SEED = 20261219
TEMPLATES = ("{}の話です。", "これは{}です。", "{}にします。", "名前は{}です。")
# Some suffixes such as モデルです form a single token. These contexts keep
# the technical term and its surrounding text aligned with the teacher.
TERM_TEMPLATES = ("{}の話です。", "次は{}。", "{}を選びます。", "次に{}を使います。")


def vocabulary(data, names, symbols, *, offset=0):
    """Allocate a private token per kana subword position. Keep all original IDs."""
    if data["model"]["type"] != "Unigram":
        raise ValueError("Expected a Unigram tokenizer")
    tokenizer = Tokenizer.from_str(json.dumps(data, ensure_ascii=False))
    vocab = data["model"]["vocab"]
    start = len(vocab)
    aliases, positions, source, target = {}, {}, [], []
    for word, kana in [*names.items(), *symbols.items()]:
        if kana in aliases:
            continue
        guide = tokenizer.encode(kana, add_special_tokens=False)
        raw = tokenizer.encode(word, add_special_tokens=False).ids
        if "".join(guide.tokens) != kana or not raw:
            raise ValueError(f"Unexpected tokenization of {word}")
        positions[kana] = list(range(len(vocab), len(vocab) + len(guide.ids)))
        pieces = []
        for i, (part, token) in enumerate(zip(guide.tokens, guide.ids, strict=True)):
            # Keep the character count used by the duration predictor. Markers
            # are internal to this checkpoint, never added to the public text.
            marker = chr(0xE100 + offset + len(target))
            if ord(marker) > 0xE5FF or tokenizer.token_to_id(marker) is not None:
                raise ValueError("Private token range unavailable")
            piece = marker * len(part)
            pieces.append(piece)
            vocab.append([piece, -9.0])
            source.append(raw[i * len(raw) // len(guide.ids)])
            target.append(token)
        aliases[kana] = "".join(pieces)
    after = Tokenizer.from_str(json.dumps(data, ensure_ascii=False))
    for kana, alias in aliases.items():
        if after.encode(alias, add_special_tokens=False).ids != positions[kana]:
            raise ValueError(f"Unexpected reading IDs for {kana}")
    maps = {k: {word: aliases[r] for word, r in table.items()}
            for k, table in (("names", names), ("symbols", symbols))}
    return start, source, target, aliases, positions, maps


def extend_vocabulary(checkpoint, data, stage):
    """Add a corpus without re-optimizing previously trained rows."""
    prior = json.loads((checkpoint / "provenance.json").read_text(encoding="utf-8"))
    mapping = checkpoint / "readings.json"
    previous_stage = {"phrases": "names", "terms": "phrases"}[stage]
    if ((stage == "phrases" and prior["parent"] != PARENT)
            or (stage == "terms" and prior.get("phrase_corpus") != tr.digest(PHRASES))
            or prior["sha256"] != tr.digest(checkpoint / "model.safetensors")
            or prior["tokenizer"] != tr.digest(checkpoint / "tokenizer/tokenizer.json")
            or prior["maps"] != tr.digest(mapping) or prior["element_corpus"] != tr.digest(ELEMENTS)
            or prior["name_corpus"] != tr.digest(NAMES)):
        raise ValueError("Expected a matching reading19b name run")
    previous = json.loads(mapping.read_text(encoding="utf-8"))
    words, symbols = readings(previous_stage)
    if previous["names"].keys() != words.keys() or previous["symbols"].keys() != symbols.keys():
        raise ValueError("Unexpected parent reading map")
    new = {k: v for k, v in readings(stage)[0].items() if k not in words}
    used = set("".join(piece for table in previous.values() for piece in table.values()))
    start, source, target, aliases, positions, maps = vocabulary(data, new, {}, offset=len(used))
    if start != prior["start"] + prior["rows"] or not target:
        raise ValueError("Expected a non-empty phrase extension")
    previous["names"].update(maps["names"])
    return prior["sha256"], (start, source, target, aliases, positions, previous)


def batches(tok, aliases, positions, start, target, templates):
    items = [(kana, voice, template.format(alias), template.format(kana))
             for kana, alias in aliases.items() for template in templates for voice in range(len(VOICES))]
    raw = encode(tok, [r[2] for r in items])
    guide = encode(tok, [r[3] for r in items])
    for r, x, y in zip(items, raw[0].tolist(), guide[0].tolist(), strict=True):
        if ([t for t in x if t >= start] != positions[r[0]]
                or [target[t - start] if t >= start else t for t in x] != y):
            raise ValueError(f"Unaligned training phrase {r[3]}")
    return items, raw, guide


def fit(embedding, original, teacher, groups, losses, steps):
    """Keep the teacher frozen. Optimize only the positions of one batch of names."""
    scale = teacher.square().mean(1, keepdim=True).sqrt()
    delta = torch.nn.Parameter(torch.zeros_like(original))
    first = embedding.num_embeddings - len(delta)

    def override(_module, inputs, output):
        index = (inputs[0] - first + 1).clamp_min(0)
        return output + torch.nn.functional.pad(delta * scale, (0, 0, 1, 0))[index]

    handle = embedding.register_forward_hook(override)
    history = []
    try:
        for batch, (positions, examples) in enumerate(groups):
            optimizer = torch.optim.AdamW([delta], lr=.035, weight_decay=0.)
            for step in range(steps):
                idx = examples[:, step % examples.size(1)]
                optimizer.param_groups[0]["lr"] = .035 * (.08 + .92 * math.cos(.5 * math.pi * step / steps) ** 2)
                optimizer.zero_grad(set_to_none=True)
                speech, duration = losses(idx)
                distance = ((original[positions] - teacher[positions]) / scale[positions] + delta[positions]).square().mean()
                loss = speech + .25 * duration + distance
                loss.backward()
                if not (delta.grad[positions].abs().amax(1) > 0).all():
                    raise ValueError("A reading did not receive a gradient")
                torch.nn.utils.clip_grad_norm_([delta], .5, error_if_nonfinite=True)
                optimizer.step()
                if step in (0, steps - 1):
                    result = dict(batch=batch, step=step + 1, speech=speech.item(),
                                  duration=duration.item(), distance=distance.item())
                    print(result, flush=True)
                    history.append(result)
    finally:
        handle.remove()
    updated = (original + delta * scale).detach()
    if not torch.isfinite(updated).all() or not (updated != original).any(1).all():
        raise ValueError("Invalid or unchanged reading embeddings")
    return updated.cpu().contiguous(), history


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("checkpoint", "references", "noise", "out"):
        parser.add_argument("--" + key, type=Path, required=True)
    parser.add_argument("--steps", type=int, default=40)
    parser.add_argument("--extend", choices=("phrases", "terms"), help="Append the next corpus to a previous run")
    args = parser.parse_args()
    templates = TERM_TEMPLATES if args.extend == "terms" else TEMPLATES
    path = args.checkpoint / "tokenizer/tokenizer.json"
    if (args.steps < len(templates) * len(VOICES) or args.out.exists()
            or HERE.parents[2] in args.out.resolve().parents):
        parser.error("Use at least one training cycle and a new directory outside the repository")
    if tr.digest(args.noise) != NOISE:
        parser.error("Expected 128 frames of native seed-42 noise")
    torch.set_num_threads(4)
    torch.manual_seed(SEED)
    data = json.loads(path.read_text(encoding="utf-8"))
    if args.extend:
        parent, extension = extend_vocabulary(args.checkpoint, data, args.extend)
    else:
        if tr.digest(args.checkpoint / "model.safetensors") != PARENT or tr.digest(path) != TOKENIZER:
            parser.error("Expected reading19b")
        parent, extension = PARENT, vocabulary(data, *readings("names"))
    start, source, target, aliases, positions, maps = extension
    print("Readings", len(aliases), "new rows", len(target), flush=True)
    voices = [resolve(args.references, v) for v in VOICES]
    refs = references(voices)
    model, _ = tr.load_model(args.checkpoint)
    args.out.mkdir(parents=True, exist_ok=False)
    # Use the stock wrapper's BOS, padding and batching on the expanded vocabulary.
    with tempfile.TemporaryDirectory(dir=args.out) as directory:
        staging = Path(directory)
        shutil.copyfile(path.with_name("tokenizer_config.json"), staging / "tokenizer_config.json")
        (staging / "tokenizer.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tok = PretrainedTextTokenizer.from_pretrained(str(staging), local_files_only=True)
    items, raw, guide = batches(tok, aliases, positions, start, target, templates)
    embedding = model.get_submodule(KEY.removesuffix(".weight"))
    if embedding.num_embeddings != start or embedding.weight.requires_grad:
        raise ValueError("Incompatible parent vocabulary")
    teacher = embedding.weight[target].clone()
    initial = torch.lerp(embedding.weight[source], teacher, .80)
    embedding.weight = torch.nn.Parameter(torch.cat((embedding.weight, initial)), requires_grad=False)
    embedding.num_embeddings += len(target)
    noise = torch.from_numpy(np.fromfile(args.noise, dtype="<f4").reshape(128, 32))
    losses = distillation_losses(model, tok, refs, voices, items, noise, raw, guide)
    examples = torch.arange(len(items)).view(len(aliases), -1)
    groups = []
    for offset in range(0, len(aliases), BATCH):
        kana = list(aliases)[offset:offset + BATCH]
        indices = [i - start for word in kana for i in positions[word]]
        groups.append((torch.tensor(indices, device="cuda"), examples[offset:offset + BATCH].cuda()))
    rows, history = fit(embedding, initial, teacher, groups, losses, args.steps)
    patch = args.out / "name-rows.safetensors"
    save_file({KEY: rows}, patch, metadata={"parent": parent, "method": "append"})
    exported = export_extended(args.checkpoint, args.out, data, rows.numpy())
    tr.write_json(args.out / "readings.json", maps)
    tr.write_json(args.out / "provenance.json", {
        "parent": parent, "parent_name": args.checkpoint.name if args.extend else "reading19b",
        "start": start, "rows": len(rows), "seed": SEED,
        "stage": args.extend or "names", "templates": templates,
        "phrase_corpus": tr.digest(PHRASES) if args.extend else None,
        "term_corpus": tr.digest(TERMS) if args.extend == "terms" else None,
        "name_corpus": tr.digest(NAMES), "element_corpus": tr.digest(ELEMENTS), "steps": args.steps,
        "voices": VOICES, "noise": NOISE, "examples": len(items), "history": history,
        "trainer": tr.digest(Path(__file__)), "rowsha": tr.digest(patch),
        "maps": tr.digest(args.out / "readings.json"), **exported,
    })


if __name__ == "__main__":
    main()
