#!/usr/bin/env python3
"""Demand-only Turbo GGUF provider; Control owns startup and worker shutdown."""
from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import math
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import urllib.request
import uuid
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MODEL = "qwen-image-2.1-turbo"
MODEL_SOURCE = "AtomicChat/Qwen-Image-2.1-Turbo-GGUF"
MODEL_REVISION = "bb25d06bc74119c12207243d68917951e6d9c232"
SIGMAS = [1.0, 0.978453, 0.95418, 0.926626, 0.89508, 0.845148, 0.704534, 0.414568, 0.0]


def open_generation_history(root: Path) -> sqlite3.Connection:
    root.mkdir(parents=True, mode=0o700, exist_ok=True)
    path = root / "generation.sqlite3"
    for candidate in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm"), Path(str(path) + "-journal")):
        if candidate.is_symlink():
            raise RuntimeError("image generation history must not use symlinks")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    db = sqlite3.connect(path, timeout=5)
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if version not in (0, 1):
            raise RuntimeError("unsupported image generation history version")
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("PRAGMA synchronous=FULL")
        db.execute("PRAGMA secure_delete=ON")
        db.execute("CREATE TABLE IF NOT EXISTS image_generations (artifact_id TEXT PRIMARY KEY NOT NULL, record_json TEXT NOT NULL)")
        db.execute("PRAGMA user_version=1")
        db.commit()
        return db
    except BaseException:
        db.close()
        raise


