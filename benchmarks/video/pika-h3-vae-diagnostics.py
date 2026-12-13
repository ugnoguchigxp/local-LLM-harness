#!/usr/bin/env python3
"""Run a VAE roundtrip/replay with resource guards, without a DiT evaluation."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import runpy
import subprocess
import time

trial = runpy.run_path(str(Path(__file__).with_name("pika-h3-q6-trial.py")))
resources = trial["resources"]
GIB = 1024**3


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--replay", type=Path)
    parser.add_argument("--precision", choices=("native", "f32"), default="native")
    parser.add_argument("--flash-attention", choices=("on", "off"), default="on")
    parser.add_argument("--disable-graphs", action="store_true")
    parser.add_argument("--full-frame", action="store_true")
    parser.add_argument("--torch", action="store_true")
    parser.add_argument("--still", action="store_true")
    parser.add_argument("--audio-source", type=Path)
    args = parser.parse_args()
    if bool(args.input) == bool(args.replay):
        raise RuntimeError("choose exactly one known image or latent replay")
    plan = json.loads(args.plan.read_text())
    output = args.output.resolve()
    if output.exists():
        raise RuntimeError("choose a fresh output directory")
    initial = resources.snapshot()
    if min(initial["availableBytes"], initial["acceleratorHeadroomBytes"]) < 48 * GIB:
        raise RuntimeError("insufficient initial memory headroom")
    if resources.active_media() or trial["other_diffusion_cli"]():
        raise RuntimeError("another media workload is active")
    output.mkdir(parents=True)
    target = output / ("replay.avi" if args.replay else "roundtrip.png")
    command = [plan["engine"], "-M", "vid_gen", "--diffusion-model", plan["modelPath"],
               "--llm", plan["encoderPath"],
               "--vae", plan["vaePath"], "-W", str(plan["width"]), "-H", str(plan["height"]),
               "--video-frames", str(plan.get("generatedFrames", 5)), "--fps", "24", "-p", "VAE diagnostic",
               "--flash-attn", "off,diffusion=on,vae=" + args.flash_attention,
               "--mmap", "--offload-to-cpu", "--max-vram", "32", "-t", "16", "-o", str(target), "-v"]
    if args.input:
        command.extend(["--init-img", str(args.input.resolve())])
    if args.replay and not args.torch and plan.get("audioVaePath"):
        command.extend(["--audio-vae", plan["audioVaePath"]])
    if args.precision == "f32":
        command.extend(["--tensor-type-rules", "^first_stage_model\\.=f32"])
    if args.full_frame:
        command.extend(["--vae-tiling", "--vae-tile-size", f"{plan['width']}x{plan['height']}"])
    environment = {"LARM_H3_REPLAY_LATENT" if args.replay else "LARM_H3_VAE_ROUNDTRIP":
                   str(args.replay.resolve()) if args.replay else "1"}
    if not args.replay:
        environment["LARM_H3_SAVE_LATENT"] = str(output / "roundtrip-latent.bin")
    if args.disable_graphs:
        environment["GGML_CUDA_DISABLE_GRAPHS"] = "1"
    if args.torch:
        if args.replay is None:
            raise RuntimeError("Torch diagnostics require a saved latent")
        environment = {}
        command = [plan["torchPython"], str(Path(__file__).with_name("pika-h3-torch-vae.py")),
                   "--weights", plan["vaePath"], "--config", plan["torchVaeConfig"],
                   "--latent", str(args.replay.resolve()), "--output", str(output)]
        target = output / ("torch-roundtrip.png" if args.still else "pika-q6-5s.mp4")
        if args.still:
            command.append("--still")
        if args.audio_source:
            command.extend(["--audio-source", str(args.audio_source.resolve())])
    manifest = {"command": command, "environment": environment, "initial": initial,
                "precision": args.precision, "flashAttention": args.flash_attention,
                "residentsBefore": resources.resident_processes(), "ditEvaluation": False}
    (output / "environment.json").write_text(json.dumps(manifest, indent=2) + "\n")
    started = time.monotonic()
    result = {"status": "running", "minimumAvailableBytes": initial["availableBytes"]}
    child = None
    try:
        with (output / "engine.log").open("w") as log, (output / "samples.jsonl").open("w") as samples:
            child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                     env={**os.environ, **environment, "OMP_NUM_THREADS": "16"},
                                     cwd=output, start_new_session=True)
            while child.poll() is None:
                current = resources.snapshot(child.pid)
                current["elapsedSeconds"] = time.monotonic() - started
                samples.write(json.dumps(current) + "\n")
                samples.flush()
                result["minimumAvailableBytes"] = min(result["minimumAvailableBytes"], current["availableBytes"])
                reason = resources.guard_reason(current, initial, 16 * GIB, 16 * 1024**2)
                if current["elapsedSeconds"] > (900 if args.torch else 360):
                    reason = "diagnostic_timeout"
                if resources.active_media() or trial["other_diffusion_cli"](child.pid):
                    reason = "yielded_to_other_media"
                if reason:
                    result.update(status="aborted", reason=reason)
                    resources.stop_owned_child(child)
                    break
                time.sleep(0.5)
            result["exitCode"] = child.wait()
            if result["status"] == "running":
                result["status"] = "completed" if child.returncode == 0 else "failed"
    finally:
        if child is not None:
            resources.stop_owned_child(child)
        result.update(seconds=time.monotonic() - started, final=resources.snapshot(),
                      residentsAfter=resources.resident_processes(), target=str(target))
        (output / "result.json").write_text(json.dumps(result, indent=2) + "\n")
        print(json.dumps(result), flush=True)
    if result["status"] != "completed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
