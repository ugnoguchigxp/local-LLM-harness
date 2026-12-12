"""Run upstream MF training with the released MF DiT as student initialization.

The adapted RF remains the frozen teacher; its condition encoders and duration
predictor remain in the student. Only the student DiT/interval embedding starts
from the existing MF model. This reduces the cost of learning few-step sampling
again during a one-day experiment. It is an experimental recipe, not upstream's
RF-initialized recipe.
"""
from __future__ import annotations

import argparse
import runpy
import sys
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--warm-start", type=Path, required=True)
    args, training_args = parser.parse_known_args()
    sys.path.insert(0, str(args.source))
    from safetensors.torch import load_file
    from irodori_tts.model import TextToLatentRFDiT
    original = TextToLatentRFDiT.enable_meanflow_parameterization
    applied = False

    def enable(model):
        nonlocal applied
        original(model)
        if applied:
            raise RuntimeError("unexpected second warm-start application")
        weights = load_file(str(args.warm_start), device="cpu")
        target = model.state_dict()
        selected = {key: value for key, value in weights.items()
                    if key.startswith(("blocks.", "cond_module.", "delta_cond_module.", "in_proj.", "out_proj."))}
        if not any(key.startswith("delta_cond_module.") for key in selected):
            raise RuntimeError("warm-start checkpoint is not MeanFlow")
        for key, value in selected.items():
            if key not in target or target[key].shape != value.shape:
                raise RuntimeError(f"incompatible MF warm-start tensor: {key}")
        model.load_state_dict(selected, strict=False)
        applied = True
        print(f"EXPERIMENTAL_MF_WARM_START {args.warm_start} tensors={len(selected)}", flush=True)

    TextToLatentRFDiT.enable_meanflow_parameterization = enable
    sys.argv = [str(args.source / "train.py"), *training_args]
    runpy.run_path(str(args.source / "train.py"), run_name="__main__")


if __name__ == "__main__":
    main()
