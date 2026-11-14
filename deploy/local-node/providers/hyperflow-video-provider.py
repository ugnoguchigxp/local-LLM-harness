#!/usr/bin/env python3
"""Demand-only HyperFlow video worker; model execution stays outside Control."""
import argparse
import array
import hashlib
import json
import math
import os
import re
import signal
import struct
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def available_bytes():
    values = {k: int(v.split()[0]) * 1024 for k, v in
              (line.split(":", 1) for line in Path("/proc/meminfo").read_text().splitlines())}
    available = [values["MemAvailable"]]
    for device in Path("/sys/class/drm").glob("card[0-9]*/device"):
        total, used = device / "mem_info_gtt_total", device / "mem_info_gtt_used"
        if total.exists() and used.exists():
            available.append(max(0, int(total.read_text()) - int(used.read_text())))
    return min(available)


def load_config(path):
    config = json.loads(path.read_text())
    if config.get("version") != 1 or config.get("modelId") != "hyperflow-h3-flash":
        raise ValueError("unsupported video configuration")
    if not re.fullmatch(r"[a-f0-9]{40}", config.get("modelRevision", "")):
        raise ValueError("video model revision must be pinned")
    engine = Path(config["engine"])
    if not engine.is_absolute() or not engine.is_file() or sha256(engine) != config["engineSha256"]:
        raise ValueError("video engine is unavailable or unverified")
    if set(config["assets"]) != {"model", "encoder", "videoVae", "audioVae"}:
        raise ValueError("invalid video companions")
    for asset in config["assets"].values():
        file = Path(asset["path"])
        if not file.is_absolute() or not file.is_file() or file.stat().st_size != asset["bytes"]:
            raise ValueError("video asset is unavailable")
    encoders = subprocess.check_output(["ffmpeg", "-hide_banner", "-encoders"], stderr=subprocess.DEVNULL, text=True, timeout=10)
    if not all(codec in encoders for codec in ("libsvtav1", "libopus")):
        raise ValueError("AV1 and Opus encoders are required")
    return config


def validate_request(value):
    if not isinstance(value, dict) or set(value) - {"jobId", "model", "prompt", "title", "width", "height", "durationSeconds", "steps", "seed"}:
        raise ValueError("invalid video request")
    if not re.fullmatch(r"video_[a-f0-9]{32}", value.get("jobId", "")):
        raise ValueError("invalid video job ID")
    if value.get("model") != "hyperflow-h3-flash" or any(value.get(k) != v for k, v in {"width": 480, "height": 480, "durationSeconds": 5, "steps": 4}.items()):
        raise ValueError("unsupported video parameters")
    if not isinstance(value.get("prompt"), str) or not 1 <= len(value["prompt"].strip()) <= 8192:
        raise ValueError("invalid prompt")
    if type(value.get("seed")) is not int or not 0 <= value["seed"] <= 2147483647:
        raise ValueError("invalid seed")
    return value


def command(config, prompt, raw, seed):
    a = config["assets"]
    return [config["engine"], "-M", "vid_gen", "--diffusion-model", a["model"]["path"],
            "--llm", a["encoder"]["path"], "--vae", a["videoVae"]["path"],
            "--audio-vae", a["audioVae"]["path"], "--prompt-file", str(prompt),
            "-W", "480", "-H", "480", "--video-frames", "124", "--fps", "24",
            "--steps", "4", "--sampling-method", "euler", "--cfg-scale", "1",
            "--sigmas", "1.0,0.9625757829572339,0.7557818868158694,0.3124978593691133,0.0",
            "--rng", "cpu", "--seed", str(seed), "--flash-attn", "off,diffusion=on,vae=on",
            "--mmap", "--offload-to-cpu", "--max-vram", "48", "--tensor-type-rules",
            r"^first_stage_model\.=f32", "-t", "16", "-o", str(raw), "-v"]


def validate_latent(path):
    with path.open("rb") as stream:
        ndim, name_bytes, dtype = struct.unpack("<iii", stream.read(12))
        shape = struct.unpack("<5i", stream.read(20))
        if ndim != 5 or dtype != 0 or shape != (30, 30, 37, 25, 1) or not 0 <= name_bytes <= 4096:
            raise ValueError("invalid video latent")
        stream.read(name_bytes)
        values = array.array("f"); values.frombytes(stream.read())
        if len(values) != math.prod(shape) or not all(math.isfinite(v) for v in values):
            raise ValueError("nonfinite or incomplete video latent")


