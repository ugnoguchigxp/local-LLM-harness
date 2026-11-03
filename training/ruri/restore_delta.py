"""Restore exact full weights from a Ruri XOR delta and its pinned base model."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import struct

import numpy as np
from safetensors import safe_open


def sha256(path):
    with Path(path).open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


def restore(delta_dir, base_dir, output_dir):
    delta_dir, base_dir, output_dir = map(lambda p: Path(p).resolve(), (delta_dir, base_dir, output_dir))
    manifest = json.loads((delta_dir / "delta.json").read_text())
    if manifest["format"] != "ruri-xor-byteplanes-v1":
        raise ValueError("Unsupported delta format")
    weights = base_dir / "model.safetensors"
    if sha256(weights) != manifest["base_sha256"]:
        raise ValueError(f"Base model mismatch: use {manifest['model_id']} revision {manifest['revision']}")
    header_bytes = (delta_dir / "trained-header.bin").read_bytes()
    if sha256(delta_dir / "trained-header.bin") != manifest["header_sha256"]:
        raise ValueError("Header checksum mismatch")
    header_length = struct.unpack("<Q", header_bytes[:8])[0]
    if len(header_bytes) != 8 + header_length:
        raise ValueError("Invalid safetensors header")
    header = json.loads(header_bytes[8:])
    tensors = [(name, info) for name, info in header.items() if name != "__metadata__"]
    tensors.sort(key=lambda item: item[1]["data_offsets"][0])
    if output_dir.exists() and any(output_dir.iterdir()):
        raise ValueError("Choose an empty output directory")
    output_dir.mkdir(parents=True, exist_ok=True)
    temporary = output_dir / "model.safetensors.tmp"
    try:
        with safe_open(weights, framework="numpy") as base, temporary.open("wb") as handle:
            handle.write(header_bytes)
            for name, info in tensors:
                tensor = base.get_tensor(name)
                if info["dtype"] != "F32" or list(tensor.shape) != info["shape"]:
                    raise ValueError(f"Unexpected tensor dtype or shape: {name}")
                start, end = info["data_offsets"]
                if end - start != tensor.nbytes or handle.tell() != len(header_bytes) + start:
                    raise ValueError("Invalid tensor offsets")
                if name in manifest["tensors"]:
                    record = manifest["tensors"][name]
                    relative = Path(record["file"])
                    if relative.is_absolute() or ".." in relative.parts:
                        raise ValueError("Invalid delta member path")
                    path = delta_dir / relative
                    if sha256(path) != record["sha256"] or path.stat().st_size != tensor.nbytes:
                        raise ValueError(f"Delta checksum or size mismatch: {name}")
                    planes = np.frombuffer(path.read_bytes(), dtype=np.uint8).reshape(4, -1)
                    bits = planes.T.copy().view("<u4").reshape(tensor.shape)
                    restored = np.bitwise_xor(tensor.view("<u4"), bits)
                    handle.write(restored.tobytes())
                else:
                    handle.write(tensor.tobytes())
        if sha256(temporary) != manifest["trained_sha256"]:
            raise ValueError("Reconstructed model checksum mismatch")
        for name, expected in manifest["assets"].items():
            if Path(name).name != name or sha256(delta_dir / "assets" / name) != expected:
                raise ValueError("Invalid supporting asset")
            shutil.copy2(delta_dir / "assets" / name, output_dir / name)
        temporary.replace(output_dir / "model.safetensors")
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    print(f"Restored exact checkpoint: {output_dir}")
    print(f"SHA-256: {manifest['trained_sha256']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--delta", type=Path, default=Path(__file__).resolve().parent)
    parser.add_argument("--base", type=Path, required=True, help="Directory containing the pinned original model.safetensors")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    restore(args.delta, args.base, args.out)
