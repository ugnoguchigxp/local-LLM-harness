"""Check panel predictions with 40 ms Live.push, alternating the run order by clip."""
import argparse
import copy
import json
from pathlib import Path
from time import perf_counter
import time

from safetensors.torch import load_file
import torch
from torch import nn

from prepare import miyabi, waveform
from replay import early_stream_class, load_run
from skip_trial import skips


def gated_class(stream, gate, threshold, force_blank):
    class Part(nn.Module):
        def __init__(self, blocks):
            super().__init__()
            self.blocks, self.head = blocks, nn.Identity()

    class GatedStream(early_stream_class(stream)):
        def __init__(self, model):
            self.front = stream(Part(model.blocks[:-2]))
            self.back = stream(Part(model.blocks[-2:]))
            super().__init__(model)

        def reset(self):
            super().reset()
            self.front.reset()
            self.back.reset()
            self.history = torch.zeros(1, 2)

        def _enc(self, x):
            hidden = self.front._enc(x)
            probs = torch.cat([self.history, gate(hidden).softmax(-1)[..., 0]], dim=1)
            self.history = probs[:, -2:]
            skip = skips(probs, threshold)[0, 2:]
            self.pos += x.size(1)
            if (~skip).any():
                hidden[:, ~skip] = self.back._enc(hidden[:, ~skip])
            logits = self.m.head(hidden)
            if force_blank:
                logits[:, skip, 1:] = -torch.inf
            return logits

    return GatedStream


def measure(model, stream, pcm, onset, paced, chunk_ms=40):
    from stream_cache import Live
    live = Live(model)
    live.s = stream(model)
    first, text = None, ""
    chunks = pcm.split(16 * chunk_ms)
    if chunk_ms == 20 and len(chunks) % 2:
        raise ValueError("Use complete 40 ms blocks in paired replay")
    start = perf_counter()
    for index, piece in enumerate(chunks, 1):
        if paced and first is None:
            time.sleep(max(0, start + chunk_ms * index / 1000 - perf_counter()))
        if first is None:
            before_call = perf_counter()
        if chunk_ms == 20 and index % 2:
            done, now = "", live.s.preview(piece)
        else:
            # Live owns the full 40 ms energy window for segmentation.
            block = piece if chunk_ms == 40 else pcm[(index - 2) * 320:index * 320]
            done, now = live.push(block)
        text += done
        if first is None and (text or now):
            returned = perf_counter()
            first = dict(char=(text or now)[0], need=index * chunk_ms - onset,
                         call_ms=(returned - before_call) * 1000,
                         ttft=(returned - start) * 1000 - onset if paced else None)
    text += live.flush()
    elapsed = (perf_counter() - start) * 1000
    return dict(text=text, first=first, process_ms=None if paced else elapsed)


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("runs", nargs="+")
    p.add_argument("--paced", action="store_true")
    p.add_argument("--experiments", type=Path, default=Path("/srv/ai/experiments"))
    args = p.parse_args()
    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    configs = {}
    refs = {}
    for run in args.runs:
        special = run.startswith(("skip", "blank"))
        name = "ctc-" + run.split("-")[1] if special else run
        model = load_run(args.root, args.root / name if name != "base" else None)
        from stream_cache import Stream
        stream = early_stream_class(Stream)
        if special:
            mode, seed = run.split("-")
            gate = copy.deepcopy(model.head)
            gate.load_state_dict(load_file(args.root / f"gate-{seed}.safetensors"))
            blank = mode.startswith("blank")
            stream = gated_class(Stream, gate, float(mode[5 if blank else 4:]), blank)
        configs[run] = (model, stream)
        refs[run] = json.loads((args.root / f"{run}.results.json").read_text())["predictions"]
    clips = [("miyabi-" + key, *waveform(*audio)) for _, key, _, _, audio in miyabi(args.experiments)]
    for config in configs.values():
        for _, pcm, onset in clips[:3]:
            measure(*config, pcm, onset, False)
    with args.out.open("x") as output:
        for i, (name, pcm, onset) in enumerate(clips):
            j = i % len(args.runs)
            for run in args.runs[j:] + args.runs[:j]:
                record = measure(*configs[run], pcm, onset, args.paced)
                ref = refs[run][name]
                initial = record["first"]
                matches = (record["text"] == ref["text"] and
                           (initial and initial["need"]) == ref["need"] and
                           (initial["char"] if initial else "") == ref["first"])
                print(json.dumps(dict(run=run, name=name, matches=matches, **record),
                                 ensure_ascii=False), file=output, flush=True)


if __name__ == "__main__":
    main()