class Worker:
    def __init__(self, config, root):
        self.config, self.root = config, root
        self.closed = threading.Event()
        self.lock = threading.Lock()
        self.child = None

    def stop(self):
        self.closed.set()
        child = self.child
        if child and child.poll() is None:
            try: os.killpg(child.pid, signal.SIGTERM)
            except ProcessLookupError: pass
            try: child.wait(timeout=10)
            except subprocess.TimeoutExpired:
                try: os.killpg(child.pid, signal.SIGKILL)
                except ProcessLookupError: pass
                child.wait(timeout=10)

    def run(self, args, directory, env=None):
        if self.closed.is_set(): raise RuntimeError("video cancelled")
        with (directory / "engine.log").open("ab") as log:
            self.child = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=log,
                                          stderr=subprocess.STDOUT, cwd=directory, env=env,
                                          start_new_session=True)
            deadline = time.monotonic() + 1100
            try:
                while self.child.poll() is None:
                    if self.closed.is_set() or available_bytes() < 16 * 1024**3 or time.monotonic() > deadline:
                        raise RuntimeError("video cancelled, timed out or reached memory floor")
                    time.sleep(0.2)
                if self.closed.is_set() or self.child.returncode:
                    raise RuntimeError("video execution failed")
            except BaseException:
                self.stop(); raise

    def package(self, raw, directory):
        output = directory / "output.webm"
        started = time.monotonic()
        # Encode directly from MJPEG/PCM, preserving its full-range BT.601 colors.
        self.run(["ffmpeg", "-nostdin", "-v", "error", "-n", "-i", str(raw),
                  "-map", "0:v:0", "-map", "0:a:0", "-t", "5", "-c:v", "libsvtav1",
                  "-preset", "6", "-crf", "24", "-pix_fmt", "yuv420p10le", "-color_range", "pc",
                  "-colorspace", "bt470bg", "-svtav1-params", "level-of-parallelism=6",
                  "-c:a", "libopus", "-b:a", "96k", "-ar", "48000", "-ac", "2", str(output)], directory)
        conversion_seconds = round(time.monotonic() - started, 3)
        probe = json.loads(subprocess.check_output(["ffprobe", "-v", "error", "-count_frames",
            "-show_streams", "-show_format", "-of", "json", str(output)], timeout=30))
        video = next(s for s in probe["streams"] if s["codec_type"] == "video")
        audio = next(s for s in probe["streams"] if s["codec_type"] == "audio")
        if (video["width"], video["height"], video["r_frame_rate"], int(video["nb_read_frames"]), video["codec_name"], video["pix_fmt"], video.get("color_range")) != (480, 480, "24/1", 120, "av1", "yuv420p10le", "pc") or abs(float(probe["format"]["duration"]) - 5) > .01 or (audio["codec_name"], audio["channels"], int(audio["sample_rate"])) != ("opus", 2, 48000):
            raise RuntimeError("video output validation failed")
        if output.is_symlink() or not 0 < output.stat().st_size <= 64 * 1024**2:
            raise RuntimeError("video output exceeds size limit")
        self.run(["ffmpeg", "-nostdin", "-v", "error", "-i", str(output), "-f", "null", "-"], directory)
        return output, {"container": "webm", "videoCodec": "av1", "audioCodec": "opus", "crf": 24,
                        "preset": 6, "pixelFormat": "yuv420p10le", "audioBitrate": 96000,
                        "audioSampleRate": 48000, "conversionSeconds": conversion_seconds}

    def generate(self, value):
        if not self.lock.acquire(blocking=False): raise RuntimeError("video worker is occupied")
        try:
            directory = self.root / "work" / value["jobId"]
            directory.mkdir(mode=0o700, parents=True, exist_ok=False)
            prompt = directory / "prompt.txt"; prompt.write_text(value["prompt"]); prompt.chmod(0o600)
            raw = directory / "generated.avi"
            latent = directory / "latent.bin"
            env = {**os.environ, "GGML_CUDA_DISABLE_GRAPHS": "1", "OMP_NUM_THREADS": "16",
                   "LARM_H3_SAVE_LATENT": str(latent)}
            self.run(command(self.config, prompt, raw, value["seed"]), directory, env)
            validate_latent(latent)
            log = (directory / "engine.log").read_text(errors="replace")
            steps = re.findall(r"H3 Euler step (\d+)/4 finite=(\d+)/(\d+)", log)
            if steps != [(str(i), "832500", "832500") for i in range(1, 5)] or "two_time=1" not in log or "without step endpoint" in log:
                raise RuntimeError("video schedule validation failed")
            output, encoding = self.package(raw, directory)
            return {"modelRevision": self.config["modelRevision"], "engineSha256": self.config["engineSha256"], "quantization": "Q4_K_M",
                    "mimeType": "video/webm", "encoding": encoding, "bytes": output.stat().st_size, "sha256": sha256(output)}
        finally: self.lock.release()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1", choices=["127.0.0.1"])
    parser.add_argument("--port", type=int, default=8120)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--artifact-root", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    worker = Worker(load_config(args.config), args.artifact_root.resolve())

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args): pass
        def reply(self, code, value):
            data = json.dumps(value).encode()
            self.send_response(code); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data))); self.end_headers()
            try: self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError): pass
        def do_GET(self):
            self.reply(200, {"ready": not worker.closed.is_set()}) if self.path == "/health" else self.reply(404, {"error": "not_found"})
        def do_POST(self):
            if self.path != "/v1/generations": return self.reply(404, {"error": "not_found"})
            try:
                self.connection.settimeout(30)
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 32768: raise ValueError("invalid body length")
                value = validate_request(json.loads(self.rfile.read(length)))
            except (ValueError, TypeError, OSError): return self.reply(400, {"error": "invalid_request"})
            try: self.reply(200, worker.generate(value))
            except Exception: self.reply(503, {"error": "video_generation_failed"})

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    def stop(_signum, _frame):
        worker.stop(); threading.Thread(target=server.shutdown, daemon=True).start()
    signal.signal(signal.SIGINT, stop); signal.signal(signal.SIGTERM, stop)
    try: server.serve_forever()
    finally: worker.stop(); server.server_close()


if __name__ == "__main__": main()
