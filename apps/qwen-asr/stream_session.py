"""Causal Japanese ASR. The caller owns the utterance and the send deadline."""
import asyncio
from dataclasses import dataclass
import json
import re
import threading

import numpy as np
from fastapi import WebSocketDisconnect

RATE = 16000
LIMIT = RATE*30
BLOCK = 512
PAUSE = BLOCK*5
INTERVAL = RATE*2


@dataclass
class Job:
    end: int
    voice: int
    correction: bool
    final: bool = False


class Turn:
    """All scheduling and publication stay on the event loop. Only decode is threaded."""
    def __init__(self, decoder, ident):
        self.decoder = decoder
        self.detector = decoder.detector()
        self.ident = ident
        self.audio = np.empty(LIMIT, dtype=np.float32)
        self.size = self.scanned = self.onset = self.voice = self.tick = 0
        self.held = self.cut = self.finishing = self.closed = False
        self.draft = []
        self.revision = self.regular = self.corrected = 0
        self.text = ""
        self.pending = self.running = None
        self.stop = threading.Event()
        self.changed = asyncio.Event()
        self.outbox = asyncio.Queue(maxsize=64)

    def enqueue(self, job):
        # Only one pending snapshot. Audio up to every newer position is retained.
        self.pending = job
        if job.correction and self.running and not self.running.correction and not self.cut:
            self.stop.set()
        self.changed.set()

    def feed(self, data):
        if self.finishing or not data or len(data) % 2 or len(data) > 65536:
            raise ValueError("invalid_audio")
        n = len(data)//2
        if self.size+n > LIMIT:
            raise ValueError("audio_too_long")
        self.audio[self.size:self.size+n] = np.frombuffer(data, dtype="<i2") / 32768.
        self.size += n
        while self.scanned+BLOCK <= self.size:
            pos = self.scanned+BLOCK
            voiced = self.detector.voiced(self.audio[self.scanned:pos])
            self.scanned = pos
            if not self.onset:
                if not voiced:
                    continue
                self.onset = self.voice = pos
                self.tick = pos+INTERVAL
            if voiced:
                if pos-self.voice > PAUSE:
                    if self.running and self.running.correction:
                        self.stop.set()
                    if self.pending and self.pending.correction:
                        self.pending = None
                self.voice = pos
                if self.held:
                    self.held = False
                    self.enqueue(Job(pos, self.voice, False))
            elif pos-self.voice == PAUSE:
                self.enqueue(Job(pos, self.voice, True))
            self.check_tick(pos)
        self.check_tick(self.size)

    def check_tick(self, pos):
        if self.onset and pos >= self.tick:
            if self.scanned > self.voice:
                self.held = True
            else:
                self.enqueue(Job(self.tick, self.voice, False))
            self.tick += INTERVAL

    def finish(self):
        if self.finishing:
            raise ValueError("invalid_state")
        self.finishing = True
        if not self.voice or self.corrected == self.voice:
            self.complete()
        elif self.pending and self.pending.correction and self.pending.voice == self.voice:
            self.pending.final = True
        elif self.running and self.running.correction and self.running.voice == self.voice:
            self.running.final = True
        else:
            self.enqueue(Job(self.size, self.voice, True, True))

    def complete(self):
        self.closed = True
        self.stop.set()
        self.changed.set()

    def publish(self, job, text, complete=False):
        if (self.closed or self.running is not job or "\ufffd" in text
                or (job.correction and job.voice != self.voice)):
            return
        if not complete and (len(text) < len(self.text) or text == self.text):
            return
        self.text = text
        self.revision += 1
        if self.outbox.full():
            # Messages are replacements, so a slow reader only needs the latest.
            while not self.outbox.empty():
                self.outbox.get_nowait()
        self.outbox.put_nowait(dict(type="correction" if complete and job.correction else "partial",
                                   id=self.ident, revision=self.revision, text=text,
                                   samples=job.end, language="Japanese"))

    async def worker(self):
        loop = asyncio.get_running_loop()
        while not self.closed:
            await self.changed.wait()
            self.changed.clear()
            if self.closed or self.pending is None:
                continue
            job = self.running = self.pending
            self.pending = None
            rollback = 5 if job.correction or self.regular >= 2 else len(self.draft)
            self.stop = threading.Event()
            audio = self.audio[max(0, self.onset-4096):job.end]
            def report(text, current=job):
                loop.call_soon_threadsafe(self.publish, current, text)
            result = await asyncio.to_thread(
                self.decoder.decode, audio, self.draft, rollback, job.correction, self.stop, report)
            if self.closed:
                return
            if result is None:
                self.running = None
                continue
            ids, text, ended = result
            if job.correction:
                if job.voice == self.voice and not self.stop.is_set():
                    if not ended:
                        raise ValueError("token_limit")
                    self.corrected = job.voice
                    self.cut = False
                    self.draft = ids
                    self.publish(job, text, True)
                    if job.final:
                        self.complete()
            else:
                self.regular += 1
                self.cut = not ended
                self.draft = ids
                self.publish(job, text, ended)
            self.running = None

    async def receive(self, ws):
        while not self.closed:
            message = await ws.receive()
            if message["type"] == "websocket.disconnect":
                raise WebSocketDisconnect()
            if message.get("bytes") is not None:
                self.feed(message["bytes"])
                continue
            command = control(message.get("text"))
            if command.get("id") != self.ident:
                raise ValueError("invalid_id")
            action = command.get("type")
            if action in ("cancel", "commit"):
                self.complete()
                return action
            if action != "finish":
                raise ValueError("invalid_state")
            self.finish()

    async def send(self, ws):
        while True:
            await ws.send_json(await self.outbox.get())
            self.outbox.task_done()

    async def run(self, ws):
        worker = asyncio.create_task(self.worker())
        receiver = asyncio.create_task(self.receive(ws))
        writer = asyncio.create_task(self.send(ws))
        try:
            finished, _ = await asyncio.wait([receiver, worker, writer], return_when=asyncio.FIRST_COMPLETED)
            for task in finished:
                task.result()
            if receiver.done() and receiver.result() == "cancel":
                await ws.send_json(dict(type="cancelled", id=self.ident))
                return
            if not receiver.done() or receiver.result() != "commit":
                await asyncio.wait_for(self.outbox.join(), 3)
            else:
                writer.cancel()
                await asyncio.gather(writer, return_exceptions=True)
            await ws.send_json(dict(type="done", id=self.ident, text=self.text, revision=self.revision,
                                    language="Japanese", corrected=bool(self.voice and self.voice == self.corrected)))
        finally:
            self.complete()
            receiver.cancel()
            writer.cancel()
            # The shared inference slot stays occupied until the GPU step has returned.
            await asyncio.gather(worker, receiver, writer, return_exceptions=True)


