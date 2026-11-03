"""Download only the pinned reranker/tokenizer, keeping all artifacts external."""

import hashlib
import json
import os
from pathlib import Path

from huggingface_hub import snapshot_download


def main():
    config = json.loads(Path(__file__).with_name("model.json").read_text())
    root = Path(os.environ["RURI_TRAIN_ROOT"])
    destination = root / "models" / f"{config['model_id'].split('/')[-1]}-{config['revision']}"
    snapshot_download(
        repo_id=config["model_id"],
        revision=config["revision"],
        local_dir=destination,
        allow_patterns=[
            "*.json", "*.safetensors", "tokenizer.model", "README.md",
            "1_Pooling/config.json",
        ],
        ignore_patterns=["results/*", "results-len512/*"],
    )
    files = {}
    for path in sorted(destination.rglob("*")):
        if path.is_file() and ".cache" not in path.relative_to(destination).parts:
            with path.open("rb") as handle:
                files[str(path.relative_to(destination))] = hashlib.file_digest(handle, "sha256").hexdigest()
    report = root / "reports" / "model-manifest.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({**config, "path": str(destination), "sha256": files}, indent=2) + "\n")
    print(f"Pinned model ready: {destination}")
    print(f"SHA-256 manifest: {report}")


if __name__ == "__main__":
    main()
