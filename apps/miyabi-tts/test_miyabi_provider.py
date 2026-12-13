import asyncio
import io
import unittest
import wave

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
import numpy as np

from miyabi_provider import create_app, Phrases
from miyabi_worker import Playback

HTTP = "/v1/audio/speech"
SOCKET = HTTP + "/stream"


class Fake:
    def __init__(self):
        self.started = False
        self.calls = []
        self.aborted = 0
        self.running = False

    async def start(self):
        self.started = True

    def healthy(self):
        return self.started

    async def stop(self):
        self.started = False

    async def abort(self):
        if self.running:
            self.aborted += 1
        self.running = False

    async def synthesize(self, text, voice, rate):
        self.calls.append((text, voice, rate))
        self.running = True
        if text == "エラー":
            raise RuntimeError("private worker details")
        yield b"\x01\x02"
        if text == "中断。":
            await asyncio.sleep(60)
        yield b"\x03\x04"
        self.running = False


class MiyabiTest(unittest.TestCase):
    def setUp(self):
        self.worker = Fake()
        self.client = self.enterContext(TestClient(create_app(lambda: self.worker)))

    def test_catalog_and_health_do_not_synthesize(self):
        self.assertEqual(self.client.get("/health").json()["sample_rate"], 24000)
        cat = self.client.get("/v1/audio/voices?model=miyabi-tts").json()
        self.assertEqual(cat["default_voice"], "lady")
        self.assertEqual([v["id"] for v in cat["voices"]], ["lady", "dandy"])
        self.assertEqual(self.worker.calls, [])

    def test_wave_and_stream_have_identical_pcm(self):
        for voice in ("lady", "dandy"):
            data = {"voice": voice, "input": "試験です。"}
            with wave.open(io.BytesIO(self.client.post(HTTP, json=data).content)) as wav:
                self.assertEqual((wav.getframerate(), wav.getsampwidth(), wav.getnchannels()), (24000, 2, 1))
                pcm = wav.readframes(wav.getnframes())
            for stream in [True, False]:
                res = self.client.post(HTTP, json={**data, "stream": stream, "response_format": "pcm"})
                self.assertEqual(res.content, pcm)
                self.assertEqual(res.headers["X-Audio-Sample-Rate"], "24000")
            self.assertEqual(self.worker.calls[-1], ("試験です。", voice, 24000))

    def test_invalid_requests_and_recovery(self):
        for fields in ({"stream": True}, {"stream": "false"}, {"pitch_scale": 0.1},
                       {"speed": 1}, {"voice": "male"}, {"style": "expressive"}, {"sample_rate": 48000},
                       {"input": "a" * 4097}, {"input": " "}, {"model": "voicevox-core"}):
            self.assertEqual(self.client.post(HTTP, json={"input": "こんにちは", **fields}).status_code, 400)
        self.assertEqual(self.client.post(HTTP, content=b"a" * 65537).status_code, 413)
        error = self.client.post(HTTP, json={"input": "エラー", "response_format": "pcm", "stream": True})
        self.assertEqual(error.status_code, 503)
        self.assertNotIn("private", error.text)
        self.assertEqual(self.client.post(HTTP, json={"input": "復旧"}).status_code, 200)

    def test_duplex_cancel_flush_reuse_and_shared_slot(self):
        with self.client.websocket_connect(SOCKET) as ws:
            self.assertEqual(self.client.post(HTTP, json={"input": "待機"}).status_code, 200)
            ws.send_json({"type": "start", "id": "a"})
            self.assertEqual(ws.receive_json()["sample_rate"], 24000)
            self.assertEqual(self.client.post(HTTP, json={"input": "競合"}).status_code, 429)
            self.assertEqual(self.client.get("/health?fail_on_no_slot=true").status_code, 503)
            ws.send_json({"type": "text", "id": "a", "text": "中断。"})
            self.assertEqual(ws.receive_bytes(), b"\x01\x02")
            ws.send_json({"type": "cancel", "id": "a"})
            self.assertEqual(ws.receive_json(), {"type": "cancelled", "id": "a"})
            self.assertEqual(self.worker.aborted, 1)
            ws.send_json({"type": "start", "voice": "dandy", "id": "b"})
            self.assertEqual(ws.receive_json()["voice"], "dandy")
            ws.send_json({"type": "text", "id": "b", "text": "まだ"})
            ws.send_json({"type": "flush", "id": "b"})
            self.assertEqual(ws.receive_bytes() + ws.receive_bytes(), b"\x01\x02\x03\x04")
            ws.send_json({"type": "finish", "id": "b"})
            self.assertEqual(ws.receive_json(), {"type": "done", "id": "b", "samples": 2})

    def test_duplex_limits_and_disconnect(self):
        with self.client.websocket_connect(SOCKET) as ws:
            ws.send_json({"type": "start", "id": "a", "sample_rate": 48000})
            with self.assertRaises(WebSocketDisconnect):
                ws.receive_json()
        with self.client.websocket_connect(SOCKET) as ws:
            ws.send_json({"type": "start", "id": "b"})
            ws.receive_json()
            ws.send_json({"type": "text", "id": "b", "text": "短い"})
            ws.send_json({"type": "text", "id": "b", "text": "あ" * 4096})
            self.assertEqual(ws.receive_json()["code"], "input_too_long")
            ws.send_json({"type": "start", "id": "c"})
            ws.receive_json()
        self.assertEqual(self.client.get("/health?fail_on_no_slot=true").status_code, 200)

    def test_quoted_speech_and_tempo(self):
        phrases = Phrases()
        self.assertEqual(list(phrases.push("彼は「いま。")), [])
        self.assertEqual(list(phrases.push("」と言った。")), ["彼は「いま。」と言った。"])
        pcm = (np.sin(np.arange(48000) * 2 * np.pi * 440 / 48000) * 15000).astype("<i2").tobytes()
        graph = Playback(24000)
        blocks = [chunk for i in range(0, len(pcm), 7680) for chunk in graph.push(pcm[i:i + 7680])]
        self.assertGreater(len(blocks), 1)
        result = b"".join(blocks) + b"".join(graph.push(None))
        self.assertAlmostEqual(len(result) / 48000, 1 / 1.4, delta=.03)
