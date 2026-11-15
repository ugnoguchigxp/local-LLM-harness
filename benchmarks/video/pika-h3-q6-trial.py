#!/usr/bin/env python3
"""Generate one Pika H3 clip with an isolated CLI and record host resources."""
from __future__ import annotations

import argparse
from array import array
import hashlib
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import subprocess
import struct
import sys
import time

COMMON_PATH = Path(__file__).resolve().parents[1] / "images" / "h3-image-local-trial.py"
SPEC = importlib.util.spec_from_file_location("h3_trial_resources", COMMON_PATH)
assert SPEC and SPEC.loader
resources = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(resources)
GIB = 1024**3
# Pika-Labs/Pika-H3-Flex f961d7ed09a5932b7533559211b7d233e8f1c8e8,
# src/pika_h3/core/buckets.yaml: the released local tiers are p480 and p768.
PIKA_CANVASES = {
    (960, 416), (832, 480), (704, 480), (640, 480), (608, 480), (480, 480),
    (480, 608), (480, 640), (480, 704), (480, 832), (416, 960),
    (1536, 672), (1344, 768), (1152, 768), (1024, 768), (960, 768), (768, 768),
    (768, 960), (768, 1024), (768, 1152), (768, 1344), (672, 1536),
}


def geometry_contract(plan: dict) -> dict:
    canvas = (plan["width"], plan["height"])
    supported = canvas in PIKA_CANVASES
    experimental = plan.get("allowUnvalidatedGeometry") is True
    if not supported and not experimental:
        raise RuntimeError(
            f"Pika canvas {canvas} is outside the released 480p/768p buckets; "
            "use a released canvas or explicitly set allowUnvalidatedGeometry=true "
            "for a diagnostic that does not establish model or quantization quality"
        )
    return {"inOfficialBuckets": supported,
            "unvalidatedGeometryOptIn": experimental,
            "runtimeNumericalParity": "not_validated"}


def write_json(path: Path, value: dict) -> None:
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def other_diffusion_cli(owned_pid: int | None = None) -> bool:
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit() or int(proc.name) == owned_pid:
            continue
        try:
            if (proc / "comm").read_text().strip() == "sd-cli":
                return True
        except OSError:
            continue
    return False


def probe(path: Path) -> dict:
    return json.loads(subprocess.check_output([
        "ffprobe", "-v", "error", "-count_frames", "-show_streams", "-show_format",
        "-of", "json", str(path),
    ], text=True))


