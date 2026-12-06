#!/usr/bin/env python3
"""Verify previously acquired assets and prepare the demand-only video runtime. No inference."""
import argparse
import hashlib
import json
import os
import shutil
from pathlib import Path


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def prepare(config_path, source, destination, artifact_root):
    config = json.loads(config_path.read_text())
    if str(destination / "sd-cli") != config["engine"]:
        raise ValueError("destination must match pinned video configuration")
    if sha256(source) != config["engineSha256"]:
        raise ValueError("video engine hash mismatch")
    for asset in config["assets"].values():
        path = Path(asset["path"])
        if path.stat().st_size != asset["bytes"] or sha256(path) != asset["sha256"]:
            raise ValueError("video asset verification failed")
    destination.mkdir(parents=True, exist_ok=True)
    target = destination / "sd-cli"
    if target.exists() and sha256(target) != config["engineSha256"]:
        raise ValueError("refusing to replace a different engine")
    if not target.exists():
        temporary = destination / "sd-cli.prepare"
        with temporary.open("xb") as out, source.open("rb") as data:
            shutil.copyfileobj(data, out); out.flush(); os.fsync(out.fileno())
        temporary.chmod(0o755); temporary.rename(target)
    for name in ("jobs", "work"):
        (artifact_root / name).mkdir(parents=True, exist_ok=True, mode=0o700)
    (destination / "verified-assets.json").write_text(json.dumps(config, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=Path(__file__).resolve().parents[3] / "config/local-node/video-model.json")
    parser.add_argument("--engine-source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, default=Path("/srv/ai/apps/hyperflow-h3-runtime"))
    parser.add_argument("--artifact-root", type=Path, default=Path("/srv/ai/data/generated/videos"))
    args = parser.parse_args()
    prepare(args.config, args.engine_source, args.destination, args.artifact_root)
    print("Video assets verified and storage prepared; no model was started.")
