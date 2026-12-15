"""Final kana after Live segmentation. A single push per clip is for accuracy only."""
import argparse
import json
from pathlib import Path

import torch

from prepare import fleurs, miyabi, waveform
from replay import load_run


@torch.inference_mode()
def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("runs", nargs="+", help="base or names of trial directories under root")
    p.add_argument("--experiments", type=Path, default=Path("/srv/ai/experiments"))
    args = p.parse_args()
    torch.set_num_threads(1)
    torch.set_num_interop_threads(1)
    clips = {f"{split}-{key}": waveform(*audio)[0]
             for dataset in (miyabi(args.experiments), fleurs(args.root))
             for split, key, _, _, audio in dataset}
    for run in args.runs:
        model = load_run(args.root, None if run == "base" else args.root / run)
        from stream_cache import Live

        texts = {}
        for name, pcm in clips.items():
            live = Live(model)
            # Live.push still decides pauses and 8 s cuts at 640-sample boundaries.
            done, _ = live.push(pcm)
            texts[name] = done + live.flush()
        with (args.root / f"{run}-segmented.json").open("x") as log:
            json.dump(texts, log, ensure_ascii=False)
        print(run, len(texts), flush=True)


if __name__ == "__main__":
    main()
