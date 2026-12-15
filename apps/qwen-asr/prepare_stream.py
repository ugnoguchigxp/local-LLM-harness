"""Extract the verified Japanese proposal table outside the source tree."""
import argparse
from collections import Counter, defaultdict
import hashlib
import json
from pathlib import Path
from transformers import AutoTokenizer

# FLEURS ja_jp, revision 70bb2e84b976b7e960aa89f1c648e09c59f894dd (CC BY 4.0).
TRAIN = "64b0bd4b0d68248cce67bebc82f7fece152e2bec"
SILERO = "1a153a22f4509e292a94e67d6f9b85e8deb25b4988682b7e174c65279d8788e3"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for k in ("model", "train", "silero", "out"):
        parser.add_argument(k, type=Path)
    a = parser.parse_args()
    raw = a.train.read_bytes()
    vad = a.silero.read_bytes()
    if (hashlib.sha1(f"blob {len(raw)}\0".encode()+raw).hexdigest() != TRAIN
            or hashlib.sha256(vad).hexdigest() != SILERO):
        raise ValueError("Expected the pinned training metadata and Silero VAD")
    tokenizer = AutoTokenizer.from_pretrained(a.model, local_files_only=True)
    counts = defaultdict(Counter)
    for text in sorted({line.split("\t")[2] for line in raw.decode().splitlines()}):
        ids = tokenizer.encode(text, add_special_tokens=False)
        for i, token in enumerate(ids):
            for k in range(1, min(4, i)+1):
                counts[tuple(ids[i-k:i])][token] += 1
    proposals = []
    for context, c in counts.items():
        token, n = c.most_common(1)[0]
        if n >= 2 and n >= .35*sum(c.values()):
            proposals.append([*context, token])
    a.out.mkdir(mode=0o700)
    (a.out/"suggestions.json").write_text(json.dumps(proposals))
    (a.out/"silero.onnx").write_bytes(vad)
    print(len(proposals), "verified training-text continuations")


if __name__ == "__main__":
    main()
