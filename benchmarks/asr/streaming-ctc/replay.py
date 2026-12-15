"""Paired Live.push timing on the saved Miyabi panel or FLEURS dev with 40 ms PCM delivery."""
import argparse
import json
from pathlib import Path
import time

import torch
from safetensors.torch import load_file

from kikimimi import load_release
from prepare import fleurs, miyabi, waveform


def early_stream_class(stream):
    class EarlyStream(stream):
        def _sub(self, end):
            # Two causal kernel-3, stride-2 convolutions use mel[4*t-6 : 4*t+1].
            # Recompute a bounded left context aligned to stride 4. Only new
            # outputs enter the encoder. _mel handles STFT boundaries and flush.
            available = (self.nmel + 3) // 4
            if available <= self.pos:
                return None
            skip = min(2, self.pos)
            lens = torch.tensor([len(self.melq)], device=self.dev)
            z, _ = self.m.sub(self.melq[None], lens)
            self.melq = self.melq[4 * max(0, z.size(1) - 2):]
            return z[:, skip:]

    return EarlyStream


def replay(model, audio, onset, early, paced):
    from stream_cache import Live

    live = Live(model)
    if early:
        live.s = early_stream_class(type(live.s))(model)
    chunks = audio.split(640)
    first = None
    committed = ""
    start = time.perf_counter()
    for i, pcm in enumerate(chunks, 1):
        # Only the first partial result is timed. Drain remaining audio without
        # sleeping to check final text, never include flush as a first partial.
        due = start + i * .04
        if paced and first is None:
            delay = due - time.perf_counter()
            if delay > 0:
                time.sleep(delay)
        before = time.perf_counter()
        done, current = live.push(pcm)
        after = time.perf_counter()
        committed += done
        if first is None and (committed or current):
            first = dict(need=i * 40 - onset, prefix=committed + current,
                         ttft=(after - start) * 1000 - onset if paced else None,
                         call=(after - before) * 1000, late=(before - due) * 1000 if paced else None)
    return dict(first=first, text=committed + live.flush())


def load_run(root, run=None):
    model = load_release(root)
    if run:
        update = load_file(run / "updated.safetensors")
        expected = {k for k, _ in model.named_parameters() if k.startswith(("blocks.10.", "blocks.11.", "head."))}
        if update.keys() != expected:
            raise ValueError("Unexpected fine-tuned layers")
        model.load_state_dict(update, strict=False)
    return model


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--run", type=Path, help="trial.py output directory, otherwise use released weights")
    p.add_argument("--experiments", type=Path, default=Path("/srv/ai/experiments"))
    p.add_argument("--fast", action="store_true", help="verify outputs without wall timing")
    p.add_argument("--fleurs", action="store_true", help="use the Japanese FLEURS development set")
    p.add_argument("--shards", type=int, default=1)
    p.add_argument("--shard", type=int, default=0)
    args = p.parse_args()
    if not 0 <= args.shard < args.shards:
        p.error("shard must be in [0, shards)")
    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    model = load_run(args.root, args.run)
    dataset = fleurs(args.root) if args.fleurs else miyabi(args.experiments)
    clips = [(f"{split}-{key}", *waveform(*audio)) for i, (split, key, _, _, audio) in enumerate(dataset)
             if i % args.shards == args.shard]
    for _, pcm, onset in clips[:3]:
        for early in [False, True]:
            replay(model, pcm, onset, early, False)
    with args.out.open("x") as log:
        for i, (name, pcm, onset) in enumerate(clips):
            # Alternate order on the same CPU to avoid systematically warming one arm.
            pair = dict(name=name, onset=onset)
            for early in (bool(i % 2), not i % 2):
                pair["early" if early else "original"] = replay(model, pcm, onset, early, not args.fast)
            print(json.dumps(pair, ensure_ascii=False), file=log, flush=True)


if __name__ == "__main__":
    main()
