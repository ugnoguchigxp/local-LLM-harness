"""Reversible Miyabi base-model trial behind the existing OpenAI speech endpoint.

This trial uses the upstream model. The two Miyabi avatars use a separate,
locally trained checkpoint.

The legacy model/voice names are compatibility aliases for one synthetic B
preset. They do not select VOICEVOX speakers. Engines and weights stay external.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import os
from pathlib import Path
import selectors
import subprocess
import threading
import time
import uuid
import wave
from contextlib import asynccontextmanager
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field

MODEL = "miyabi-base-mf-trial"
VOICE = "miyabi-resonant-b"
RATE = 24000  # LARM's public raw-PCM contract is fixed at 24 kHz mono s16le.
logger = logging.getLogger(__name__)


def load_settings() -> dict:
    path = Path(os.environ["MIYABI_TRIAL_CONFIG"])
    settings = json.loads(path.read_text())
    if settings.get("schema_version") != 1:
        raise RuntimeError("Unsupported Miyabi trial configuration")
    if settings["steps"] != 4 or not 0.5 <= settings["duration_scale"] <= 1.5:
        raise RuntimeError("Invalid MeanFlow sampling configuration")
    if not 1 <= settings["threads"] <= 32:
        raise RuntimeError("Invalid worker thread count")
    if not -12 <= settings["pitch_semitones"] <= 12:
        raise RuntimeError("Invalid trial pitch")
    if not 1 <= settings["request_timeout_seconds"] <= 120:
        raise RuntimeError("Invalid worker timeout")
    if not 1 <= settings["max_audio_seconds"] <= 300:
        raise RuntimeError("Invalid output bound")
    return settings


class WorkerFailure(Exception):
    pass


class Worker:
    def __init__(self, settings: dict):
        self.settings = settings
        self.process = None
        self.selector = None
        self.buffer = bytearray()
        self.ready = None

    def start(self):
        self.stop()
        for key in ("binary", "model"):
            with Path(self.settings[key]).open("rb") as handle:
                digest = hashlib.file_digest(handle, "sha256").hexdigest() if hasattr(hashlib, "file_digest") else None
                if digest is None:
                    handle.seek(0)
                    hasher = hashlib.sha256()
                    for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                        hasher.update(chunk)
                    digest = hasher.hexdigest()
            if digest != self.settings[key + "_sha256"]:
                raise WorkerFailure(f"Pinned {key} checksum mismatch")
        self.process = subprocess.Popen(
            [self.settings["binary"], "worker", self.settings["model"],
             "--device", self.settings["device"], "--threads", str(self.settings["threads"])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            # Worker diagnostics go to the service journal, never an unread pipe.
            env={**os.environ, "SPEECH_NO_UPDATE_CHECK": "1"},
        )
        self.selector = selectors.DefaultSelector()
        self.selector.register(self.process.stdout, selectors.EVENT_READ)
        try:
            ready = self.message(time.monotonic() + 60)
            if ready.get("type") != "ready" or ready["model"]["sample_rate"] != 48000:
                raise WorkerFailure("Unexpected worker startup response")
            self.ready = ready
        except Exception:
            self.stop()
            raise

    def healthy(self):
        return self.ready is not None and self.process is not None and self.process.poll() is None

    def stop(self):
        self.ready = None
        if self.process is not None:
            if self.process.stdin:
                self.process.stdin.close()
            try:
                self.process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.process.terminate()
                try:
                    self.process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                    self.process.wait(timeout=2)
            if self.process.stdout:
                self.process.stdout.close()
            self.process = None
        if self.selector is not None:
            self.selector.close()
            self.selector = None
        self.buffer.clear()

    def message(self, deadline):
        while b"\n" not in self.buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.selector.select(remaining):
                raise WorkerFailure("Worker response timeout")
            chunk = os.read(self.process.stdout.fileno(), 65536)
            if not chunk:
                raise WorkerFailure("Worker exited")
            self.buffer.extend(chunk)
            if len(self.buffer) > 2 * 1024 * 1024:
                raise WorkerFailure("Worker protocol line too large")
        line, _, rest = self.buffer.partition(b"\n")
        self.buffer[:] = rest
        try:
            return json.loads(line)
        except (ValueError, UnicodeError) as error:
            raise WorkerFailure("Invalid worker protocol") from error

    def synthesize(self, text):
        if not self.healthy():
            self.start()
        request_id = uuid.uuid4().hex
        body = {"type": "synthesize", "id": request_id, "text": text, "voice": "none",
                "instructions": self.settings["caption"], "seed": self.settings["seed"],
                "steps": self.settings["steps"], "duration_scale": self.settings["duration_scale"]}
        deadline = time.monotonic() + self.settings["request_timeout_seconds"]
        chunks, size, first = [], 0, None
        started = time.perf_counter()
        try:
            self.process.stdin.write((json.dumps(body, ensure_ascii=False) + "\n").encode())
            self.process.stdin.flush()
            while True:
                message = self.message(deadline)
                if message.get("id") != request_id:
                    raise WorkerFailure("Worker request mismatch")
                if message.get("type") == "chunk":
                    pcm = base64.b64decode(message["pcm"], validate=True)
                    if len(pcm) % 2 or message.get("seq") != len(chunks):
                        raise WorkerFailure("Invalid PCM chunk")
                    size += len(pcm)
                    if size > self.settings["max_audio_seconds"] * 48000 * 2:
                        raise WorkerFailure("Worker output exceeded duration limit")
                    chunks.append(pcm)
                    if first is None:
                        first = time.perf_counter() - started
                elif message.get("type") == "progress":
                    # Long sampler/encoder work can report progress before PCM.
                    continue
                elif message.get("type") == "end":
                    if message.get("stop") != "complete" or not size or message.get("samples") * 2 != size:
                        raise WorkerFailure("Incomplete worker output")
                    return b"".join(chunks), first
                else:
                    raise WorkerFailure("Worker synthesis failed")
        except Exception as error:
            # Never reuse a pipe after timeout/cancellation/protocol failure.
            self.stop()
            raise WorkerFailure("Miyabi synthesis failed") from error


def process_audio(pcm: bytes, settings: dict, speed: float, pitch_scale: float) -> bytes:
    factor = 2 ** (settings["pitch_semitones"] / 12 + pitch_scale)
    filters = (f"rubberband=pitch={factor:.12f}:tempo={speed:.9f}:formant=preserved,"
               "aresample=24000,alimiter=limit=0.98:level=0:latency=1")
    result = subprocess.run(
        ["/usr/bin/ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error",
         "-f", "s16le", "-ar", "48000", "-ac", "1", "-i", "pipe:0",
         "-af", filters, "-ar", str(RATE), "-ac", "1", "-f", "s16le", "pipe:1"],
        input=pcm, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=settings["request_timeout_seconds"], check=True,
    )
    if not result.stdout or len(result.stdout) % 2:
        raise WorkerFailure("Invalid processed PCM")
    return result.stdout


class SpeechRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    model: str = "voicevox-core"
    input: str = Field(min_length=1, max_length=4096)
    voice: str = VOICE
    style: str | int | None = None
    response_format: Literal["wav", "pcm"] = "wav"
    speed: float = Field(default=1.0, ge=0.5, le=2.0)
    pitch_scale: float = Field(default=0.0, ge=-0.15, le=0.15)
    intonation_scale: float = Field(default=1.0, ge=1.0, le=1.0)
    stream: bool = False
    language: str | None = "ja"
    instruct: str | None = None


class BodyLimitMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] != "/v1/audio/speech":
            return await self.app(scope, receive, send)
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            data = message.get("body", b"")
            size += len(data)
            if size > 65536:
                return await JSONResponse({"detail": "request body too large"}, status_code=413)(scope, receive, send)
            chunks.append(data)
            if not message.get("more_body", False):
                break
        delivered = False

        async def bounded_receive():
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": b"".join(chunks), "more_body": False}
            return await receive()

        await self.app(scope, bounded_receive, send)


def voice_catalog(settings: dict) -> dict:
    controls = {"speed": {"minimum": 0.5, "maximum": 2, "default": 1},
                "pitch_scale": {"minimum": -0.15, "maximum": 0.15, "default": 0},
                "intonation_scale": {"minimum": 1, "maximum": 1, "default": 1}}
    voices = [{"id": VOICE, "name": VOICE,
               "display_name": "みやび（Miyabi）重厚な男性 B（+2.5半音・試用）",
               "speaker_uuid": VOICE, "language": "ja", "voice_presentation": "masculine",
               "default_style": "normal", "style_id": 0,
               "styles": [{"id": "normal", "display_name": "標準", "style_id": 0}],
               "capabilities": controls, "credit": "Miyabi base model trial B"}]
    legacy = settings.get("legacy_voice_catalog", {})
    for original in legacy.get("voices", []):
        voice = {**original, "display_name": original["display_name"] + "（みやび B・互換）",
                 "voice_presentation": "masculine", "capabilities": controls,
                 "credit": "Miyabi base model trial B; compatibility ID: " + original["id"],
                 "styles": [{**style, "display_name": style["display_name"] + "（互換・Bで合成）"}
                            for style in original["styles"]]}
        voices.append(voice)
    return {"default_voice": legacy.get("default_voice", VOICE), "voices": voices}


def compatible_styles(settings: dict, voice: str) -> set:
    accepted = {None, "normal", "ノーマル"}
    aliases = settings["legacy_voice_aliases"]
    if voice in aliases:
        accepted.update({aliases[voice], str(aliases[voice])})
    for original in settings.get("legacy_voice_catalog", {}).get("voices", []):
        names = {original["id"], original["name"], original["display_name"], original["speaker_uuid"]}
        names.update(str(style["style_id"]) for style in original["styles"])
        if voice in names:
            for style in original["styles"]:
                accepted.update({style["id"], style["display_name"], style["style_id"], str(style["style_id"])})
    return accepted


def create_app(settings_factory=load_settings, worker_factory=Worker, audio_processor=process_audio):
    lock = threading.Lock()

    @asynccontextmanager
    async def lifespan(application):
        settings = settings_factory()
        worker = worker_factory(settings)
        application.state.settings, application.state.worker = settings, worker
        stopped = threading.Event()

        def monitor():
            # A dead worker must recover even when LARM health-gates requests.
            while not stopped.wait(2):
                if not lock.acquire(blocking=False):
                    continue
                try:
                    if not worker.healthy():
                        worker.start()
                except Exception:
                    logger.warning("Miyabi worker recovery failed")
                finally:
                    lock.release()

        watcher = threading.Thread(target=monitor, name="miyabi-worker-monitor", daemon=True)
        try:
            worker.start()
            watcher.start()
            yield
        finally:
            stopped.set()
            if watcher.is_alive():
                watcher.join(timeout=65)
            worker.stop()
            application.state.worker = None

    application = FastAPI(title="Temporary Miyabi B speech provider", lifespan=lifespan)
    application.state.worker = None
    application.add_middleware(BodyLimitMiddleware)

    @application.get("/health")
    def health(fail_on_no_slot: bool = False):
        worker = application.state.worker
        ready = worker is not None and worker.healthy()
        busy = lock.locked()
        status = 200 if ready and not (busy and fail_on_no_slot) else 503
        return JSONResponse({"status": "busy" if busy and fail_on_no_slot else "healthy" if ready else "starting",
                             # LARM's optional health.model means public model, not
                             # the implementation behind a compatibility alias.
                             "backend": "miyabi-mf-speechcpp-vulkan-trial", "actual_model": MODEL,
                             "default_voice": voice_catalog(application.state.settings)["default_voice"] if worker else VOICE,
                             "actual_voice": VOICE, "sample_rate": RATE, "native_streaming": False, "busy": busy,
                             "compatibility_model": "voicevox-core", "worker_pid": worker.process.pid if ready else None,
                             "pitch_semitones": application.state.settings["pitch_semitones"] if worker else None},
                            status_code=status, headers={"Retry-After": "1"} if status == 503 else {})

    @application.get("/v1/models")
    def models():
        return {"object": "list", "data": [{"id": name, "object": "model", "owned_by": "local-miyabi-trial"}
                                           for name in [MODEL, "voicevox-core"]]}

    @application.get("/v1/audio/voices")
    def voices():
        if application.state.worker is None:
            raise HTTPException(503, "Miyabi is starting", headers={"Retry-After": "1"})
        return voice_catalog(application.state.settings)

    @application.post("/v1/audio/speech")
    def speech(request: SpeechRequest):
        if request.model not in {MODEL, "voicevox-core", "tts-1", "tts-1-hd"}:
            raise HTTPException(400, "Unsupported model")
        if request.stream:
            raise HTTPException(400, "This trial returns completed WAV/PCM; streaming is not supported")
        if request.language not in {None, "ja", "japanese", "Japanese"}:
            raise HTTPException(400, "This trial supports Japanese")
        if request.instruct:
            raise HTTPException(400, "This trial uses a fixed synthetic voice preset")
        if not request.input.strip():
            raise HTTPException(422, "Input must contain text")
        worker = application.state.worker
        if worker is None:
            raise HTTPException(503, "Miyabi is starting", headers={"Retry-After": "1"})
        settings = application.state.settings
        aliases = settings["legacy_voice_aliases"]
        if request.voice != VOICE and request.voice not in aliases:
            raise HTTPException(400, "Unknown voice; use miyabi-resonant-b")
        if request.style not in compatible_styles(settings, request.voice):
            raise HTTPException(400, "Unknown style for this compatibility voice")
        if not lock.acquire(blocking=False):
            raise HTTPException(429, "Miyabi provider is busy", headers={"Retry-After": "1"})
        started = time.perf_counter()
        try:
            pcm, first = worker.synthesize(request.input)
            pcm = audio_processor(pcm, settings, request.speed, request.pitch_scale)
        except (WorkerFailure, subprocess.SubprocessError, OSError):
            logger.warning("Miyabi request failed; input_length=%d", len(request.input))
            return JSONResponse({"error": {"code": "speech_provider_unavailable", "message": "Miyabi synthesis failed"}},
                                status_code=503, headers={"Retry-After": "1"})
        finally:
            lock.release()
        elapsed = time.perf_counter() - started
        logger.info("Miyabi completed input_length=%d native_first=%.3f total=%.3f audio=%.3f",
                    len(request.input), first, elapsed, len(pcm) / (RATE * 2))
        headers = {"X-Audio-Sample-Rate": str(RATE), "X-Audio-Sample-Format": "s16le",
                   "X-TTS-Backend": MODEL, "X-TTS-Voice": VOICE,
                   "Server-Timing": f"synthesis;dur={elapsed * 1000:.1f}"}
        if request.response_format == "pcm":
            return Response(pcm, media_type=f"audio/pcm;rate={RATE};channels=1;format=s16le", headers=headers)
        out = io.BytesIO()
        with wave.open(out, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(RATE)
            wav.writeframes(pcm)
        return Response(out.getvalue(), media_type="audio/wav", headers=headers)

    return application


app = create_app()
