#!/usr/bin/env python3
"""Guard an isolated video experiment without managing production services."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import time


def main() -> None:
    sys.dont_write_bytecode = True
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text())
    resources = runpy.run_path(str(Path(__file__).parents[1] / "images/h3-image-local-trial.py"))
    trial = runpy.run_path(str(Path(__file__).with_name("pika-h3-q6-trial.py")))
    initial = resources["snapshot"]()
    gib = 1024**3
    if min(initial["availableBytes"], initial["acceleratorHeadroomBytes"]) < plan.get("startHeadroomGiB", 48) * gib:
        raise RuntimeError("Insufficient initial memory headroom")
    if resources["active_media"]() or trial["other_diffusion_cli"]():
        raise RuntimeError("Another media workload is active")
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    command = [str(x).replace("{output}", str(output)) for x in plan["command"]]
    environment = {"OMP_NUM_THREADS": "16", "MKL_NUM_THREADS": "16", "PYTHONUNBUFFERED": "1",
                   "PYTHONDONTWRITEBYTECODE": "1", **plan.get("environment", {})}
    environment = {key: str(value).replace("{output}", str(output)) for key, value in environment.items()}
    provenance = {"command": command, "environment": environment, "initial": initial,
                  "residentsBefore": resources["resident_processes"](), "plan": plan}
    provenance["commandFiles"] = []
    for argument in command:
        path = Path(argument)
        if not path.is_absolute() or not path.is_file():
            continue
        digest = hashlib.file_digest(path.open("rb"), "sha256").hexdigest()
        provenance["commandFiles"].append({"path": str(path), "sha256": digest})
        if path.suffix == ".py":
            copies = output / "source-copies"
            copies.mkdir(exist_ok=True)
            (copies / path.name).write_bytes(path.read_bytes())
    (output / "environment.json").write_text(json.dumps(provenance, indent=2) + "\n")
    started = time.monotonic()
    result = {"status": "running", "minimumAvailableBytes": initial["availableBytes"],
              "peakRssBytes": 0, "peakGpuGttBytes": 0}
    child = None
    last_report = 0
    try:
        with (output / "engine.log").open("w") as log, (output / "samples.jsonl").open("w") as samples:
            child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, cwd=output,
                                     env={**os.environ, **environment}, start_new_session=True)
            while child.poll() is None:
                current = resources["snapshot"](child.pid)
                elapsed = time.monotonic() - started
                samples.write(json.dumps({**current, "elapsedSeconds": elapsed}) + "\n")
                samples.flush()
                result["minimumAvailableBytes"] = min(result["minimumAvailableBytes"], current["availableBytes"])
                result["peakRssBytes"] = max(result["peakRssBytes"], current.get("rssBytes", 0))
                result["peakGpuGttBytes"] = max(result["peakGpuGttBytes"], current["drm"]["residentGttBytes"])
                reason = resources["guard_reason"](current, initial, 16 * gib, 16 * 1024**2)
                if elapsed > plan.get("timeoutSeconds", 900):
                    reason = "trial_timeout"
                if resources["active_media"]() or trial["other_diffusion_cli"](child.pid):
                    reason = "yielded_to_other_media"
                if reason:
                    result.update(status="aborted", reason=reason)
                    resources["stop_owned_child"](child)
                    break
                if elapsed - last_report >= 30:
                    print(json.dumps({"elapsedSeconds": round(elapsed, 1), **result}), flush=True)
                    last_report = elapsed
                time.sleep(0.5)
            result["exitCode"] = child.wait()
            if result["status"] == "running":
                result["status"] = "completed" if child.returncode == 0 else "failed"
    finally:
        if child is not None:
            resources["stop_owned_child"](child)
        final = resources["snapshot"]()
        result.update(seconds=time.monotonic() - started, final=final,
                      swapOutDeltaBytes=final["swapOutBytes"] - initial["swapOutBytes"],
                      residentsAfter=resources["resident_processes"]())
        (output / "result.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result), flush=True)
    if result["status"] != "completed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
