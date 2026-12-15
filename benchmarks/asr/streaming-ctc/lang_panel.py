"""Stage paired Japanese and Mandarin controls, with no final test examples."""
import argparse
import hashlib
import json
from pathlib import Path

import numpy as np

from fleurs_data import CMN_HASHES, HASHES, recordings, references
from qwen_panel import VAD_SHA, prefix, trigger


def main():
    import onnxruntime as ort

    p = argparse.ArgumentParser(description=__doc__)
    for name in ("ja", "cmn", "vad", "out"):
        p.add_argument(name, type=Path)
    args = p.parse_args()
    args.out.mkdir()
    vad = args.vad / "silero.onnx"
    if hashlib.sha256(vad.read_bytes()).hexdigest() != VAD_SHA:
        raise ValueError("Expected Silero v6.2")
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = opts.inter_op_num_threads = 1
    session = ort.InferenceSession(str(vad), opts, providers=["CPUExecutionProvider"])
    seen = set()
    for split, count in [("dev", 266), ("train", 512)]:
        for lang, root, hashes in [("ja", args.ja, HASHES), ("cmn", args.cmn, CMN_HASHES)]:
            refs = references(root, split, hashes=hashes)
            if split == "dev":
                seen.update(refs.values())
            expected = json.loads((args.vad / f"{split}-vad.json").read_text())
            triggers = {r["name"]: r["trigger"] for r in expected}
            data, names = [], []
            for key, pcm in recordings(root, split, normalize_peak=False, hashes=hashes):
                if split == "train" and refs[key] in seen:
                    continue
                end = triggers[key] if lang == "ja" else trigger(session, pcm)
                if end is None or end + 640 * 16 > len(pcm):
                    continue
                names.append(key)
                data.append(prefix(pcm, end, 640))
                if len(data) == count:
                    break
            if len(set(names)) != count:
                raise ValueError((split, lang, len(names)))
            np.savez(args.out / f"{split}-{lang}.npz", keys=names, audio=np.stack(data))
            print(split, lang, len(names), flush=True)


if __name__ == "__main__":
    main()
