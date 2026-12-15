"""Reuse the prefix shared by the 100-example trials, including Live's segment resets."""
import argparse
import json
from pathlib import Path

from safetensors.torch import load_file, save_file
import torch

from kikimimi import load_release
from prepare import fleurs, synthetic, waveform
from replay import load_run
from round100 import panels
from score import distance, summary
from trial import batch, forward


def segments(model, pcm):
    """Record the released energy-based cuts, including overlaps on 8 s resets."""
    from stream_cache import Live, Stream

    class Trace(Stream):
        def feed(self, chunk=None, end=False):
            return ""

    windows = []

    class Recorder(Live):
        committed = 0

        def record(self, f, kind):
            start = self.committed - self.s.skip
            end = self.committed + len(self.e)
            windows.append(dict(start=start, end=end, skip=self.s.skip, kind=kind,
                                cut=self.s.skip + f, available=windows[-1]["end"] if windows else 0))
            self.committed += f

        def _cut(self, f, refeed):
            self.record(f, "refeed" if refeed else "pause")
            return super()._cut(f, refeed)

    live = Recorder(model)
    live.s = Trace(model)
    live.push(pcm)
    if live.e:
        live.record(len(live.e), "flush")
    if live.committed * 640 != len(pcm):
        raise ValueError("Incomplete PCM coverage")
    return windows


@torch.inference_mode()
def cache(root, experiments):
    model = load_release(root)
    captured = []
    model.blocks[-2].register_forward_pre_hook(lambda _, args: captured.append(args[0]))
    selected = {r["name"]: (key, r) for key, rows in panels(root).items() for r in rows}
    features, records = {}, []
    for dataset in (synthetic(experiments), fleurs(root)):
        for split, key, _, _, audio in dataset:
            name = f"{split}-{key}"
            if name not in selected:
                continue
            group, row = selected.pop(name)
            pcm, onset = waveform(*audio)
            if onset != row["onset"]:
                raise ValueError(name)
            levels = pcm.reshape(-1, 160).square().mean(-1)
            endpoint = int((torch.nonzero(levels >= .0001)[-1].item() + 1) * 10)
            windows = segments(model, pcm)
            for i, w in enumerate(windows):
                w["name"] = f"{name}/{i}"
                piece = pcm[w["start"] * 640:w["end"] * 640]
                model(piece[None], torch.tensor([len(piece)]))
                features[w["name"]] = captured.pop()[0].clone().contiguous()
            records.append(dict(name=name, panel=group, ref=row["ref"], onset=onset, endpoint=endpoint,
                                group=row["group"], windows=windows))
    if selected:
        raise ValueError("Missing audio")
    save_file(features, root / "windows.safetensors")
    (root / "windows.json").write_text(json.dumps(records, ensure_ascii=False))
    print(len(records), len(features))


def events(path, transducer):
    if transducer:
        for t, tokens in enumerate(path):
            for token in tokens:
                yield t, token
    else:
        for t, token in enumerate(path):
            if token and (not t or path[t - 1] != token):
                yield t, token


def readout(row, paths, transducer=False):
    """Collapse CTC before skipping carry. Count 40 ms pushes, not wall time."""
    import hira
    committed, initial, last = [], None, None
    for w in row["windows"]:
        path = paths[w["name"]]
        n = w["end"] - w["start"]
        if len(path) != n + 1:
            raise ValueError("Expected one end-padded frame")
        for t, c in events(path, transducer):
            if t < w["skip"]:
                continue
            # On the push that triggers a refeed only the retained prefix is public.
            discarded = w["kind"] == "refeed" and t >= w["cut"]
            if discarded and t >= n - 1:
                continue
            step = max(w["available"], min(w["end"], w["start"] + t + 1))
            if initial is None and not (t == n and w["kind"] == "flush"):
                initial = (hira.decode([c]), 40 * step - row["onset"])
            if not discarded:
                committed.append(c)
                last = 40 * step - row["endpoint"]
    text = hira.decode(committed)
    return dict(text=text, first=initial[0] if initial else "", need=initial[1] if initial else None,
                last=last, edits=distance(row["ref"], text))


def metrics(rows, predictions):
    pairs = [(r, predictions[r["name"]]) for r in rows]
    chars = sum(len(r["ref"]) for r in rows)
    errors = sum(p["edits"] for _, p in pairs)
    return dict(n=len(pairs), chars=chars, errors=errors, cer=errors / chars,
                exact=sum(p["text"] == r["ref"] for r, p in pairs),
                first=sum(p["first"] == r["ref"][0] for r, p in pairs),
                last=sum(p["text"][-1:] == r["ref"][-1] for r, p in pairs),
                missing=sum(p["need"] is None for _, p in pairs),
                need=summary([p["need"] for _, p in pairs if p["need"] is not None]),
                end=summary([p["last"] for _, p in pairs if p["last"] is not None]))


def report(root, name, records, paths, transducer=False):
    predictions = {r["name"]: readout(r, paths, transducer) for r in records}
    stats = {k: metrics([r for r in records if r["panel"] == k], predictions)
             for k in ("train", "held", "miyabi", "fleurs")}
    print(name, [(s["exact"], s["first"], round(100 * s["cer"], 2)) for s in stats.values()], flush=True)
    (root / f"{name}.results.json").write_text(json.dumps(dict(metrics=stats, predictions=predictions),
                                                         ensure_ascii=False))


@torch.inference_mode()
def evaluate(root, runs):
    records = json.loads((root / "windows.json").read_text())
    features = load_file(root / "windows.safetensors")
    windows = sorted([w for r in records for w in r["windows"]], key=lambda w: w["end"] - w["start"])
    for name in runs:
        model = load_run(root, None if name == "base" else root / name)
        paths = {}
        for start in range(0, len(windows), 16):
            subset = windows[start:start + 16]
            x, sizes, mask = batch(subset, features)
            sequences = forward(model, x, mask).argmax(-1)
            for window, path, size in zip(subset, sequences, sizes):
                paths[window["name"]] = path[:size].tolist()
        report(root, name, records, paths)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("runs", nargs="*")
    p.add_argument("--cache", action="store_true")
    p.add_argument("--experiments", type=Path, default=Path("/srv/ai/experiments"))
    args = p.parse_args()
    torch.set_num_threads(2)
    if args.cache:
        cache(args.root, args.experiments)
    if args.runs:
        evaluate(args.root, args.runs)
