"""Paired CPU INT8 experiment with the same CTC weights and 20 ms stream."""
import argparse
import io
import json
from pathlib import Path

import torch
from torch import nn

from live100 import measure
from phase20 import preview_class
from prepare import fleurs, miyabi, synthetic, waveform
from replay import load_run
from score import distance, summary


VARIANTS = ("fp32", "linear", "ffn")


def convert(model, variant):
    if variant == "fp32":
        return model
    names = {name for name, m in model.named_modules() if isinstance(m, nn.Linear)
             and (variant == "linear" or ".ff1." in name or ".ff2." in name)}
    net = torch.ao.quantization.quantize_dynamic(model, names, dtype=torch.qint8)
    converted = {k for k, m in net.named_modules() if isinstance(m, torch.ao.nn.quantized.dynamic.Linear)}
    if not names or names != converted:
        raise ValueError("Unexpected set of quantized layers")
    return net


def model_size(model):
    buf = io.BytesIO()
    torch.save(model.state_dict(), buf)
    layers = [m for m in model.modules() if isinstance(m, torch.ao.nn.quantized.dynamic.Linear)]
    return dict(state_bytes=buf.tell(), layers=len(layers), int8_weights=sum(m.weight().numel() for m in layers))


def read_results(files, expected, preview=False):
    rows = {}
    for f in files:
        for line in f.read_text().splitlines():
            row = json.loads(line)
            if preview and (row["run"] != "ctc-42" or row["ms"] != 20):
                raise ValueError("Expected CTC-42, 20 ms replay")
            key = (row.get("variant", "fp32"), row.get("repeat", 0), row["name"])
            if key in rows:
                raise ValueError(f"Duplicate result {key}")
            rows[key] = row
    if set(rows) != expected:
        raise ValueError("Unexpected evaluation split or missing repetitions")
    return rows


def summarize(root, folder):
    """Use 498 paired predictions for quality and the single-core runs for timing."""
    rows = json.loads((root / "windows.json").read_text())
    names = {r["name"] for r in rows}
    panel = [r["name"] for r in rows if r["panel"] == "miyabi"]
    full = read_results(root.glob("preview-*.jsonl"), {("fp32", 0, n) for n in names}, preview=True)
    full.update(read_results(folder.glob("part-*.jsonl"), {(v, 0, n) for v in VARIANTS[1:] for n in names}))
    paced = read_results([folder / "paced.jsonl"], {(v, 0, n) for v in VARIANTS for n in panel})
    fast = read_results([folder / "fast.jsonl"], {(v, i, n) for v in VARIANTS for i in range(3) for n in panel})
    result = json.loads((folder / "model-sizes.json").read_text())
    for variant in VARIANTS:
        info = result[variant]
        for split in ("train", "held", "miyabi", "fleurs"):
            pairs = [(r["ref"], full[variant, 0, r["name"]], full["fp32", 0, r["name"]])
                     for r in rows if r["panel"] == split]
            errors = sum(distance(ref, p["text"]) for ref, p, _ in pairs)
            chars = sum(len(ref) for ref, _, _ in pairs)
            info[split] = dict(n=len(pairs), errors=errors, chars=chars, cer_pct=100 * errors / chars,
                               exact=sum(p["text"] == ref for ref, p, _ in pairs),
                               correct_first=sum(bool(p["first"]) and p["first"]["char"] == ref[0]
                                                 for ref, p, _ in pairs),
                               changed=sum(p["text"] != q["text"] for _, p, q in pairs))
        for n in panel:
            for record in [paced[variant, 0, n], *(fast[variant, i, n] for i in range(3))]:
                base = full[variant, 0, n]
                if (record["text"] != base["text"] or any(record["first"][k] != base["first"][k]
                                                          for k in ("char", "need"))):
                    raise ValueError(f"Inconsistent prediction for {variant}, {n}")
        firsts = [paced[variant, 0, n]["first"] for n in panel]
        info["timing"] = {k: summary([f[k] for f in firsts]) for k in ("ttft", "need", "call_ms")}
        info["paired_ms"] = summary([paced[variant, 0, n]["first"]["ttft"] - paced["fp32", 0, n]["first"]["ttft"]
                                     for n in panel])
        info["changed_need"] = sum(paced[variant, 0, n]["first"]["need"] != paced["fp32", 0, n]["first"]["need"]
                                   for n in panel)
        info["total_ms"] = [sum(fast[variant, i, n]["process_ms"] for n in panel) for i in range(3)]
    return result


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path, help="the previous 100-example trial")
    p.add_argument("out", type=Path)
    p.add_argument("--panel", action="store_true", help="score all clips without pacing")
    p.add_argument("--shards", type=int, default=1)
    p.add_argument("--shard", type=int, default=0)
    p.add_argument("--experiments", type=Path, default=Path("/srv/ai/experiments"))
    p.add_argument("--variants", choices=VARIANTS, nargs="+", default=VARIANTS)
    p.add_argument("--report", action="store_true", help="read the three measurements from the output folder")
    p.add_argument("--repeat", type=int, default=1)
    p.add_argument("--fast", action="store_true", help="measure processing speed without input waiting")
    args = p.parse_args()
    if args.report:
        print(json.dumps(summarize(args.root, args.out), indent=2))
        return
    if not 0 <= args.shard < args.shards or args.repeat < 1:
        p.error("Invalid shard or repeat count")
    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    torch.backends.quantized.engine = "x86"
    model = load_run(args.root, args.root / "ctc-42")
    from stream_cache import Stream
    stream = preview_class(Stream)
    nets = {name: convert(model, name) for name in args.variants}
    if not args.panel:
        print(json.dumps({name: model_size(net) for name, net in nets.items()}), flush=True)
    rows = json.loads((args.root / "windows.json").read_text())
    names = sorted(r["name"] for r in rows if args.panel or r["panel"] == "miyabi")
    chosen = set(names[args.shard::args.shards])
    sources = [synthetic(args.experiments), fleurs(args.root)] if args.panel else [miyabi(args.experiments)]
    clips = [(f"{split}-{key}", *waveform(*audio)) for source in sources
             for split, key, _, _, audio in source if f"{split}-{key}" in chosen]
    if len(chosen) != len(clips):
        raise ValueError("Missing clips")
    paced = not (args.fast or args.panel)
    for net in nets.values():
        for _, pcm, onset in clips[:3]:
            measure(net, stream, pcm, onset, False, 20)
    with args.out.open("x") as f:
        for repeat in range(args.repeat):
            for i, (key, pcm, onset) in enumerate(clips):
                j = (i + repeat) % len(args.variants)
                for variant in args.variants[j:] + args.variants[:j]:
                    result = measure(nets[variant], stream, pcm, onset, paced, 20)
                    print(json.dumps(dict(name=key, variant=variant, repeat=repeat, **result),
                                     ensure_ascii=False), file=f, flush=True)


if __name__ == "__main__":
    main()