def sync_directory(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def available_bytes() -> int:
    for line in Path("/proc/meminfo").read_text().splitlines():
        if line.startswith("MemAvailable:"):
            return int(line.split()[1]) * 1024
    raise RuntimeError("cannot read available host memory")


class Provider:
    model_name = MODEL
    model_source = MODEL_SOURCE
    model_revision = MODEL_REVISION
    steps = 8
    alignment = 32
    sigmas = SIGMAS
    cfg_scale = 1.0

    def __init__(self, command: list[str], endpoint: str, artifact_root: Path) -> None:
        self.command, self.endpoint, self.artifact_root = command, endpoint, artifact_root
        self.child: subprocess.Popen | None = None
        self.generation_lock = threading.Lock()
        self.closed = threading.Event()

    def request(self, path: str, payload: dict | None = None) -> dict:
        if not path.startswith(("/v1/", "/sdcpp/v1/")) or "?" in path or "#" in path:
            raise RuntimeError("invalid engine response URL")
        req = urllib.request.Request(self.endpoint + path,
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=15) as response:
            encoded = response.read(64 * 1024 * 1024 + 1)
            if len(encoded) > 64 * 1024 * 1024:
                raise RuntimeError("engine response exceeds size limit")
            return json.loads(encoded)

    def start(self) -> None:
        self.closed.clear()
        # Never take ownership of an unrelated listener on the private port.
        import errno
        import socket
        from urllib.parse import urlparse
        address = urlparse(self.endpoint)
        def port_states() -> list[str]:
            return [fields[3]
                for table in ("/proc/net/tcp", "/proc/net/tcp6")
                for line in Path(table).read_text().splitlines()[1:]
                if (fields := line.split()) and int(fields[1].rsplit(":", 1)[1], 16) == address.port]
        with socket.socket() as probe:
            # sd-server uses SO_REUSEPORT on Linux. A REUSEADDR-only probe
            # cannot bind its TIME_WAIT sockets; do not enable REUSEPORT here,
            # since that would also allow sharing an unrelated live listener.
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                probe.bind((address.hostname, address.port))
            except OSError as error:
                states = []
                if error.errno == errno.EADDRINUSE:
                    states = port_states()
                # Only closed TCP connections may remain; LISTEN, active
                # connections, or an unexplained reservation still fail.
                if not states or any(state != "06" for state in states):
                    raise
        # Another media server uses this port with REUSEADDR, whereas
        # sd-server uses REUSEPORT. Its closed sockets can prevent the native
        # listener from binding even when the probe above accepts them.
        if "06" in port_states():
            with socket.socket() as fresh:
                fresh.bind((address.hostname, 0))
                port = fresh.getsockname()[1]
            index = self.command.index("--listen-port")
            self.command = [*self.command]
            self.command[index + 1] = str(port)
            self.endpoint = f"http://{address.hostname}:{port}"
        self.child = subprocess.Popen(self.command)
        deadline = time.monotonic() + 30
        while not self.ready():
            status = self.child.poll()
            if status is not None:
                raise RuntimeError(f"{self.model_name} engine exited before readiness (exit={status})")
            if time.monotonic() >= deadline:
                raise RuntimeError(f"{self.model_name} engine readiness timed out after 30 seconds")
            time.sleep(0.1)

    def ready(self) -> bool:
        if self.child is None or self.child.poll() is not None:
            return False
        try:
            self.request("/v1/models")
            return True
        except (OSError, ValueError):
            return False

    def close(self) -> None:
        self.closed.set()
        if getattr(self, "prompt_preparer", None) is not None:
            self.prompt_preparer.close()
        if self.child is not None and self.child.poll() is None:
            self.child.terminate()
            try:
                self.child.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait()

    def validate_request(self, request: dict) -> tuple:
        allowed = {"prompt", "model", "width", "height", "steps", "seed", "format"}
        if request.keys() - allowed:
            raise ValueError("unknown image request field")
        prompt = request.get("prompt")
        width, height = request.get("width", 512), request.get("height", 512)
        seed, output_format = request.get("seed", 0), request.get("format", "webp")
        if not isinstance(prompt, str) or not 1 <= len(prompt) <= 8192:
            raise ValueError("prompt must contain 1 to 8192 characters")
        if request.get("model", self.model_name) != self.model_name:
            raise ValueError("model must match the selected image service")
        if type(width) is not int or type(height) is not int or not 100 <= width <= 2048 or not 100 <= height <= 2048:
            raise ValueError("width and height must be integers from 100 to 2048")
        if type(request.get("steps", self.steps)) is not int or request.get("steps", self.steps) != self.steps:
            raise ValueError(f"{self.model_name} uses exactly {self.steps} steps")
        if type(seed) is not int or not 0 <= seed <= 2**53 - 1:
            raise ValueError("seed must be a non-negative safe integer")
        if output_format not in ("webp", "png"):
            raise ValueError("format must be webp or png")
        return prompt, width, height, seed, output_format

    def prepare_prompt(self, prompt: str, width: int, height: int) -> str:
        preparer = getattr(self, "prompt_preparer", None)
        return preparer.prepare(prompt) if preparer is not None else prompt

    def engine_dimensions(self, width: int, height: int) -> tuple[int, int]:
        area = getattr(self, "minimum_generation_area", 0)
        edge = getattr(self, "maximum_generation_edge", 2048)
        scale = max(1, min(math.sqrt(area / (width * height)), edge / max(width, height)))
        return tuple(math.ceil(value * scale / self.alignment) * self.alignment for value in (width, height))

    def generate_raw(self, prompt: str, engine_width: int, engine_height: int, seed: int) -> bytes:
        started = time.monotonic()
        sample_params = {"sample_method": "euler", "sample_steps": self.steps, "guidance": {"txt_cfg": self.cfg_scale}}
        if self.sigmas is not None:
            sample_params["custom_sigmas"] = self.sigmas
        job = self.request("/sdcpp/v1/img_gen", {
            "prompt": prompt, "width": engine_width, "height": engine_height, "seed": seed,
            "batch_count": 1, "output_format": "png", "preview": "none",
            "sample_params": sample_params,
        })
        while True:
            if self.closed.is_set() or self.child is None or self.child.poll() is not None:
                raise RuntimeError(f"{self.model_name} engine exited during generation")
            if available_bytes() < 16 * 1024**3:
                self.close()
                raise RuntimeError("generation stopped at the 16 GiB memory floor")
            if time.monotonic() - started > 850:
                self.close()
                raise RuntimeError("image generation timed out")
            result = self.request(job["poll_url"])
            if result["status"] == "completed":
                break
            if result["status"] in ("failed", "cancelled"):
                raise RuntimeError(f"{self.model_name} generation failed")
            time.sleep(0.2)
        return base64.b64decode(result["result"]["images"][0]["b64_json"], validate=True)

    def generate(self, request: dict) -> dict:
        prompt, width, height, seed, output_format = self.validate_request(request)
        if not self.generation_lock.acquire(blocking=False):
            raise RuntimeError("image provider is busy")
        history = None
        stage = None
        artifact_id = None
        recorded = published = False
        try:
            started = time.monotonic()
            self.generation_deadline = started + 850
            history = open_generation_history(self.artifact_root)
            prompt = self.prepare_prompt(prompt, width, height)
            # Preserve exact public dimensions after native model alignment.
            engine_width, engine_height = self.engine_dimensions(width, height)
            raw = self.generate_raw(prompt, engine_width, engine_height, seed)
            from PIL import Image
            with Image.open(io.BytesIO(raw)) as source:
                source.load()
                if source.size != (engine_width, engine_height):
                    raise RuntimeError("engine returned unexpected image dimensions")
                image = source.copy() if source.size == (width, height) else source.resize(
                    (width, height), Image.Resampling.LANCZOS)
            now = datetime.now(timezone.utc)
            artifact_id = f"image_{uuid.uuid4().hex}"
            directory = self.artifact_root / now.strftime("%Y") / now.strftime("%m") / artifact_id
            directory.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            stage = directory.with_name(f".{artifact_id}.tmp")
            stage.mkdir(mode=0o700, exist_ok=False)
            filename = f"image.{output_format}"
            target = stage / filename
            image.save(target, format=output_format.upper(), **({"quality": 80, "method": 4} if output_format == "webp" else {}))
            payload = target.read_bytes()
            metadata = {
                "id": artifact_id, "createdAt": now.isoformat(timespec="milliseconds").replace("+00:00", "Z"),
                "format": output_format, "mimeType": f"image/{output_format}", "file": filename,
                "width": width, "height": height, "hasAlpha": image.mode in ("RGBA", "LA"),
                "bytes": len(payload), "sha256": hashlib.sha256(payload).hexdigest(),
                "model": self.model_source, "modelRevision": self.model_revision, "seed": seed, "steps": self.steps,
            }
            metadata_path = stage / "metadata.json"
            metadata_path.write_text(json.dumps(metadata, ensure_ascii=False) + "\n")
            os.chmod(target, 0o600)
            os.chmod(metadata_path, 0o600)
            for path in (target, metadata_path):
                with path.open("rb") as saved:
                    os.fsync(saved.fileno())
            sync_directory(stage)
            inference = {"prompt": prompt, "width": engine_width, "height": engine_height,
                "seed": seed, "steps": self.steps, "sampler": "euler", "cfgScale": self.cfg_scale}
            if self.sigmas is not None:
                inference["sigmas"] = self.sigmas
            runtime = {"engine": Path(self.command[0]).name}
            preparer = getattr(self, "prompt_preparer", None)
            if preparer is not None and prompt != request["prompt"]:
                runtime.update(promptPreparationModelFile=Path(preparer.config["model"]).name,
                    promptPreparationModelSha256=preparer.config["modelSha256"],
                    promptPreparationEngineRevision=preparer.config["engineRevision"])
            for field, flag in (("diffusionModelFile", "--diffusion-model"), ("textEncoderFile", "--llm"), ("vaeFile", "--vae")):
                if flag in self.command and self.command.index(flag) + 1 < len(self.command):
                    runtime[field] = Path(self.command[self.command.index(flag) + 1]).name
            record = {"version": 1, "artifactId": artifact_id, "createdAt": metadata["createdAt"],
                "artifactSha256": metadata["sha256"], "request": request,
                "model": self.model_source, "modelRevision": self.model_revision, "inference": inference, "runtime": runtime}
            history.execute("INSERT INTO image_generations(artifact_id,record_json) VALUES(?,?)",
                (artifact_id, json.dumps(record, ensure_ascii=False)))
            history.commit()
            recorded = True
            # A published image always has a committed prompt, even if HTTP is interrupted.
            os.rename(stage, directory)
            published = True
            for parent in (directory.parent, directory.parent.parent, self.artifact_root):
                sync_directory(parent)
            return {"object": "image_generation", "status": "succeeded",
                "artifact": {**{k: v for k, v in metadata.items() if k != "file"},
                    "contentUrl": f"/v1/image-artifacts/{artifact_id}/content"},
                "durationMs": round((time.monotonic() - started) * 1000)}
        finally:
            try:
                if stage is not None and not published:
                    shutil.rmtree(stage, ignore_errors=True)
                if history is not None:
                    try:
                        if recorded and not published:
                            history.execute("DELETE FROM image_generations WHERE artifact_id=?", (artifact_id,))
                            history.commit()
                    finally:
                        history.close()
            finally:
                self.generation_lock.release()


class Handler(BaseHTTPRequestHandler):
    provider: Provider
    server_version = "larm-image/1"

    def respond(self, status: int, body: dict) -> None:
        encoded = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(encoded)))
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(encoded)

    def do_GET(self) -> None:
        if self.path != "/health":
            return self.respond(404, {"error": "not_found"})
        ready = self.provider.ready()
        # sd-server loads weights lazily on the first image; ready means accepting work.
        self.respond(200 if ready else 503, {"ready": ready, "model": self.provider.model_name,
            "busy": self.provider.generation_lock.locked()})

    def do_POST(self) -> None:
        if self.path != "/v1/generations":
            return self.respond(404, {"error": "not_found"})
        try:
            length = int(self.headers.get("content-length", "0"))
            if not 2 <= length <= 32 * 1024:
                raise ValueError("invalid request body size")
            request = json.loads(self.rfile.read(length))
            if not isinstance(request, dict):
                raise ValueError("request body must be an object")
            self.respond(200, self.provider.generate(request))
        except ValueError as error:
            self.respond(400, {"error": "invalid_request", "message": str(error)})
        except Exception as error:
            if getattr(error, "code", None) in ("image_model_unavailable", "image_resource_exhausted"):
                return self.respond(503, {"error": error.code, "message": str(error)})
            import traceback
            traceback.print_exc()
            self.respond(503, {"error": "generation_failed", "message": "image generation failed"})


def main() -> None:
    # Retain the historical executable name as an entry point to the shared worker.
    import importlib.util
    spec = importlib.util.spec_from_file_location("larm_image_router", Path(__file__).with_name("image-model-router.py"))
    router = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(router)
    router.main()


if __name__ == "__main__":
    main()
