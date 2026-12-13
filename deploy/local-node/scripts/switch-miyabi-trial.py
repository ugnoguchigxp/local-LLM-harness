#!/usr/bin/env python3
"""Temporarily override only voicevox-tts.service; restore never edits its base unit."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import time
import urllib.request

ROOT = Path("/srv/ai/runtimes/miyabi-tts-api-trial")
# A runtime drop-in disappears on host reboot, restoring the original service.
DROP_IN = Path("/run/systemd/system/voicevox-tts.service.d/90-miyabi-trial.conf")
UNIT = "voicevox-tts.service"
MIYABI = "miyabi-mf-speechcpp-vulkan-trial"
VOICEVOX = "voicevox-core-cpu"


def read_health():
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open("http://127.0.0.1:8084/health", timeout=3) as response:
        return json.load(response)


class Switcher:
    def __init__(self, root=ROOT, drop_in=DROP_IN, runner=subprocess.run, health=read_health):
        self.root, self.drop_in, self.run, self.health = root, drop_in, runner, health

    def command(self, *args):
        self.run(list(args), check=True, stdout=subprocess.DEVNULL)

    def restart(self, backend):
        self.command("systemctl", "daemon-reload")
        self.command("systemctl", "restart", UNIT)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline:
            try:
                value = self.health()
                if value.get("backend") == backend and value.get("status") == "healthy":
                    return value
            except (OSError, ValueError):
                pass
            time.sleep(.5)
        raise RuntimeError(f"{backend} failed its health check")

    @staticmethod
    def write(path, payload):
        if path.is_symlink():
            raise RuntimeError("Refusing symlink target")
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        with temporary.open("xb") as handle:
            handle.write(payload)
        temporary.chmod(0o644)
        temporary.replace(path)

    def payload(self):
        staged = self.root / "staged"
        manifest = json.loads((staged / "manifest.json").read_text())
        payload = {}
        for name in ("miyabi_api.py", "settings.json", "90-miyabi-trial.conf", "switch-miyabi-trial.py"):
            path = staged / name
            if path.is_symlink() or not path.is_file() or path.stat().st_size > 1024 * 1024:
                raise RuntimeError("Invalid staged payload")
            data = path.read_bytes()
            if hashlib.sha256(data).hexdigest() != manifest["sha256"][name]:
                raise RuntimeError(f"Staged checksum mismatch: {name}")
            payload[name] = data
        return manifest, payload

    def activate(self):
        manifest, payload = self.payload()
        # A previous installation can have a different drop-in filename.
        if any(path != self.drop_in for path in self.drop_in.parent.glob("90-*-trial.conf")):
            raise RuntimeError("A different trial override already exists; nothing changed")
        if self.drop_in.exists() or self.drop_in.is_symlink():
            if self.drop_in.is_symlink() or self.drop_in.read_bytes() != payload["90-miyabi-trial.conf"]:
                raise RuntimeError("A different trial override already exists; nothing changed")
            current = self.health()
            if current.get("backend") != MIYABI:
                raise RuntimeError("Existing trial override is not healthy; restore before activating")
            return current
        if self.health().get("backend") != VOICEVOX:
            raise RuntimeError("Expected the original VOICEVOX provider before switching")
        active = self.root / "active"
        for name, data in payload.items():
            self.write(active / name, data)
        self.write(active / "manifest.json", (json.dumps(manifest, indent=2) + "\n").encode())
        self.write(self.drop_in, payload["90-miyabi-trial.conf"])
        try:
            current = self.restart(MIYABI)
        except Exception as failure:
            self.drop_in.unlink()
            try:
                self.restart(VOICEVOX)
            except Exception as rollback:
                raise RuntimeError("Miyabi activation and VOICEVOX recovery both failed; inspect the service") from rollback
            raise RuntimeError("Miyabi activation failed; original VOICEVOX restored") from failure
        self.record("miyabi", current, manifest)
        return current

    def restore(self):
        if not self.drop_in.exists():
            current = self.health()
            if current.get("backend") != VOICEVOX:
                raise RuntimeError("No trial override exists but VOICEVOX is not serving")
            self.record("voicevox", current, None)
            return current
        expected = (self.root / "active/90-miyabi-trial.conf").read_bytes()
        if self.drop_in.is_symlink() or self.drop_in.read_bytes() != expected:
            raise RuntimeError("Override has changed; refusing to remove another configuration")
        self.drop_in.unlink()
        try:
            current = self.restart(VOICEVOX)
        except Exception as failure:
            self.write(self.drop_in, expected)
            self.restart(MIYABI)
            raise RuntimeError("VOICEVOX restore failed; Miyabi trial reinstated") from failure
        self.record("voicevox", current, None)
        return current

    def record(self, mode, current, manifest):
        self.write(self.root / "activation.json", (json.dumps({
            "verified_at": datetime.now(timezone.utc).isoformat(), "mode": mode,
            "health": current, "trial_manifest": manifest,
        }, ensure_ascii=False, indent=2) + "\n").encode())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["activate", "restore", "status", "check"])
    args = parser.parse_args()
    switcher = Switcher()
    if args.action in {"activate", "restore"} and os.geteuid() != 0:
        parser.error("Administrator authentication is required to change the system service")
    if args.action == "check":
        manifest, _ = switcher.payload()
        print(json.dumps(manifest, ensure_ascii=False, indent=2))
    elif args.action == "status":
        print(json.dumps(read_health(), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(getattr(switcher, args.action)(), ensure_ascii=False, indent=2))
