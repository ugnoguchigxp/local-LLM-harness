"""Single-owner async transport for the two-step Miyabi worker."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import uuid
from fractions import Fraction
from pathlib import Path

import av
import numpy as np

MODEL = "miyabi-tts"
RATE = 24000
NATIVE_RATE = 48000
BINARY_SHA256 = "9aebee58867b99903c3833f32b86690be3ce1d75ef0259a36b6bd2e1f37a6fb8"
GGUF_NAME = "LARM-Miyabi-Daytrial-natural"
MODEL_SHA256 = "5de97a7ede8ddc205042bf9270f912f54a2c7652617c1b99c62e91c1a5ea0e9b"
CATALOG = json.loads((Path(__file__).resolve().parents[2] /
                      "benchmarks/tts/miyabi/avatars.json").read_text(encoding="utf-8"))
VOICES = CATALOG["avatars"]
DEFAULT = CATALOG["default"]
SPEED = CATALOG["playback_speed"]


class WorkerError(RuntimeError):
    pass


def checked(path: Path, expected: str) -> str:
    with path.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != expected:
            raise WorkerError(f"Unexpected asset checksum for {path.name}")
    return str(path)


def command(root: Path) -> list[str]:
    binary = checked(root / "build/speech", BINARY_SHA256)
    model = checked(root / "models/miyabi-full-q8_0.gguf", MODEL_SHA256)
    args = [binary, "worker", model, "--device", "Vulkan0", "--threads", "8"]
    for name, preset in VOICES.items():
        wav = checked(root / f"avatars/references/{name}.wav", preset["sha256"])
        args.extend(["--add-voice", f"{name}={wav}"])
    return args


class Playback:
    """One continuous atempo and resampling graph per phrase, including its tail."""
    def __init__(self, rate: int):
        graph = av.filter.Graph()
        self.source = graph.add_abuffer(sample_rate=NATIVE_RATE, format="s16", layout="mono",
                                        time_base=Fraction(1, NATIVE_RATE))
        self.sink = graph.add("abuffersink")
        graph.link_nodes(self.source, graph.add("atempo", str(SPEED)),
                         graph.add("aresample", f"{rate}:osf=s16"), self.sink)
        graph.configure()
        self.position = 0

    def push(self, pcm: bytes | None):
        for offset in range(0, len(pcm) if pcm is not None else 1, 2048):
            if pcm is None:
                self.source.push(None)
            else:
                samples = np.frombuffer(pcm[offset:offset + 2048], dtype="<i2")
                frame = av.AudioFrame.from_ndarray(samples.reshape(1, -1), format="s16", layout="mono")
                frame.sample_rate = NATIVE_RATE
                frame.time_base = Fraction(1, NATIVE_RATE)
                frame.pts = self.position
                self.position += frame.samples
                self.source.push(frame)
            while True:
                try:
                    out = self.sink.pull()
                except (av.error.BlockingIOError, av.error.EOFError):
                    break
                yield out.to_ndarray().tobytes()


class Worker:
    def __init__(self):
        self.process = None
        self.ready = False
        self.active = None

    def healthy(self):
        return self.ready and self.process is not None and self.process.returncode is None

    async def start(self):
        await self.stop()
        root = Path(os.environ.get("MIYABI_ROOT", "/srv/ai/experiments/miyabi"))
        args = await asyncio.to_thread(command, root)
        self.process = await asyncio.create_subprocess_exec(
            *args, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=2 * 1024**2,
            env={**os.environ, "SPEECH_NO_UPDATE_CHECK": "1", "IRODORI_MF_FUSE": "1",
                 "IRODORI_MF_FIRST": "8", "IRODORI_MF_BLOCK": "0", "IRODORI_MF_DEBUG_MASK": "0"})
        msg = await asyncio.wait_for(self.read(), 60)
        model = msg.get("model", {})
        if (msg.get("type") != "ready" or msg.get("protocol") != 4 or model.get("name") != GGUF_NAME
                or model.get("sample_rate") != NATIVE_RATE or model.get("weight_type") != "Q8_0"
                or {v["name"] for v in model.get("voices", [])} != {"none", *VOICES}):
            raise WorkerError("Unexpected worker protocol, model or voices")
        self.ready = True

    async def stop(self):
        self.ready = False
        self.active = None
        process, self.process = self.process, None
        if process is not None:
            if process.returncode is None:
                process.kill()
            await process.communicate()

    async def read(self):
        line = await self.process.stdout.readline()
        if not line.endswith(b"\n"):
            raise WorkerError("Worker terminated")
        msg = json.loads(line)
        if not isinstance(msg, dict) or (self.active and msg.get("id") != self.active):
            raise WorkerError("Invalid worker response")
        return msg

    async def send(self, **fields):
        self.process.stdin.write((json.dumps(dict(id=self.active, **fields), ensure_ascii=False) + "\n").encode())
        await self.process.stdin.drain()

    async def abort(self):
        """A request can finish concurrently with cancel. Drain its terminal before reuse."""
        if self.active is None:
            return
        try:
            async with asyncio.timeout(3):
                await self.send(type="cancel")
                while True:
                    event = await self.read()
                    if event.get("type") in {"end", "error", "cancelled"}:
                        self.active = None
                        return
        except Exception:
            await self.stop()

    async def synthesize(self, text: str, voice: str, rate: int):
        preset = VOICES[voice]
        playback = Playback(rate)
        self.active = uuid.uuid4().hex
        await self.send(type="synthesize", text=text, voice=voice, instructions=preset["instructions"],
                        steps=2, seed=preset["seed"], duration_scale=1.0)
        seq = size = 0
        while True:
            msg = await asyncio.wait_for(self.read(), 30)
            kind = msg.get("type")
            if kind == "progress":
                continue
            if kind == "end":
                self.active = None
                if not size or msg.get("stop") != "complete" or msg.get("samples") != size // 2:
                    raise WorkerError("Incomplete PCM")
                for chunk in playback.push(None):
                    yield chunk
                return
            if kind != "chunk" or seq != msg.get("seq"):
                if kind in {"cancelled", "error"}:
                    self.active = None
                raise WorkerError("Worker synthesis failed")
            pcm = base64.b64decode(msg["pcm"], validate=True)
            size += len(pcm)
            if not pcm or len(pcm) % 2 or size > 60 * 2 * NATIVE_RATE:
                raise WorkerError("Invalid native audio")
            seq += 1
            for chunk in playback.push(pcm):
                yield chunk
