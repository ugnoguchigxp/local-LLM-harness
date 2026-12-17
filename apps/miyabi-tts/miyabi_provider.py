"""Resident Miyabi provider. Bind only to loopback behind the LARM Gateway."""
from __future__ import annotations

import asyncio
import io
import logging
import wave
from contextlib import asynccontextmanager, suppress
from typing import Literal

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError

from miyabi_worker import DEFAULT, MODEL, RATE, SPEED, VOICES, Worker, WorkerError

MAX_TEXT = 4096
MAX_BYTES = 65536
MAX_AUDIO_SECONDS = 300
TIMEOUT = 30
logger = logging.getLogger(__name__)


class Message(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


class Options(Message):
    model: Literal["miyabi-tts"] = MODEL
    voice: Literal["lady", "dandy", "maid", "calm"] = DEFAULT
    speed: float = Field(default=SPEED, ge=SPEED, le=SPEED)
    pitch_scale: float = Field(default=0, ge=0, le=0)
    intonation_scale: float = Field(default=1, ge=1, le=1)
    language: Literal["ja", "japanese", "Japanese"] | None = None
    style: Literal["normal"] | None = None


class Speech(Options):
    input: str = Field(min_length=1, max_length=MAX_TEXT)
    response_format: Literal["wav", "pcm"] = "wav"
    stream: bool = False


class Event(Message):
    id: str = Field(pattern=r"^[a-zA-Z0-9._-]{1,128}$")


class Start(Event, Options):
    type: Literal["start"]
    sample_rate: Literal[24000] = RATE


class Text(Event):
    type: Literal["text"]
    text: str = Field(min_length=1, max_length=MAX_TEXT)


class Control(Event):
    type: Literal["flush", "finish", "cancel"]


events = TypeAdapter(Start | Text | Control)


def catalog():
    controls = {key: {"default": value, "minimum": value, "maximum": value}
                for key, value in (("speed", SPEED), ("pitch_scale", 0), ("intonation_scale", 1))}
    return {"default_voice": DEFAULT, "voices": [
        {"id": name, "name": name, "display_name": name, "language": "ja",
         "voice_presentation": preset["voice_presentation"],
         "styles": [{"id": "normal", "display_name": "標準"}], "capabilities": controls}
        for name, preset in VOICES.items()]}


class Phrases:
    """Buffer partial words and quotes. Bound even unpunctuated input."""
    def __init__(self):
        self.pending = ""
        self.depth = 0

    def push(self, text, final=False):
        for char in text:
            self.pending += char
            if char in "「『（(【":
                self.depth += 1
            elif char in "」』）)】":
                self.depth = max(0, self.depth - 1)
            if ((not self.depth and (char in "。！？!?\n" or
                                     (char in "、，" and len(self.pending) >= 6)))
                    or len(self.pending) >= 96):
                phrase, self.pending = self.pending.strip(), ""
                if phrase and phrase.strip("。！？!?、，"):
                    yield phrase
        if final:
            phrase, self.pending, self.depth = self.pending.strip(), "", 0
            if phrase:
                yield phrase


class Provider:
    def __init__(self, worker):
        self.worker = worker
        self.busy = False

    def claim(self):
        if not self.worker.healthy():
            return "unavailable"
        if self.busy:
            return "busy"
        self.busy = True

    async def release(self):
        try:
            await self.worker.abort()
        finally:
            self.busy = False

    async def recover(self):
        while True:
            await asyncio.sleep(2)
            if not self.busy and not self.worker.healthy():
                try:
                    await self.worker.start()
                except Exception:
                    await self.worker.stop()
                    logger.exception("Miyabi worker recovery failed")

    async def audio(self, phrases, voice, rate):
        size = 0
        async with asyncio.timeout(180):
            async for phrase in phrases:
                async for chunk in self.worker.synthesize(phrase, voice, rate):
                    size += len(chunk)
                    if size > MAX_AUDIO_SECONDS * rate * 2:
                        raise WorkerError("Output limit exceeded")
                    yield chunk
        if not size:
            raise WorkerError("Empty output")


def failure(code, status):
    return JSONResponse({"error": {"code": code, "message": code}}, status_code=status,
                        headers={"Retry-After": "1"} if status in {429, 503} else {})


async def cancel(task):
    task.cancel()
    with suppress(asyncio.CancelledError):
        await task


class AudioResponse(Response):
    """Watch disconnects even during the first chunk and non-streaming assembly."""
    def __init__(self, provider, request):
        super().__init__()
        self.provider, self.request = provider, request

    async def __call__(self, scope, receive, send):
        if issue := self.provider.claim():
            return await failure(issue, 429 if issue == "busy" else 503)(scope, receive, send)

        async def disconnected():
            while (await receive())["type"] != "http.disconnect":
                pass

        watcher = asyncio.create_task(disconnected())
        output = asyncio.create_task(self.respond(scope, receive, send))
        try:
            await asyncio.wait((watcher, output), return_when=asyncio.FIRST_COMPLETED)
        finally:
            try:
                await cancel(watcher)
                await cancel(output)
            finally:
                await self.provider.release()

    async def respond(self, scope, receive, send):
        req = self.request
        headers = {"X-Audio-Sample-Rate": str(RATE), "X-Audio-Sample-Format": "s16le",
                   "X-TTS-Backend": MODEL, "X-TTS-Voice": req.voice, "Cache-Control": "no-store"}
        pcm_type = f"audio/pcm;rate={RATE};channels=1;format=s16le"
        started = False

        async def phrases():
            for phrase in Phrases().push(req.input, final=True):
                yield phrase

        try:
            data = bytearray()
            async for chunk in self.provider.audio(phrases(), req.voice, RATE):
                if req.stream:
                    if not started:
                        raw = Response(headers=headers, media_type=pcm_type).headers
                        del raw["content-length"]
                        await send({"type": "http.response.start", "status": 200, "headers": raw.raw})
                        started = True
                    await send({"type": "http.response.body", "body": chunk, "more_body": True})
                else:
                    data.extend(chunk)
            if started:
                await send({"type": "http.response.body", "body": b""})
                return
            body, mime = bytes(data), pcm_type
            if req.response_format == "wav":
                out = io.BytesIO()
                with wave.open(out, "wb") as wav:
                    wav.setparams((1, 2, RATE, 0, "NONE", "not compressed"))
                    wav.writeframes(body)
                body, mime = out.getvalue(), "audio/wav"
            await Response(body, headers=headers, media_type=mime)(scope, receive, send)
        except Exception as error:
            if started:
                # Abort HTTP framing. A JSON error or a clean EOF would corrupt the stream.
                raise WorkerError("Interrupted audio stream") from error
            await failure("speech_provider_unavailable", 503)(scope, receive, send)


class Utterance:
    def __init__(self, start, socket, provider):
        self.start, self.socket, self.provider = start, socket, provider
        self.buffer = Phrases()
        self.pending = asyncio.Queue()
        self.count = 0
        self.finishing = False

    async def phrases(self):
        while (phrase := await asyncio.wait_for(self.pending.get(), TIMEOUT)) is not None:
            yield phrase

    def append(self, event):
        text = event.text if isinstance(event, Text) else ""
        self.count += len(text)
        if self.count > MAX_TEXT:
            return "input_too_long"
        if self.finishing or "\0" in text:
            return "invalid_state"
        for phrase in self.buffer.push(text, final=event.type in ("flush", "finish")):
            self.pending.put_nowait(phrase)
        if event.type == "finish":
            self.finishing = True
            self.pending.put_nowait(None)

    async def play(self):
        total = 0
        try:
            async for pcm in self.provider.audio(self.phrases(), self.start.voice, self.start.sample_rate):
                await asyncio.wait_for(self.socket.send_bytes(pcm), 5)
                total += len(pcm) // 2
            return {"type": "done", "samples": total}
        except TimeoutError:
            return {"type": "error", "code": "timeout"}
        except Exception:
            return {"type": "error", "code": "synthesis_failed"}


async def dialogue(socket: WebSocket, provider):
    await socket.accept()
    current = play = None
    receive = asyncio.create_task(socket.receive())

    async def end(result):
        nonlocal current, play
        identifier = current.start.id
        await cancel(play)
        current = play = None
        await provider.release()
        await socket.send_json({"id": identifier, **result})

    try:
        while True:
            done, _ = await asyncio.wait([receive, play] if play else [receive],
                                         timeout=60, return_when=asyncio.FIRST_COMPLETED)
            if not done:
                return await socket.close(1000)
            if play in done:
                await end(play.result())
            if receive not in done:
                continue
            message = receive.result()
            if message["type"] == "websocket.disconnect":
                return
            receive = asyncio.create_task(socket.receive())
            raw = message.get("text")
            if not raw or len(raw.encode()) > MAX_BYTES:
                return await socket.close(1009 if raw else 1003)
            try:
                event = events.validate_json(raw)
            except ValidationError:
                return await socket.close(1008, "invalid message")
            if isinstance(event, Start):
                if current or (issue := provider.claim()):
                    await socket.send_json({"type": "error", "id": event.id,
                                            "code": "busy" if current else issue})
                    continue
                current = Utterance(event, socket, provider)
                play = asyncio.create_task(current.play())
                await socket.send_json({"type": "ready", "id": event.id, "model": MODEL, "voice": event.voice,
                                        "speed": SPEED, "sample_rate": event.sample_rate,
                                        "format": "s16le", "channels": 1})
            elif current is None or current.start.id != event.id:
                await socket.send_json({"type": "error", "id": event.id, "code": "unknown_id"})
            elif event.type == "cancel":
                await end({"type": "cancelled"})
            elif issue := current.append(event):
                await end({"type": "error", "code": issue})
    except (WebSocketDisconnect, OSError):
        pass
    finally:
        try:
            await cancel(receive)
        finally:
            if play is not None:
                await cancel(play)
                await provider.release()


def create_app(worker_factory=Worker):
    provider = Provider(worker_factory())

    @asynccontextmanager
    async def lifespan(app):
        try:
            await provider.worker.start()
            monitor = asyncio.create_task(provider.recover())
            try:
                yield
            finally:
                await cancel(monitor)
        finally:
            await provider.worker.stop()

    app = FastAPI(title="Miyabi", lifespan=lifespan)

    @app.get("/health")
    async def health(fail_on_no_slot: bool = False):
        ready = provider.worker.healthy()
        busy = provider.busy and fail_on_no_slot
        return JSONResponse({"status": "starting" if not ready else "busy" if busy else "healthy",
                             "model": MODEL, "default_voice": DEFAULT, "voices": list(VOICES),
                             "sample_rate": RATE, "native_streaming": True, "busy": provider.busy},
                            status_code=200 if ready and not busy else 503)

    @app.get("/v1/models")
    async def models():
        return {"object": "list", "data": [{"id": MODEL, "object": "model", "owned_by": "local"}]}

    @app.get("/v1/audio/voices")
    async def voices(model: str = MODEL):
        return catalog() if model == MODEL else failure("unsupported_model", 400)

    @app.post("/v1/audio/speech")
    async def speech(request: Request):
        data = bytearray()
        async for block in request.stream():
            if len(data) + len(block) > MAX_BYTES:
                return failure("request_too_large", 413)
            data.extend(block)
        try:
            req = Speech.model_validate_json(data)
        except ValidationError:
            return failure("invalid_request", 400)
        if not req.input.strip() or "\0" in req.input or (req.stream and req.response_format != "pcm"):
            return failure("invalid_request", 400)
        return AudioResponse(provider, req)

    @app.websocket("/v1/audio/speech/stream")
    async def stream(socket: WebSocket):
        if socket.headers.get("origin"):
            return await socket.close(1008)
        await dialogue(socket, provider)

    return app


app = create_app()
