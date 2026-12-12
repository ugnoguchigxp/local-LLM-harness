"""larm.embedding.v1 upstream, accessible only through the LARM gateway."""
import asyncio
from contextlib import asynccontextmanager, suppress
import itertools
import os
from pathlib import Path
import time
from typing import Literal

from fastapi import FastAPI, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator
from contract import DIMENSION
from engine import Engine

MAX_QUEUE = 32
REQUEST_TIMEOUT = 30


class EmbedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    texts: list[str] = Field(min_length=1, max_length=64)
    type: Literal["query", "passage"]
    normalize: Literal[True]
    priority: Literal["high", "normal", "low"]

    @field_validator("texts")
    @classmethod
    def validate_texts(cls, texts):
        if any(not text.strip() or len(text) > 1_000_000 for text in texts):
            raise ValueError("texts must contain nonempty strings of at most 1000000 characters")
        return [text.strip() for text in texts]


class WorkQueue:
    def __init__(self, engine):
        self.engine = engine
        self.queue = asyncio.PriorityQueue(maxsize=MAX_QUEUE)
        self.active = 0
        self.sequence = itertools.count()

    async def run(self):
        while True:
            _, _, body, future, created = await self.queue.get()
            try:
                if future.cancelled():
                    continue
                self.active = 1
                started = time.monotonic()
                vectors = []
                for text in body.texts:
                    if future.cancelled():
                        break
                    vectors.extend(await asyncio.to_thread(self.engine.embed, [text], body.type))
                if not future.done():
                    future.set_result({"embeddings": vectors, "dimension": DIMENSION, "count": len(vectors),
                                       "type": body.type, "normalize": True,
                                       "queueWaitMs": (started - created) * 1000,
                                       "encodeMs": (time.monotonic() - started) * 1000})
            except Exception:
                if not future.done():
                    future.set_exception(HTTPException(503, "embedding inference failed"))
            finally:
                self.active = 0
                self.queue.task_done()

    async def submit(self, body):
        future = asyncio.get_running_loop().create_future()
        try:
            self.queue.put_nowait(({"high": 0, "normal": 1, "low": 2}[body.priority],
                                   next(self.sequence), body, future, time.monotonic()))
        except asyncio.QueueFull:
            raise HTTPException(503, "embedding queue full", headers={"Retry-After": "1"}) from None
        try:
            return await asyncio.wait_for(future, timeout=REQUEST_TIMEOUT)
        except TimeoutError:
            # Running native inference retains the only execution slot until it really finishes.
            raise HTTPException(504, "embedding request timed out") from None


@asynccontextmanager
async def lifespan(app):
    engine = await asyncio.to_thread(Engine, os.environ.get("LARM_EMBEDDING_MODEL_ROOT",
                                    "/srv/ai/models/ruri-v3-130m-onnx-fp32-e3114c6e-v2"),
                                    Path(__file__).with_name("assets.json"))
    app.state.work = WorkQueue(engine)
    worker = asyncio.create_task(app.state.work.run())
    try:
        yield
    finally:
        await app.state.work.queue.join()
        worker.cancel()
        with suppress(asyncio.CancelledError):
            await worker


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/health")
def health(request: Request):
    work = request.app.state.work
    return {"ready": True, "service": "embeddingd", "modelLoaded": True,
            "activeRequests": work.active, "queueDepth": work.queue.qsize(),
            "maxConcurrentRequests": 1, "maxQueuedRequests": work.queue.maxsize,
            "queueTimeoutMs": REQUEST_TIMEOUT * 1000,
            "embeddingSpace": work.engine.space}


@app.post("/embed")
async def embed(request: Request, body: EmbedRequest):
    return await request.app.state.work.submit(body)
