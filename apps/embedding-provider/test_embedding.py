import asyncio
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch
import numpy as np
from fastapi import HTTPException
from pydantic import ValidationError
from contract import PREFIXES, digest, embedding_space
from embedding_api import EmbedRequest, WorkQueue
from engine import Engine


def body(text="本文", priority="normal"):
    return EmbedRequest(texts=[text], type="passage", normalize=True, priority=priority)


class ContractTest(unittest.TestCase):
    def test_invalid_requests(self):
        for changes in ({"texts": []}, {"texts": [""]}, {"texts": [" "]}, {"texts": [1]},
                        {"texts": ["x"] * 65}, {"type": "topic"}, {"normalize": False},
                        {"priority": "unknown"}, {"unknown": 1}):
            with self.subTest(changes=changes), self.assertRaises(ValidationError):
                EmbedRequest.model_validate({"texts": ["本文"], "type": "query", "normalize": True,
                                             "priority": "normal", **changes})

    def test_checksums_are_checked_before_loading(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for name in ("model.onnx", "tokenizer.json"):
                (root / name).write_bytes(b"fixture")
            files = [{"path": p.name, "bytes": p.stat().st_size, "sha256": digest(p)} for p in sorted(root.iterdir())]
            manifest = root / "assets.json"
            manifest.write_text(json.dumps({"files": files, "embeddingSpace": embedding_space(files)}))
            (root / "model.onnx").write_bytes(b"changed")
            with patch("engine.ort.InferenceSession") as load, self.assertRaisesRegex(ValueError, "checksum"):
                Engine(root, manifest)
            load.assert_not_called()

    def test_uses_correct_prefix_once_and_rejects_bad_outputs(self):
        class Tokenizer:
            def encode(self, text):
                seen.append(text)
                return type("Encoding", (), {"ids": [1, 2, 3]})()

        class Session:
            def run(self, outputs, inputs):
                self_test.assertEqual(inputs["input_ids"].tolist(), [[1, 2, 3]])
                return [vector]

        seen = []
        self_test = self
        engine = Engine.__new__(Engine)
        engine.tokenizer, engine.session = Tokenizer(), Session()
        vector = np.zeros((1, 512), dtype=np.float32)
        vector[0, 0] = 1
        for kind in PREFIXES:
            self.assertEqual(engine.embed(["本文"], kind)[0][0], 1)
            self.assertEqual(seen[-1], PREFIXES[kind] + "本文")
        for invalid in (np.zeros((1, 384)), np.zeros((1, 512)), np.full((1, 512), np.nan)):
            vector = invalid
            with self.assertRaises(ValueError):
                engine.embed(["本文"], "query")


class QueueTest(unittest.IsolatedAsyncioTestCase):
    async def test_priority_queue_and_cancelled_queued_request(self):
        calls = []

        class FakeEngine:
            def embed(self, texts, kind):
                calls.append(texts[0])
                return [[1.0] + [0.0] * 511]

        queue = WorkQueue(FakeEngine())
        low = asyncio.create_task(queue.submit(body("low", "low")))
        cancelled = asyncio.create_task(queue.submit(body("cancelled", "high")))
        high = asyncio.create_task(queue.submit(body("high", "high")))
        await asyncio.sleep(0)
        cancelled.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await cancelled
        worker = asyncio.create_task(queue.run())
        try:
            results = await asyncio.gather(low, high)
            self.assertEqual(calls, ["high", "low"])
            self.assertTrue(all(row["dimension"] == 512 and row["count"] == 1 for row in results))
            await queue.queue.join()
            self.assertEqual(queue.active, 0)
        finally:
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await worker

    async def test_timeout_does_not_release_native_inference_slot(self):
        started, release = threading.Event(), threading.Event()

        calls = []

        class FakeEngine:
            def embed(self, texts, kind):
                calls.extend(texts)
                started.set()
                release.wait(2)
                return [[1.0] + [0.0] * 511]

        queue = WorkQueue(FakeEngine())
        worker = asyncio.create_task(queue.run())
        try:
            with patch("embedding_api.REQUEST_TIMEOUT", 0.03):
                with self.assertRaises(HTTPException) as error:
                    await queue.submit(EmbedRequest(texts=["first", "must not execute"], type="passage",
                                                   normalize=True, priority="normal"))
            self.assertEqual(error.exception.status_code, 504)
            self.assertTrue(started.is_set())
            self.assertEqual(queue.active, 1)
            release.set()
            await queue.queue.join()
            self.assertEqual(queue.active, 0)
            self.assertEqual(calls, ["first"])
        finally:
            release.set()
            worker.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await worker


if __name__ == "__main__":
    unittest.main()
