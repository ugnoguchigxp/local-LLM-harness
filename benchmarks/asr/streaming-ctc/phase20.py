"""Test an early partial on the first 20 ms of each 40 ms Live energy window."""
import argparse
import json
from pathlib import Path

import torch

from live100 import measure
from prepare import fleurs, miyabi, synthetic, waveform
from replay import early_stream_class, load_run


def preview_class(stream):
    class Preview(early_stream_class(stream)):
        def reset(self):
            super().reset()
            self.pending = False

        def preview(self, first_half):
            if self.pending or len(first_half) != 320:
                raise ValueError("Expected first half of a fresh 40 ms block")
            self.pending = True
            return super().feed(first_half)

        def feed(self, chunk=None, end=False):
            # Live now submits the whole window. Never encode samples twice.
            if self.pending:
                if chunk is None or len(chunk) != 640:
                    raise ValueError("Expected completion of the 40 ms energy window")
                chunk = chunk[320:]
                self.pending = False
            return super().feed(chunk, end)

    return Preview


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--run", default="ctc-42")
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--paired", action="store_true", help="real-time comparison on the Miyabi panel")
    mode.add_argument("--control", action="store_true", help="verify the full panel with 40 ms pushes")
    p.add_argument("--shard", type=int, default=0)
    p.add_argument("--shards", type=int, default=1)
    p.add_argument("--experiments", type=Path, default=Path("/srv/ai/experiments"))
    args = p.parse_args()
    if not 0 <= args.shard < args.shards:
        p.error("Invalid shard")
    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    model = load_run(args.root, args.root / args.run if args.run != "base" else None)
    from stream_cache import Stream
    streams = {20: preview_class(Stream), 40: early_stream_class(Stream)}
    refs = json.loads((args.root / f"{args.run}.results.json").read_text())["predictions"]
    datasets = [miyabi(args.experiments)] if args.paired else [synthetic(args.experiments), fleurs(args.root)]
    chosen = set(sorted(refs)[args.shard::args.shards])
    clips = [(f"{split}-{k}", *waveform(*audio)) for data in datasets for split, k, _, _, audio in data
             if f"{split}-{k}" in chosen]
    if not args.paired and len(clips) != len(chosen):
        raise ValueError("Missing audio")
    for ms in streams:
        for _, pcm, onset in clips[:3]:
            measure(model, streams[ms], pcm, onset, False, ms)
    with args.out.open("x") as output:
        for i, (name, pcm, onset) in enumerate(clips):
            modes = (40, 20) if i % 2 else (20, 40)
            for ms in modes if args.paired else (40 if args.control else 20,):
                result = measure(model, streams[ms], pcm, onset, args.paired, ms)
                ref = refs[name]
                first = result["first"]
                delta = first["need"] - ref["need"] if first and ref["need"] is not None else None
                record = dict(name=name, run=args.run, ms=ms, delta=delta,
                              same_first=(first["char"] if first else "") == ref["first"],
                              same_final=result["text"] == ref["text"], **result)
                print(json.dumps(record, ensure_ascii=False), file=output, flush=True)


if __name__ == "__main__":
    main()
