"""Use the locally staged Yakimask/kikimimi-hiragana-9m-v2 release (CC BY 4.0)."""
import hashlib
import sys


# Revision 8d3a562d7ae2fa637e3e133271a1afa950f94fab. The timing code relies on
# this particular front end, its stride, and the private Stream._sub interface.
FILES = {
    "hira.py": "9d30f49d7d1bc0d3f389ee16407f839642689d5dded4e234df7426237bdf5476",
    "model.py": "1356a0adae1d79e824c099e8eedcf92a4fb6b78193c7f0350b3cedba193df250",
    "stream_cache.py": "804395cdd4a0aa92c3ad884a44142ad1d5b8f947632c553e8cd8153a12788c17",
    "transcribe.py": "9c8561d790f24c9838dceb709700e3ab6259365d933d28ab869075e534cc1d3f",
    "model.safetensors": "f9b176a9229fdbe3b2b248b2cee932f1803d110ac536ae0878323bb75e64cea8",
}


def checksum(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def load_release(root):
    folder = root.resolve() / "upstream"
    for name, expected in FILES.items():
        if checksum(folder / name) != expected:
            raise ValueError(f"Unexpected Kikimimi version for {name}")
    sys.path.insert(0, str(folder))
    from transcribe import load_model
    import torch

    return load_model(torch.device("cpu")).float().eval()
