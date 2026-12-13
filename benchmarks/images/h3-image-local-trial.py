#!/usr/bin/env python3
"""Run an isolated image CLI while preserving resident inference processes."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import signal
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

GIB = 1024**3
RESIDENT_MARKERS = (
    "/llama-server ", "/whisper-server ", "/target/release/embedding ",
    "/audio8-tts-runtime/", "/ruri-context-runtime/", "/qwen-speech/tts/",
    "/kittentts-runtime/", "/granite-asr-runtime/", "/ruri-system-one/",
)
RESIDENT_COMMANDS = {"llama-server", "whisper-server", "embedding", "python", "python3", "uvicorn"}
MEDIA_UNITS = (
    "larm-image-qwen21.service", "larm-image-flux3.service", "larm-music-ace-step.service",
    "larm-mesh-trellis2.service", "larm-audio-stable.service",
)


def resident_processes() -> list[dict]:
    result = []
    for proc in Path("/proc").iterdir():
        if not proc.name.isdigit():
            continue
        try:
            comm = (proc / "comm").read_text().strip()
            if comm not in RESIDENT_COMMANDS:
                continue
            command = (proc / "cmdline").read_bytes().replace(b"\0", b" ").decode(errors="replace")
            if any(marker in command for marker in RESIDENT_MARKERS):
                result.append({"pid": int(proc.name), "comm": comm,
                               "startTicks": (proc / "stat").read_text().rsplit(")", 1)[1].split()[19]})
        except (OSError, IndexError):
            continue
    return sorted(result, key=lambda item: item["pid"])


def drm_memory(pid: int) -> dict:
    clients = {}
    try:
        paths = list(Path(f"/proc/{pid}/fdinfo").iterdir())
    except OSError:
        return {"clients": [], "residentGttBytes": 0, "residentVramBytes": 0}
    for path in paths:
        try:
            content = path.read_text()
        except OSError:
            continue
        fields = dict(re.findall(r"^(drm-[\w-]+):\s*(.*?)$", content, re.MULTILINE))
        identity = fields.get("drm-client-id")
        if identity is None or identity in clients:
            continue
        record = {"clientId": identity}
        for key in ("drm-resident-gtt", "drm-resident-vram", "drm-total-gtt", "drm-total-vram"):
            parts = fields.get(key, "0").split()
            scale = {"KiB": 1024, "MiB": 1024**2, "GiB": GIB}.get(parts[1] if len(parts) > 1 else "", 1)
            record[key] = int(parts[0]) * scale
        clients[identity] = record
    return {"clients": list(clients.values()),
            "residentGttBytes": sum(c["drm-resident-gtt"] for c in clients.values()),
            "residentVramBytes": sum(c["drm-resident-vram"] for c in clients.values())}


def host_memory(pid: int) -> dict:
    try:
        lines = Path(f"/proc/{pid}/status").read_text().splitlines()
    except OSError:
        return {}
    return {line.split(":", 1)[0]: int(line.split()[1]) * 1024 for line in lines
            if line.startswith(("VmRSS:", "VmSwap:", "VmLck:", "RssAnon:", "RssFile:"))}


def snapshot(pid: int | None = None) -> dict:
    mem = {line.split(":", 1)[0]: int(line.split()[1]) * 1024
           for line in Path("/proc/meminfo").read_text().splitlines()
           if len(line.split()) >= 2 and line.split()[1].isdigit()}
    vm = dict(line.split() for line in Path("/proc/vmstat").read_text().splitlines())
    accelerators = []
    for device in Path("/sys/class/drm").glob("card*/device"):
        if not (device / "mem_info_gtt_total").exists():
            continue
        accelerators.append({key: int((device / key).read_text()) for key in (
            "mem_info_gtt_total", "mem_info_gtt_used", "mem_info_vram_total", "mem_info_vram_used")})
    result = {"utc": datetime.now(timezone.utc).isoformat(), "availableBytes": mem["MemAvailable"],
              "swapUsedBytes": mem["SwapTotal"] - mem["SwapFree"],
              "swapInBytes": int(vm["pswpin"]) * os.sysconf("SC_PAGE_SIZE"),
              "swapOutBytes": int(vm["pswpout"]) * os.sysconf("SC_PAGE_SIZE"),
              "accelerators": accelerators,
              "acceleratorHeadroomBytes": min((a["mem_info_gtt_total"] - a["mem_info_gtt_used"]
                  + a["mem_info_vram_total"] - a["mem_info_vram_used"] for a in accelerators), default=mem["MemAvailable"])}
    if pid is not None:
        try:
            result["rssBytes"] = int(Path(f"/proc/{pid}/statm").read_text().split()[1]) * os.sysconf("SC_PAGE_SIZE")
        except (OSError, IndexError):
            result["rssBytes"] = 0
        result["drm"] = drm_memory(pid)
        result["host"] = host_memory(pid)
    return result


def guard_reason(current: dict, initial: dict, floor: int, max_swap_out: int) -> str | None:
    if current["availableBytes"] < floor:
        return "host_memory_floor"
    if current["acceleratorHeadroomBytes"] < floor:
        return "accelerator_memory_floor"
    if (current["availableBytes"] < 2 * floor
            and current["swapOutBytes"] - initial["swapOutBytes"] > max_swap_out):
        return "swap_out_under_memory_pressure"
    return None


def active_media() -> bool:
    result = subprocess.run(["systemctl", "show", *MEDIA_UNITS, "--property=MainPID"],
                            capture_output=True, text=True, timeout=5)
    return any(line.startswith("MainPID=") and line != "MainPID=0" for line in result.stdout.splitlines())


def stop_owned_child(child: subprocess.Popen) -> None:
    if child.poll() is not None:
        return
    os.killpg(child.pid, signal.SIGTERM)
    try:
        child.wait(timeout=10)
    except subprocess.TimeoutExpired:
        os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--case", required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    plan = json.loads(args.plan.read_text())
    case = next(c for c in plan["cases"] if c["id"] == args.case)
    args.output = args.output.resolve()
    args.output.mkdir(parents=True, exist_ok=True)
    target = args.output / "image.png"
    if target.exists() or (args.output / "result.json").exists():
        raise RuntimeError("trial output already exists; choose a new output directory")
    floor = int(plan.get("minimumAvailableGiB", 16) * GIB)
    max_swap_out = int(plan.get("maximumSwapOutMiB", 16) * 1024**2)
    initial = snapshot()
    if min(initial["availableBytes"], initial["acceleratorHeadroomBytes"]) < 48 * GIB:
        raise RuntimeError("insufficient initial headroom for the H3 trial")
    if active_media():
        raise RuntimeError("production media workload is active")
    residents = resident_processes()
    resident_memory_before = {str(p["pid"]): drm_memory(p["pid"]) for p in residents}
    resident_host_before = {str(p["pid"]): host_memory(p["pid"]) for p in residents}
    command = [plan["engine"], "--diffusion-model", plan["modelPath"], "--llm", plan["encoderPath"],
               "--vae", plan["vaePath"], "-p", case["prompt"], "-W", str(case["width"]),
               "-H", str(case["height"]), "--steps", "6", "--cfg-scale", "1", "--sampling-method", "euler",
               "--sigmas", "minimax-h3-image", "--rng", "cpu", "--seed", str(case["seed"]),
               "--flash-attn", plan.get("flashAttention", "off,diffusion=on"),
               "--auto-fit", "on", "--max-vram",
               str(plan.get("maximumManagedVramGiB", 48)),
               "--mmap", "-t", "16", "-o", str(target), "-v"]
    if plan.get("vaeTiling", True):
        command.extend(["--vae-tiling", "--vae-tile-size", "512x512"])
    if plan.get("offloadToCpu", False):
        command.append("--offload-to-cpu")
    environment = {"plan": plan, "case": case, "command": command, "initial": initial,
                   "residents": residents, "residentGpuMemory": resident_memory_before,
                   "residentHostMemory": resident_host_before,
                   "runnerSha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    (args.output / "environment.json").write_text(json.dumps(environment, indent=2, ensure_ascii=False))
    summary = {"case": case["id"], "status": "running", "initial": initial,
               "minimumAvailableBytes": initial["availableBytes"],
               "minimumAcceleratorHeadroomBytes": initial["acceleratorHeadroomBytes"],
               "peakRssBytes": 0, "peakEngineGttBytes": 0, "peakEngineVramBytes": 0}
    started = time.monotonic()
    last_check = started
    last_progress = started
    with (args.output / "engine.log").open("w") as log, (args.output / "samples.jsonl").open("w") as samples:
        child = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
                                 cwd=args.output, env={**os.environ, "OMP_NUM_THREADS": "16"})
        summary["pid"] = child.pid
        try:
            while child.poll() is None:
                now = time.monotonic()
                current = snapshot(child.pid)
                current["elapsedSeconds"] = now - started
                samples.write(json.dumps(current) + "\n")
                samples.flush()
                summary["minimumAvailableBytes"] = min(summary["minimumAvailableBytes"], current["availableBytes"])
                summary["minimumAcceleratorHeadroomBytes"] = min(summary["minimumAcceleratorHeadroomBytes"], current["acceleratorHeadroomBytes"])
                summary["peakRssBytes"] = max(summary["peakRssBytes"], current["rssBytes"])
                summary["peakEngineGttBytes"] = max(summary["peakEngineGttBytes"], current["drm"]["residentGttBytes"])
                summary["peakEngineVramBytes"] = max(summary["peakEngineVramBytes"], current["drm"]["residentVramBytes"])
                reason = guard_reason(current, initial, floor, max_swap_out)
                if now - started > plan.get("timeoutSeconds", 1800):
                    reason = "generation_timeout"
                if now - last_check >= 2:
                    if active_media():
                        reason = "yielded_to_production_media"
                    live = {(p["pid"], p["startTicks"]) for p in resident_processes()}
                    if any((p["pid"], p["startTicks"]) not in live for p in residents):
                        reason = "resident_process_changed"
                    last_check = now
                if reason:
                    summary.update(status="aborted", reason=reason)
                    stop_owned_child(child)
                    break
                if now - last_progress >= 30:
                    print(json.dumps({"event": "progress", "case": case["id"],
                        "elapsedSeconds": now - started, "availableGiB": current["availableBytes"] / GIB,
                        "engineGttGiB": current["drm"]["residentGttBytes"] / GIB}), flush=True)
                    last_progress = now
                time.sleep(0.2)
            summary["exitCode"] = child.wait()
            if summary["status"] == "running":
                summary["status"] = "completed" if child.returncode == 0 else "failed"
            if summary["status"] == "completed":
                from PIL import Image, ImageStat
                with Image.open(target) as image:
                    image.load()
                    if image.size != (case["width"], case["height"]):
                        raise RuntimeError("unexpected image dimensions")
                    statistics = ImageStat.Stat(image.convert("RGB"))
                    if max(statistics.stddev) < 1:
                        raise RuntimeError("image is nearly uniform")
                    summary["image"] = {"path": str(target), "size": list(image.size), "mode": image.mode,
                        "stddev": statistics.stddev, "bytes": target.stat().st_size,
                        "sha256": hashlib.sha256(target.read_bytes()).hexdigest()}
        except BaseException as error:
            summary.update(status="failed", error=str(error))
            raise
        finally:
            stop_owned_child(child)
            summary["processToExitSeconds"] = time.monotonic() - started
            summary["final"] = snapshot()
            summary["availableDropBytes"] = initial["availableBytes"] - summary["minimumAvailableBytes"]
            summary["residentsAfter"] = resident_processes()
            summary["residentGpuMemoryAfter"] = {str(p["pid"]): drm_memory(p["pid"]) for p in residents}
            summary["residentHostMemoryAfter"] = {str(p["pid"]): host_memory(p["pid"]) for p in residents}
            summary["swapOutDeltaBytes"] = summary["final"]["swapOutBytes"] - initial["swapOutBytes"]
            summary["residentProcessesPreserved"] = all(p in summary["residentsAfter"] for p in residents)
            (args.output / "result.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False))
            print(json.dumps(summary, ensure_ascii=False), flush=True)
    if summary["status"] != "completed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