def inspect_saved_latent(path: Path) -> dict:
    with path.open("rb") as stream:
        ndim, name_bytes, dtype = struct.unpack("<iii", stream.read(12))
        if ndim != 5 or dtype != 0 or not 0 <= name_bytes <= 4096:
            raise RuntimeError("unexpected H3 latent file header")
        shape = struct.unpack("<5i", stream.read(20))
        if any(axis <= 0 for axis in shape) or shape[3] < 24:
            raise RuntimeError("unexpected H3 latent shape")
        stream.read(name_bytes)
        values = array("f")
        values.frombytes(stream.read())
    if sys.byteorder != "little":
        values.byteswap()
    if len(values) != math.prod(shape):
        raise RuntimeError("truncated or oversized H3 latent file")
    nonfinite = sum(not math.isfinite(value) for value in values)
    if nonfinite:
        raise RuntimeError(f"refusing video packaging: saved latent has {nonfinite} nonfinite values")
    return {"shape": shape, "values": len(values), "nonfiniteValues": 0,
            "maxAbs": max(abs(value) for value in values),
            "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}


def validate_and_package(output: Path, expected: dict) -> dict:
    raw = output / expected.get("rawFilename", "generated.avi")
    raw_probe = probe(raw)
    video = next(s for s in raw_probe["streams"] if s["codec_type"] == "video")
    if (video["width"], video["height"]) != (expected["width"], expected["height"]):
        raise RuntimeError("unexpected generated dimensions")
    if int(video["nb_read_frames"]) != expected["generatedFrames"]:
        raise RuntimeError("unexpected generated frame count")
    if not any(s["codec_type"] == "audio" for s in raw_probe["streams"]):
        raise RuntimeError("generated video has no audio stream")
    final = output / expected.get("outputFilename", "pika-q6-5s.mp4")
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-n", "-i", str(raw),
        "-map", "0:v:0", "-map", "0:a:0", "-t", str(expected["outputSeconds"]),
        "-c:v", "libx264", "-preset", "medium", "-crf", "18", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(final),
    ], check=True)
    final_probe = probe(final)
    final_video = next(s for s in final_probe["streams"] if s["codec_type"] == "video")
    audio = next(s for s in final_probe["streams"] if s["codec_type"] == "audio")
    if int(final_video["nb_read_frames"]) != expected["outputFrames"]:
        raise RuntimeError("unexpected packaged frame count")
    if abs(float(final_probe["format"]["duration"]) - expected["outputSeconds"]) > 0.01:
        raise RuntimeError("unexpected packaged duration")
    if audio["channels"] != 2 or int(audio["sample_rate"]) != 32000:
        raise RuntimeError("unexpected packaged audio layout")
    subprocess.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(final), "-f", "null", "-"], check=True)
    subprocess.run([
        "ffmpeg", "-nostdin", "-v", "error", "-n", "-i", str(final),
        "-vf", "fps=2,scale=320:320:force_original_aspect_ratio=decrease,pad=320:320:(ow-iw)/2:(oh-ih)/2,tile=5x2", "-frames:v", "1",
        str(output / "contact-sheet.jpg"),
    ], check=True)
    write_json(output / "raw-probe.json", raw_probe)
    write_json(output / "final-probe.json", final_probe)
    return {"path": str(final), "bytes": final.stat().st_size,
            "sha256": hashlib.sha256(final.read_bytes()).hexdigest(),
            "nativeFrames": expected["generatedFrames"], "outputFrames": expected["outputFrames"],
            "seconds": float(final_probe["format"]["duration"]),
            "width": video["width"], "height": video["height"],
            "audioChannels": audio["channels"], "audioSampleRate": audio["sample_rate"]}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text())
    geometry = geometry_contract(plan)
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if (output / "result.json").exists() or (output / "generated.avi").exists():
        raise RuntimeError("choose a new output directory for each attempt")
    for key in ("modelPath", "encoderPath", "vaePath", "audioVaePath", "adapterPath"):
        if not Path(plan[key]).is_file():
            raise RuntimeError("missing component: " + key)
    initial = resources.snapshot()
    if min(initial["availableBytes"], initial["acceleratorHeadroomBytes"]) < plan["minimumStartGiB"] * GIB:
        raise RuntimeError("insufficient memory headroom before generation")
    if resources.active_media() or other_diffusion_cli():
        raise RuntimeError("production media workload is active")
    residents = resources.resident_processes()
    resident_gpu = {str(p["pid"]): resources.drm_memory(p["pid"]) for p in residents}
    command = [
        plan["engine"], "-M", "vid_gen", "--diffusion-model", plan["modelPath"],
        "--llm", plan["encoderPath"], "--vae", plan["vaePath"],
        "--audio-vae", plan["audioVaePath"],
        "--lora-model-dir", str(Path(plan["adapterPath"]).parent),
        "--lora-apply-mode", "at_runtime",
        "-p", plan["prompt"] + " <lora:" + Path(plan["adapterPath"]).stem + ":1>",
        "-W", str(plan["width"]), "-H", str(plan["height"]),
        "--video-frames", str(plan["generatedFrames"]), "--fps", "24",
        "--steps", "6", "--sampling-method", "lcm", "--cfg-scale", "1",
        "--sigmas", ",".join(str(s) for s in plan["sigmas"]),
        "--rng", "cpu", "--seed", str(plan["seed"]),
        "--flash-attn", "off,diffusion=on,vae=on", "--mmap",
        "--max-vram", str(plan["maximumManagedVramGiB"]), "-t", "16",
        "-o", str(output / "generated.avi"), "-v",
    ]
    if plan.get("offloadToCpu", True):
        command.append("--offload-to-cpu")
    type_rules = []
    if plan.get("diffusionPrecision") == "bf16":
        type_rules.append("^model\\.diffusion_model\\.=bf16")
    if plan.get("vaePrecision") == "f32":
        type_rules.append("^first_stage_model\\.=f32")
    if type_rules:
        command.extend(["--tensor-type-rules", ",".join(type_rules)])
    if plan.get("fullFrameVae"):
        command.extend(["--vae-tiling", "--vae-tile-size", f"{plan['width']}x{plan['height']}"])
    environment = {"OMP_NUM_THREADS": "16"}
    if plan.get("disableGraphs"):
        environment["GGML_CUDA_DISABLE_GRAPHS"] = "1"
    if plan.get("saveLatent"):
        environment["LARM_H3_SAVE_LATENT"] = str(output / "denoised-packed-latent.bin")
    write_json(output / "environment.json", {
        "plan": plan, "command": command, "initial": initial, "residents": residents,
        "environmentOverrides": environment,
        "geometryValidation": geometry,
        "residentGpuMemoryBefore": resident_gpu,
        "runnerSha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "resourceHelperSha256": hashlib.sha256(COMMON_PATH.read_bytes()).hexdigest(),
        "fileCacheCondition": "uncontrolled; components recently downloaded or previously used",
    })
    summary = {"status": "running", "initial": initial,
               "geometryValidation": geometry, "visualAcceptance": "not_evaluated",
               "minimumAvailableBytes": initial["availableBytes"], "peakRssBytes": 0,
               "peakEngineGttBytes": 0, "peakEngineVramBytes": 0,
               "peakRssAnonBytes": 0, "peakRssFileBytes": 0}
    started = time.monotonic()
    last_check = last_progress = started
    missing_residents_seen = set()
    child = None
    try:
        with (output / "engine.log").open("w") as log, (output / "samples.jsonl").open("w") as samples:
            child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT,
                                     start_new_session=True, cwd=output,
                                     env={**os.environ, **environment})
            summary["pid"] = child.pid
            while child.poll() is None:
                now = time.monotonic()
                current = resources.snapshot(child.pid)
                current["elapsedSeconds"] = now - started
                samples.write(json.dumps(current) + "\n")
                samples.flush()
                summary["minimumAvailableBytes"] = min(summary["minimumAvailableBytes"], current["availableBytes"])
                for key, value in (
                    ("peakRssBytes", current["rssBytes"]),
                    ("peakEngineGttBytes", current["drm"]["residentGttBytes"]),
                    ("peakEngineVramBytes", current["drm"]["residentVramBytes"]),
                    ("peakRssAnonBytes", current["host"].get("RssAnon", 0)),
                    ("peakRssFileBytes", current["host"].get("RssFile", 0)),
                ):
                    summary[key] = max(summary[key], value)
                reason = resources.guard_reason(current, initial, plan["minimumAvailableGiB"] * GIB,
                                                plan["maximumSwapOutMiB"] * 1024**2)
                if now - started > plan["timeoutSeconds"]:
                    reason = "generation_timeout"
                if now - last_check >= 2:
                    if resources.active_media() or other_diffusion_cli(child.pid):
                        reason = "yielded_to_production_media"
                    live = {(p["pid"], p["startTicks"]) for p in resources.resident_processes()}
                    missing = [p for p in residents if (p["pid"], p["startTicks"]) not in live
                               and (p["pid"], p["startTicks"]) not in missing_residents_seen]
                    if missing:
                        summary.setdefault("residentProcessChanges", []).append({
                            "elapsedSeconds": now - started, "missing": missing,
                        })
                        missing_residents_seen.update((p["pid"], p["startTicks"]) for p in missing)
                        if plan.get("abortOnResidentProcessChange", False):
                            reason = "resident_process_changed"
                    last_check = now
                if reason:
                    summary.update(status="aborted", reason=reason)
                    resources.stop_owned_child(child)
                    break
                if now - last_progress >= 30:
                    print(json.dumps({"event": "generation_progress", "seconds": now - started,
                                      "availableGiB": current["availableBytes"] / GIB,
                                      "engineGttGiB": current["drm"]["residentGttBytes"] / GIB}), flush=True)
                    last_progress = now
                time.sleep(0.25)
            summary["exitCode"] = child.wait()
            summary["processToExitSeconds"] = time.monotonic() - started
            if summary["status"] == "running":
                summary["status"] = "completed" if child.returncode == 0 else "failed"
        if summary["status"] == "completed":
            if plan.get("saveLatent"):
                summary["savedLatentValidation"] = inspect_saved_latent(output / "denoised-packed-latent.bin")
            text = (output / "engine.log").read_text(errors="replace")
            applied = re.findall(r"\((\d+)\s*/\s*(\d+)\) LoRA tensors have been applied", text)
            if ("skip incompatible lora" in text.lower()
                    or "incompatible LoRA tensors have been skipped" in text
                    or not any(int(a) == int(b) == plan["adapterTensorCount"] for a, b in applied)):
                raise RuntimeError("inspect LoRA load and compatibility before accepting this result")
            summary["adapterTensorCounts"] = applied
            summary["artifact"] = validate_and_package(output, plan)
    except BaseException as error:
        summary.update(status="failed", error=str(error))
        raise
    finally:
        if child is not None:
            resources.stop_owned_child(child)
        summary["totalSeconds"] = time.monotonic() - started
        summary["final"] = resources.snapshot()
        summary["availableDropBytes"] = initial["availableBytes"] - summary["minimumAvailableBytes"]
        summary["swapOutDeltaBytes"] = summary["final"]["swapOutBytes"] - initial["swapOutBytes"]
        summary["residentsAfter"] = resources.resident_processes()
        summary["residentProcessesPreserved"] = all(p in summary["residentsAfter"] for p in residents)
        summary["residentGpuMemoryAfter"] = {str(p["pid"]): resources.drm_memory(p["pid"]) for p in residents}
        write_json(output / "result.json", summary)
        print(json.dumps(summary, ensure_ascii=False), flush=True)
    if summary["status"] != "completed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
