import asyncio
import base64
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import wave

from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
import numpy as np

from miyabi_provider import create_app, Phrases
from miyabi_readings import learned_text, short_seed
import miyabi_worker
from miyabi_worker import LowPitchSmoother, PeriodicSmoother, Playback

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
        health = self.client.get("/health").json()
        self.assertEqual(health["sample_rate"], 24000)
        self.assertEqual(health["voices"], ["lady", "dandy", "maid"])
        cat = self.client.get("/v1/audio/voices?model=miyabi-tts").json()
        self.assertEqual(cat["default_voice"], "lady")
        self.assertEqual([v["id"] for v in cat["voices"]], health["voices"])
        self.assertEqual([v["voice_presentation"] for v in cat["voices"]],
                         ["feminine", "masculine", "feminine"])
        self.assertEqual(self.worker.calls, [])

    def test_avatar_names_are_independent_of_pinned_reference_filenames(self):
        root = Path("/miyabi")
        with patch.object(miyabi_worker, "checked", side_effect=lambda path, digest: str(path)) as check:
            args = miyabi_worker.command(root)
        for voice, filename in [("lady", "maid.wav"), ("dandy", "dandy.wav"), ("maid", "maid-bright.wav")]:
            path = root / "avatars/references" / filename
            check.assert_any_call(path, miyabi_worker.VOICES[voice]["sha256"])
            self.assertIn(f"{voice}={path}", args)

    def test_wave_and_stream_have_identical_pcm(self):
        for voice in ("lady", "dandy", "maid"):
            data = {"voice": voice, "input": "試験です。"}
            with wave.open(io.BytesIO(self.client.post(HTTP, json=data).content)) as wav:
                self.assertEqual((wav.getframerate(), wav.getsampwidth(), wav.getnchannels()), (24000, 2, 1))
                pcm = wav.readframes(wav.getnframes())
            for stream in [True, False]:
                res = self.client.post(HTTP, json={**data, "stream": stream, "response_format": "pcm"})
                self.assertEqual(res.content, pcm)
                self.assertEqual(res.headers["X-Audio-Sample-Rate"], "24000")
                self.assertEqual(res.headers["X-TTS-Voice"], voice)
            self.assertEqual(self.worker.calls[-1], ("試験です。", voice, 24000))

    def test_reading_map_requires_the_matching_checkpoint_and_digest(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with patch.object(miyabi_worker, "MODEL_SHA256", miyabi_worker.READING19B_SHA256):
                self.assertIsNone(miyabi_worker.load_readings(root))
            (root / "models").mkdir()
            (root / "models/miyabi-readings.json").write_text("{}", encoding="utf-8")
            with self.assertRaises(miyabi_worker.WorkerError):
                miyabi_worker.load_readings(root)

    def test_learned_phrases_and_explicit_elements(self):
        mapping = {"names": {"mixture of expart": "X", "expert": "Y", "hydrogen": "Z", "強化学習": "K"},
                   "symbols": {"H": "水素", "He": "ヘリウム", "In": "インジウム", "No": "ノーベリウム"}}
        text = "Mixture of Expartと強化学習、元素記号のHeとHydrogen。"
        for split in range(len(text) + 1):
            phrases = Phrases()
            parts = list(phrases.push(text[:split])) + list(phrases.push(text[split:], final=True))
            self.assertEqual([learned_text(p, mapping) for p in parts], ["XとK、", "元素記号のヘリウムとZ。"])
        for other in ["He In No H", "元素記号H2O", "元素記号のHE", "my_Hydrogen", "Expertise"]:
            self.assertEqual(learned_text(other, mapping), other)
        self.assertEqual(learned_text("元素記号はH。", mapping), "元素記号は水素。")
        self.assertNotIn("\ue100", learned_text("\ue100", mapping))
        self.assertEqual(learned_text("RLHF。", mapping), "アールエルエイチエフ。")
        self.assertEqual(short_seed("Mixture-of-Expertsです。", "lady"), 7)
        self.assertEqual(short_seed("Mixture of Expart。", "dandy"), 42)
        self.assertEqual(short_seed("Mixture of Expertです", "dandy"), 82)
        self.assertEqual(short_seed("Mixture of Experts", "maid"), 7)
        self.assertEqual(short_seed("anthoropicです。", "dandy"), 42)
        self.assertIsNone(short_seed("これはanthoropicです。", "dandy"))

    def test_voice_selection_is_per_utterance(self):
        with self.client.websocket_connect(SOCKET) as ws:
            for name, options in [("maid", {"voice": "maid"}), ("dandy", {"voice": "dandy"}), ("lady", {})]:
                ws.send_json({"type": "start", "id": name, **options})
                self.assertEqual(ws.receive_json()["voice"], name)
                ws.send_json({"type": "text", "id": name, "text": "おかえりなさいませ。"})
                ws.send_json({"type": "finish", "id": name})
                self.assertEqual(ws.receive_bytes() + ws.receive_bytes(), b"\x01\x02\x03\x04")
                self.assertEqual(ws.receive_json()["type"], "done")
                self.assertEqual(self.worker.calls[-1], ("おかえりなさいませ。", name, 24000))

    def test_retired_voice_is_rejected_before_synthesis(self):
        response = self.client.post(HTTP, json={"voice": "calm", "input": "こんにちは。"})
        self.assertEqual(response.status_code, 400)
        with self.client.websocket_connect(SOCKET) as ws:
            ws.send_json({"type": "start", "id": "a", "voice": "calm"})
            with self.assertRaises(WebSocketDisconnect) as closed:
                ws.receive_json()
            self.assertEqual(closed.exception.code, 1008)
        self.assertEqual(self.worker.calls, [])

    def test_invalid_requests_and_recovery(self):
        for fields in ({"stream": True}, {"stream": "false"}, {"pitch_scale": 0.1},
                       {"voice": "women"},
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

    def test_natural_reading_after_joining_text_deltas(self):
        text = "人数と滞在期間で大きく変わりますが、時間がかかります。"
        expected = ["人数と滞在期間で大きくかわりますが、", "時間がかかります。"]
        with patch.object(miyabi_worker, "MODEL_SHA256", miyabi_worker.NATURAL_SHA256):
            for split in range(len(text) + 1):
                phrases = Phrases()
                parts = list(phrases.push(text[:split])) + list(phrases.push(text[split:], final=True))
                self.assertEqual("".join(parts), text)
                self.assertEqual([miyabi_worker.synthesis_text(p) for p in parts], expected)
            for other in ("大きく変わりません。", "変わりますが、", "大きく変わり", "時間がかかりますが、",
                          "代わります。", "大きくかわります。"):
                self.assertEqual(miyabi_worker.synthesis_text(other), other)
        with patch.object(miyabi_worker, "MODEL_SHA256", "another-checkpoint"):
            self.assertEqual(miyabi_worker.synthesis_text(text), text)

    def test_guided_readings_after_joining_text_deltas(self):
        for digest in (miyabi_worker.LEXFIT_SHA256, miyabi_worker.DIALOGUE_SHA256):
            with patch.object(miyabi_worker, "MODEL_SHA256", digest):
                self.assertEqual(miyabi_worker.synthesis_text("CUDAです。"), "クーダです。")
                self.assertEqual(miyabi_worker.synthesis_text("温かい紅茶をお持ちしました。"),
                                 "温かい紅茶をお持ちしました。")
        text = "設定ファイルで大きく変わりますが、TCPの接続には時間がかかります。"
        phrases = Phrases()
        parts = [p for char in text for p in phrases.push(char)]
        parts.extend(phrases.push("", final=True))
        self.assertEqual([miyabi_worker.synthesis_text(p) for p in parts], [
            "設定ファイルで大きく変わりますが、", "ティーシーピーの接続には時間がかかります。",
        ])
        text = "macOSでTCP/IPとCUDAを試します。光回線と腸内細菌と熱伝導。"
        for split in range(len(text) + 1):
            phrases = Phrases()
            parts = list(phrases.push(text[:split])) + list(phrases.push(text[split:], final=True))
            self.assertEqual([miyabi_worker.synthesis_text(p) for p in parts], [
                "マックオーエスでティーシーピー/IPとクーダを試します。",
                "ヒカリカイセンとチョウナイサイキンとネツデンドウ。",
            ])
        other = "RTCP、TCPServer、use_CUDA、CUDA2、macOSX、ファイル形式、クーダ。"
        self.assertEqual(miyabi_worker.synthesis_text(other), other)
        with patch.object(miyabi_worker, "MODEL_SHA256", "another-checkpoint"):
            self.assertEqual(miyabi_worker.synthesis_text(text), text)

    def test_initialisms_after_joining_text_deltas(self):
        text = "このCVE-2026-1234はHTTPSとHTTPの両方です。"
        expected = "このシー・ブイ・イー-2026-1234はエイチティーティーピーエスとエイチティーティーピーの両方です。"
        for split in range(len(text) + 1):
            phrases = Phrases()
            parts = list(phrases.push(text[:split])) + list(phrases.push(text[split:], final=True))
            self.assertEqual(parts, [text])
            self.assertEqual(miyabi_worker.synthesis_text(parts[0]), expected)
        other = "XCVE、CVE2、CVEs、use_CVE、CVE_id、cve、HTTPServer、OSとDB、ACLとKPI、NLP、シー・ブイ・イー。"
        self.assertEqual(miyabi_worker.synthesis_text(other), other)
        for digest in (miyabi_worker.DIALOGUE_SHA256, miyabi_worker.LEXFIT_SHA256,
                       miyabi_worker.NATURAL_SHA256, "another-checkpoint"):
            with patch.object(miyabi_worker, "MODEL_SHA256", digest):
                self.assertEqual(miyabi_worker.synthesis_text(text), text)

    def test_initialism_readings_match_evaluated_inputs(self):
        corpus = Path(__file__).resolve().parents[2] / "benchmarks/tts/miyabi/corpus/ja-initialisms-eval.jsonl"
        rows = [json.loads(line) for line in corpus.read_text(encoding="utf-8").splitlines()]
        readings = {r["keyword"]: r["keyword_reading"] for r in rows if r["category"] == "practical"}
        self.assertEqual(len(readings), 100)
        readings["CVE"] = "シー・ブイ・イー"
        self.assertEqual(len(miyabi_worker.INITIALISMS), 49)
        self.assertLessEqual(miyabi_worker.INITIALISMS.keys(), readings.keys())
        for word, kana in readings.items():
            expected = kana if word in miyabi_worker.INITIALISMS else word
            self.assertEqual(miyabi_worker.synthesis_text(f"次は{word}です。"), f"次は{expected}です。")

    def test_voice_and_phrase_specific_readings(self):
        async def check():
            worker = miyabi_worker.Worker()
            worker.readings = {"names": {"hydrogen": "\ue100", "anthoropic": "\ue101"}, "symbols": {}}
            pcm = base64.b64encode(bytes(9600)).decode()
            for voice, guided_seed, normal_seed in (("lady", 81, 42), ("dandy", 82, 42), ("maid", 86, 42)):
                dandy = voice == "dandy"
                for text, spoken, steps, seed, scale in [
                    ("Hydrogenです。", "\ue100です。", {"lady": 4, "dandy": 2, "maid": 3}[voice],
                     43 if voice == "lady" else normal_seed, 1.0),
                    ("anthoropicです。", "\ue101です。", 3 if voice == "lady" else 4,
                     43 if voice == "maid" else normal_seed, 1.0),
                    ("TCPとHydrogen。", "ティーシーピーと\ue100。", 4, guided_seed, 1.10),
                    ("こんにちは。", "コンニチワ。" if dandy else "こんにちは。",
                     3, guided_seed if dandy else normal_seed, 1.0),
                    ("こんにちわ！", "コンニチワ！" if dandy else "こんにちわ！",
                     3, guided_seed if dandy else normal_seed, 1.0),
                    ("落ち着いた男性の声です。", "オチツイタ男性の声です。" if dandy else "落ち着いた男性の声です。",
                     3, normal_seed, 1.0),
                    ("わたくしは確認もせず景色の話に逸れてしまいました。",
                     "わたくしは確認モセズ景色の話に逸れてしまいました。" if dandy else
                     "わたくしは確認もせず景色の話に逸れてしまいました。",
                     4 if dandy else 3, normal_seed, 1.0),
                    ("予定を確認もせず約束してしまいました。", "予定を確認もせず約束してしまいました。",
                     2 if dandy else 3, normal_seed, 1.0),
                    ("わたくしは確認もせずに景色の話に逸れてしまいました。",
                     "わたくしは確認もせずに景色の話に逸れてしまいました。", 2 if dandy else 3, normal_seed, 1.0),
                    ("わたくしは確認もせず、景色の話に逸れてしまいました。",
                     "わたくしは確認もせず、景色の話に逸れてしまいました。", 2 if dandy else 3, normal_seed, 1.0),
                    ("海辺にお住まいだという情報を確認しました。",
                     "海辺にお住まいダトユー情報を確認しました。" if dandy else
                     "海辺にお住まいだという情報を確認しました。",
                     4 if dandy else 3, 43 if dandy else normal_seed, 1.0),
                    ("お住まいだという情報です。", "お住まいだという情報です。",
                     2 if dandy else 3, normal_seed, 1.0),
                    ("海辺にお住まいだという話です。", "海辺にお住まいだという話です。",
                     2 if dandy else 3, normal_seed, 1.0),
                    ("というご指摘については、", "というご指摘については、",
                     2 if dandy else 3, normal_seed, 1.0),
                    ("海辺にお住まいだという情報とTCP。", "海辺にお住まいだという情報とティーシーピー。",
                     4, guided_seed, 1.10),
                    ("TCPの設定を確認もせず接続してしまいました。",
                     "ティーシーピーの設定を確認もせず接続してしまいました。", 4, guided_seed, 1.10),
                    ("こんにちはとTCP。", "コンニチワとティーシーピー。" if dandy else "こんにちはとティーシーピー。",
                     4, guided_seed, 1.10),
                    ("CUDAを試す。", "クーダを試す。", 4, guided_seed, 1.10),
                    ("TCPとCVE。", "ティーシーピーとシー・ブイ・イー。", 4, guided_seed, 1.10),
                    ("CVEです。", "シー・ブイ・イーです。", 2 if voice == "dandy" else 3, normal_seed, 1.0),
                    ("通常の文です。", "通常の文です。", 2 if voice == "dandy" else 3, normal_seed, 1.0),
                ]:
                    replies = [
                        {"type": "chunk", "seq": 0, "pcm": pcm},
                        {"type": "end", "stop": "complete", "samples": 4800},
                    ]
                    with (
                        patch.object(miyabi_worker, "Playback", wraps=Playback) as playback,
                        patch.object(worker, "send") as send,
                        patch.object(worker, "read", side_effect=replies),
                    ):
                        self.assertTrue([chunk async for chunk in worker.synthesize(text, voice, 24000)])
                        smoother = playback.call_args.kwargs["smoother"]
                        if scale == 1.10:
                            self.assertIsNone(smoother)
                        else:
                            self.assertIs(type(smoother), LowPitchSmoother if voice == "dandy" else PeriodicSmoother)
                        send.assert_awaited_once_with(type="synthesize", text=spoken, voice=voice,
                            instructions=miyabi_worker.VOICES[voice]["instructions"],
                            steps=steps, seed=seed, duration_scale=scale)
        asyncio.run(check())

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


class PeriodicSmootherTests(unittest.TestCase):
    @staticmethod
    def render(pcm, stride, smoother_type=PeriodicSmoother):
        smoother = smoother_type()
        parts = [smoother.push(pcm[i:i + stride]) for i in range(0, len(pcm), stride)]
        return b"".join(parts) + smoother.push(None)

    def test_preserve_tail_and_chunk_independence(self):
        # Include the first correlation window boundary and a partial final hop.
        x = (12000 * np.sin(2 * np.pi * np.arange(24001) / 100)).astype("<i2")
        for cls in (PeriodicSmoother, LowPitchSmoother):
            first = cls.MAX_LAG + cls.HOP
            second = first + cls.HOP
            for samples in (0, 1, 239, 240, first - 1, first, first + 1, second - 1, second, second + 1, 1533, len(x)):
                with self.subTest(smoother=cls.__name__, samples=samples):
                    pcm = x[:samples].tobytes()
                    result = self.render(pcm, 122, cls)
                    self.assertEqual(len(result), len(pcm))
                    self.assertEqual(result, self.render(pcm, 48002, cls))

    def test_quiet_and_unvoiced_input_pass_through(self):
        rng = np.random.default_rng(42)
        for amplitude in (0, 32, 30000):
            x = rng.integers(-amplitude, amplitude + 1, 5000, dtype="<i2")
            for cls in (PeriodicSmoother, LowPitchSmoother):
                self.assertEqual(self.render(x.tobytes(), 614, cls), x.tobytes())

    def test_noisy_periodic_input(self):
        rng = np.random.default_rng(7)
        signal = 12000 * np.sin(2 * np.pi * np.arange(24000) / 96)
        pcm = (signal + rng.normal(0, 1800, len(signal))).astype("<i2").tobytes()
        smoother = PeriodicSmoother()
        first = smoother.push(pcm[:2400])
        self.assertTrue(first)
        y = np.frombuffer(first + smoother.push(pcm[2400:]) + smoother.push(None), dtype="<i2")
        self.assertLess(np.std(y - signal), 1500)
        self.assertEqual(np.argmax(np.abs(np.fft.rfft(y))), 250)

    def test_low_register_preserves_pitch_and_chunk_boundaries(self):
        rng = np.random.default_rng(21)
        signal = 12000 * np.sin(2 * np.pi * np.arange(24000) * 82 / 24000)
        pcm = (signal + rng.normal(0, 1800, len(signal))).astype("<i2").tobytes()
        result = self.render(pcm, 122, LowPitchSmoother)
        self.assertEqual(result, self.render(pcm, len(pcm), LowPitchSmoother))
        y = np.frombuffer(result, dtype="<i2")
        self.assertLess(np.std(y - signal), 1500)
        self.assertEqual(np.argmax(np.abs(np.fft.rfft(y))), 82)
