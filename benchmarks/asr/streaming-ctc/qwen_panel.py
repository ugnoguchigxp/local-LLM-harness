"""Stage raw Japanese speech and causal VAD triggers outside the repo."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np

from fleurs_data import recordings


VAD_SHA = "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3"


def trigger(session, pcm):
    # Silero VAD v6.2 at 16 kHz. Use only the previous 64 samples and a
    # 32 ms input block. A detection is available at the END of that block.
    state = np.zeros((2, 1, 128), np.float32)
    context = np.zeros(64, np.float32)
    for end in range(512, len(pcm) + 1, 512):
        block = pcm[end - 512:end]
        x = np.concatenate([context, block])
        prob, state = session.run(None, dict(input=x[None], state=state, sr=np.array(16000, np.int64)))
        if prob.item() >= .5:
            return end
        context = block[-64:]
    return None


def main():
    import onnxruntime as ort

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--split", choices=("dev", "train"), default="dev")
    args = p.parse_args()
    vad = args.out / "silero.onnx"
    if hashlib.sha256(vad.read_bytes()).hexdigest() != VAD_SHA:
        raise ValueError("Expected Silero v6.2")
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    session = ort.InferenceSession(str(vad), opts, providers=["CPUExecutionProvider"])
    rows = []
    for name, pcm in recordings(args.data, args.split, normalize_peak=False):
        end = trigger(session, pcm)
        rows.append(dict(name=name, trigger=end, samples=len(pcm)))
    (args.out / f"{args.split}-vad.json").write_text(json.dumps(rows))
    print(len(rows), sum(r["trigger"] is None for r in rows),
          np.percentile([r["trigger"] / 16 for r in rows if r["trigger"]], [0, 5, 50, 95, 100]))


def panel(data, root, split="dev"):
    rows = json.loads((root / f"{split}-vad.json").read_text())
    for r, (name, pcm) in zip(rows, recordings(data, split, normalize_peak=False), strict=True):
        if name != r["name"] or len(pcm) != r["samples"]:
            raise ValueError(name)
        yield name, pcm, r["trigger"]


def prefix(pcm, end, wait_ms):
    # 256 ms up to and including the VAD trigger. Zero-pad only missing history.
    start, stop = end - 256 * 16, end + wait_ms * 16
    if wait_ms < 0 or end < 0 or stop > len(pcm):
        raise ValueError("Invalid prefix")
    return np.pad(pcm[max(start, 0):stop], (max(-start, 0), 0))


if __name__ == "__main__":
    main()