def control(raw):
    if not isinstance(raw, str) or len(raw) > 4096:
        raise ValueError("invalid_request")
    obj = json.loads(raw)
    if not isinstance(obj, dict):
        raise ValueError("invalid_request")
    return obj


class StreamSlot:
    """Share the HTTP lock. Only wait for a closed turn's last GPU step."""
    def __init__(self, inference_lock):
        self.lock = inference_lock
        self.current = None
        self.released = asyncio.Event()

    async def acquire(self, turn):
        if self.current is not None and self.current.closed:
            try:
                await asyncio.wait_for(self.released.wait(), 1)
            except TimeoutError:
                return False
        if not self.lock.acquire(blocking=False):
            return False
        self.released.clear()
        self.current = turn
        return True

    def release(self):
        self.current = None
        self.lock.release()
        self.released.set()


async def serve(ws, decoder, model_id, slot):
    await ws.accept()
    ident = ""
    locked = False
    try:
        start = control(await asyncio.wait_for(ws.receive_text(), 10))
        if not isinstance(start.get("id"), str) or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,128}", start["id"]):
            raise ValueError("invalid_id")
        ident = start["id"]
        if (start.get("type") != "start" or start.get("model") != model_id
                or start.get("sample_rate", RATE) != RATE or start.get("channels", 1) != 1
                or start.get("format", "s16le") != "s16le"
                or start.get("language", "ja") not in ("ja", "Japanese", "ja-JP")):
            raise ValueError("invalid_request")
        turn = Turn(decoder, ident)
        locked = await slot.acquire(turn)
        if not locked:
            await ws.send_json(dict(type="error", id=ident, code="busy"))
            return
        await ws.send_json(dict(type="ready", id=ident, model=model_id, language="Japanese",
                                sample_rate=RATE, channels=1, format="s16le", max_samples=LIMIT))
        async with asyncio.timeout(60):
            await turn.run(ws)
    except WebSocketDisconnect:
        return
    except (ValueError, TimeoutError) as exc:
        code = str(exc) if str(exc) in ("invalid_audio", "audio_too_long", "token_limit", "invalid_id",
                                       "invalid_state") else "invalid_request"
        await ws.send_json(dict(type="error", id=ident, code=code))
    finally:
        if locked:
            slot.release()
