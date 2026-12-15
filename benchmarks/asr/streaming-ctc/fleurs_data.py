"""Pinned FLEURS inputs shared by ASR workers and scoring.

google/fleurs 70bb2e84b976b7e960aa89f1c648e09c59f894dd, data/ja_jp and cmn_hans_cn, CC BY 4.0.
"""
import hashlib
import io
from pathlib import Path
import tarfile

import numpy as np
import soundfile as sf


# Audio LFS SHA-256 and metadata Git blob ID. The final test split stays closed.
HASHES = {
    "dev": ("2547f19203e1272aeba99c2235326fea525d6cfb9348bafbea2c3a7929e8e441",
            "0bba0bbe0a5189b9c6c6db327f380c42f869a727"),
    "train": ("9a67e38bff0077e74dded7c7b735f7958f1d1d2075e330e62f95c9e18deb30a7",
              "64b0bd4b0d68248cce67bebc82f7fece152e2bec"),
}
CMN_HASHES = {
    "dev": ("3bc33212d5974eef7feb04bc4792458d6cd7e14ff10a1a24772f3c45ea87a822",
            "bd100387f1cc9861653500cbfeda3270d0e8dddf"),
    "train": ("812346f79314a46347e1ed481c4948626fa63a6220e511907d1ec5860855df68",
              "bec324393c5018fbb00c48021cb4a4b3f56f0250"),
}


def references(root, split="dev", *, hashes=HASHES):
    expected = hashes[split][1]
    data = (root / f"{split}.tsv").read_bytes()
    if hashlib.sha1(f"blob {len(data)}\0".encode() + data).hexdigest() != expected:
        raise ValueError("Unexpected FLEURS metadata")
    return {r[1]: r[2] for r in (line.split("\t") for line in data.decode().splitlines())}


def recordings(root, split="dev", *, normalize_peak=True, hashes=HASHES):
    """Use raw PCM for streaming. Full-clip trials use a common peak target."""
    expected = hashes[split][0]
    archive = root / f"{split}.tar.gz"
    with archive.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != expected:
            raise ValueError("Unexpected FLEURS archive")
    with tarfile.open(archive) as data:
        for item in data:
            if item.isfile():
                pcm, rate = sf.read(io.BytesIO(data.extractfile(item).read()), dtype="float32")
                if pcm.ndim != 1 or rate != 16000:
                    raise ValueError(item.name)
                if normalize_peak:
                    pcm = pcm * (.8 / max(1e-8, np.abs(pcm).max()))
                yield Path(item.name).name, pcm
