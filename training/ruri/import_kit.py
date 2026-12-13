"""Import the user-provided kit into external training storage, without executing it."""

import argparse
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import stat
from zipfile import ZipFile

EXPECTED_SHA256 = "2f5cca6063d51dcc2c8c0acecb4ea7f07b86435543d798d91579b94ca8f431b0"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    digest = hashlib.sha256(args.archive.read_bytes()).hexdigest()
    if digest != EXPECTED_SHA256:
        raise ValueError("This importer expects the reviewed ruri_finetune_kit.zip (SHA-256 mismatch)")
    root = Path(os.environ["RURI_TRAIN_ROOT"])
    received = root / "received"
    files = {}
    with ZipFile(args.archive) as archive:
        members = archive.infolist()
        if sum(member.file_size for member in members) > 32 * 1024 * 1024:
            raise ValueError("Unexpected archive size")
        for member in members:
            path = PurePosixPath(member.filename)
            if (path.is_absolute() or ".." in path.parts or not path.parts
                    or path.parts[0] != "ruri_finetune_kit"
                    or stat.S_ISLNK(member.external_attr >> 16)):
                raise ValueError(f"Invalid archive entry: {member.filename}")
            target = received.joinpath(*path.parts).resolve()
            if not target.is_relative_to(received.resolve()):
                raise ValueError("Archive destination escapes received directory")
            if member.is_dir():
                continue
            content = archive.read(member)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            files[member.filename] = hashlib.sha256(content).hexdigest()
    report = root / "reports" / "kit-manifest.json"
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text(json.dumps({"archive_sha256": digest, "sha256": files}, indent=2) + "\n")
    print(f"Kit imported: {received / 'ruri_finetune_kit'}")
    print(f"Manifest: {report}")


if __name__ == "__main__":
    main()
