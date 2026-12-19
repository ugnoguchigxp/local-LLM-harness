"""Single-owner async transport for the Miyabi worker."""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import uuid
from fractions import Fraction
from pathlib import Path

import av
import numpy as np
from miyabi_readings import learned_text, short_seed

MODEL = "miyabi-tts"
RATE = 24000
NATIVE_RATE = 48000
BINARY_SHA256 = "9aebee58867b99903c3833f32b86690be3ce1d75ef0259a36b6bd2e1f37a6fb8"
GGUF_NAME = "LARM-Miyabi-Daytrial-names19ml"
NATURAL_SHA256 = "5de97a7ede8ddc205042bf9270f912f54a2c7652617c1b99c62e91c1a5ea0e9b"
LEXFIT_SHA256 = "ed24733a70621a5252d3735cbf6a06460d636d3e2d162f6723c29e0f1fd6d09f"
DIALOGUE_SHA256 = "5d12969ec68030a4a7f68ce144f682b70fe82877610ccb508ffebeca339ed776"
INITIALISMS_SHA256 = "29cba66502fe1b01ea2a7cef464df486b3e827662befc1d1e250047d78c59c80"
READING19_SHA256 = "0a2d0a050a7f8d781e53b636c205cf9ffbdafbed145b4e159d710730b7e804eb"
READING19B_SHA256 = "b9e82fc9764125b05ac034a326ecb52c62e117d724aee700b91bd7a02d6fbeb9"
NAMES19ML_SHA256 = "84bccb95bdf0a5eb193d39ba6c7ade7576a1c2fb07483375e360db9afb3eec98"
NAME_MAP_SHA256 = "6dc91472aee5caf6cb652bbd0c45c152428e5ee76a58d1390c1457a2a8b4f4f8"
MODEL_SHA256 = NAMES19ML_SHA256
DATOYU_MODELS = {READING19B_SHA256, NAMES19ML_SHA256}
MOSEZU_MODELS = {READING19_SHA256, *DATOYU_MODELS}
INITIALISM_MODELS = {INITIALISMS_SHA256, *MOSEZU_MODELS}
DIALOGUE_MODELS = {DIALOGUE_SHA256, *INITIALISM_MODELS}
GUIDED_MODELS = {LEXFIT_SHA256, *DIALOGUE_MODELS}
CATALOG = json.loads((Path(__file__).resolve().parents[2] /
                      "benchmarks/tts/miyabi/avatars.json").read_text(encoding="utf-8"))
VOICES = CATALOG["avatars"]
DEFAULT = CATALOG["default"]
SPEED = CATALOG["playback_speed"]

# Only apply the measured four-step settings to phrases with these spellings.
READINGS = {
    "TCP": "ティーシーピー",
    "macOS": "マックオーエス",
    "光回線": "ヒカリカイセン",
    "腸内細菌": "チョウナイサイキン",
    "CUDA": "クーダ",
    "熱伝導": "ネツデンドウ",
}
# ASCII word boundaries allow Japanese particles while excluding identifiers like RTCP.
READING_PATTERN = re.compile("|".join(
    rf"(?a:\b{re.escape(word)}\b)" if word.isascii() else re.escape(word)
    for word in READINGS
))

# These spellings were evaluated with the ordinary voice settings. ACL and KPI
# use their trained embeddings instead. Leave other spellings and IDs intact.
INITIALISMS = {
    "BI": "ビーアイ",
    "BLE": "ビーエルイー",
    "CDN": "シーディーエヌ",
    "CGI": "シージーアイ",
    "CLI": "シーエルアイ",
    "CMS": "シーエムエス",
    "CRM": "シーアールエム",
    "CSS": "シーエスエス",
    "CVE": "シー・ブイ・イー",
    "DBMS": "ディービーエムエス",
    "DHCP": "ディーエイチシーピー",
    "ERP": "イーアールピー",
    "FPGA": "エフピージーエー",
    "GPS": "ジーピーエス",
    "HDD": "エイチディーディー",
    "HDMI": "エイチディーエムアイ",
    "HSM": "エイチエスエム",
    "HTTP": "エイチティーティーピー",
    "HTTPS": "エイチティーティーピーエス",
    "IAM": "アイエーエム",
    "IDE": "アイディーイー",
    "ISP": "アイエスピー",
    "JDK": "ジェーディーケー",
    "JVM": "ジェーブイエム",
    "JWT": "ジェーダブリューティー",
    "LCD": "エルシーディー",
    "LTE": "エルティーイー",
    "MCU": "エムシーユー",
    "ML": "エムエル",
    "MMS": "エムエムエス",
    "NFC": "エヌエフシー",
    "OTP": "オーティーピー",
    "PCI": "ピーシーアイ",
    "PCM": "ピーシーエム",
    "RFC": "アールエフシー",
    "RGB": "アールジービー",
    "RNN": "アールエヌエヌ",
    "RPC": "アールピーシー",
    "RSA": "アールエスエー",
    "SLA": "エスエルエー",
    "SMTP": "エスエムティーピー",
    "SSH": "エスエスエイチ",
    "SSL": "エスエスエル",
    "SVG": "エスブイジー",
    "TLS": "ティーエルエス",
    "TPM": "ティーピーエム",
    "TPU": "ティーピーユー",
    "UDP": "ユーディーピー",
    "URL": "ユーアールエル",
}
INITIALISM_PATTERN = re.compile(r"\b(?:" + "|".join(INITIALISMS) + r")\b", re.ASCII)


class WorkerError(RuntimeError):
    pass


def synthesis_text(phrase: str) -> str:
    # Natural often reads the single token 大きく変わります (99973) as 大きくかかります.
    # Apply this only to complete phrases and only for the evaluated checkpoint.
    if MODEL_SHA256 == NATURAL_SHA256:
        return phrase.replace("大きく変わります", "大きくかわります")
    if MODEL_SHA256 in GUIDED_MODELS:
        phrase = READING_PATTERN.sub(lambda match: READINGS[match[0]], phrase)
    if MODEL_SHA256 in INITIALISM_MODELS:
        phrase = INITIALISM_PATTERN.sub(lambda match: INITIALISMS[match[0]], phrase)
    return phrase


def checked(path: Path, expected: str) -> str:
    with path.open("rb") as handle:
        if hashlib.file_digest(handle, "sha256").hexdigest() != expected:
            raise WorkerError(f"Unexpected asset checksum for {path.name}")
    return str(path)


def load_readings(root: Path):
    if MODEL_SHA256 != NAMES19ML_SHA256:
        return None
    data = (root / "models/miyabi-readings.json").read_bytes()
    if hashlib.sha256(data).hexdigest() != NAME_MAP_SHA256:
        raise WorkerError("Unexpected Miyabi pronunciation map checksum")
    return json.loads(data)


def command(root: Path) -> list[str]:
    binary = checked(root / "build/speech", BINARY_SHA256)
    model = checked(root / "models/miyabi-full-q8_0.gguf", MODEL_SHA256)
    args = [binary, "worker", model, "--device", "Vulkan0", "--threads", "8"]
    for name, preset in VOICES.items():
        wav = checked(root / "avatars/references" / preset["reference"], preset["sha256"])
        args.extend(["--add-voice", f"{name}={wav}"])
    return args


class PeriodicSmoother:
    """Blend matching periods in voiced 24 kHz PCM after tempo conversion."""

    # 20 ms frames at 50% overlap. Search for a period between 126 and 429 Hz.
    HOP = 240
    MIN_LAG = 56
    MAX_LAG = 190
    # Even for a perfect match on both sides, keep at least 72% of the sample.
    WINDOW = 0.14 * np.hanning(2 * HOP + 1)[:-1]

    def __init__(self):
        # Start with half a frame of silence so the first sample gets both windows.
        self.buffer = np.zeros(self.MAX_LAG + self.HOP)
        self.overlap = None

    def _correction(self, context):
        center = context[self.MAX_LAG:-self.MAX_LAG]
        power = center @ center
        correction = np.zeros_like(center)
        if power < len(center) * 80**2:
            return correction

        # Normalize by both energies so a louder neighbour cannot swamp a quiet
        # onset. Uncorrelated consonants and noise pass through unchanged.
        offset = self.MAX_LAG + self.MIN_LAG
        for side in (context[:-offset], context[offset:]):
            integral = np.cumsum(np.r_[0, side * side])
            energy = integral[len(center):] - integral[:-len(center)]
            match = 2 * np.correlate(side, center) / (power + energy)
            start = match.argmax()
            weight = min(1.0, (match[start] - 0.4) / 0.3)
            if weight > 0:
                correction += weight * (side[start:start + len(center)] - center)
        return correction * self.WINDOW

    def push(self, pcm: bytes | None) -> bytes:
        hop, lag = self.HOP, self.MAX_LAG
        size = 2 * (lag + hop)
        if pcm is None:
            # Pad only for the last correlation search. Never emit that padding.
            remaining = len(self.buffer) - lag - (hop if self.overlap is None else 0)
            data = np.pad(self.buffer, (0, 2 * hop + lag))
        else:
            remaining = None
            data = np.concatenate((self.buffer, np.frombuffer(pcm, dtype="<i2")))
        blocks = []
        pos = 0
        while pos + size <= len(data):
            delta = self._correction(data[pos:pos + size])
            if self.overlap is not None:
                current = data[pos + lag:pos + lag + hop]
                blocks.append(current + self.overlap + delta[:hop])
            self.overlap = delta[hop:]
            pos += hop
        self.buffer = data[pos:].copy()
        if not blocks:
            return b""
        return np.concatenate(blocks)[:remaining].round().astype("<i2").tobytes()


class LowPitchSmoother(PeriodicSmoother):
    # A period of dandy's 82 Hz voice spans about 293 samples at 24 kHz.
    # Search 70–250 Hz without changing the other voices' lookahead.
    MIN_LAG = 96
    MAX_LAG = 344


class Playback:
    """One continuous atempo and resampling graph per phrase, including its tail."""
    def __init__(self, rate: int, *, smoother: PeriodicSmoother | None = None):
        graph = av.filter.Graph()
        self.source = graph.add_abuffer(sample_rate=NATIVE_RATE, format="s16", layout="mono",
                                        time_base=Fraction(1, NATIVE_RATE))
        self.sink = graph.add("abuffersink")
        graph.link_nodes(self.source, graph.add("atempo", str(SPEED)),
                         graph.add("aresample", f"{rate}:osf=s16"), self.sink)
        graph.configure()
        self.position = 0
        self.smoother = smoother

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
                data = out.to_ndarray().tobytes()
                if self.smoother is not None:
                    data = self.smoother.push(data)
                if data:
                    yield data
        if pcm is None and self.smoother is not None:
            tail = self.smoother.push(None)
            if tail:
                yield tail


class Worker:
    def __init__(self):
        self.process = None
        self.ready = False
        self.active = None
        self.readings = None

    def healthy(self):
        return self.ready and self.process is not None and self.process.returncode is None

    async def start(self):
        await self.stop()
        root = Path(os.environ.get("MIYABI_ROOT", "/srv/ai/experiments/miyabi"))
        self.readings = load_readings(root)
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
        spoken = synthesis_text(text)
        guided = MODEL_SHA256 in GUIDED_MODELS and READING_PATTERN.search(text) is not None
        dialogue = MODEL_SHA256 in DIALOGUE_MODELS and not guided
        steps = 3 if dialogue and voice != "dandy" else 2
        seed = preset["reading_seed"] if guided else preset["seed"]
        if voice == "dandy" and MODEL_SHA256 in INITIALISM_MODELS:
            spoken, greetings = re.subn("こんにち[はわ]", "コンニチワ", spoken)
            if greetings:
                seed = preset["reading_seed"]
            if greetings or "落ち着いた" in spoken:
                steps = 3
            spoken = spoken.replace("落ち着いた", "オチツイタ")
            # モセズ is a separate trained token in reading19. Keep the original
            # token for short phrases, other verbs, and continuations like せずに.
            if MODEL_SHA256 in MOSEZU_MODELS and not guided and len(text) >= 20:
                spoken, learned = re.subn(r"確認もせず(?=[\u4e00-\u9fff])", "確認モセズ", spoken)
                if learned:
                    steps = 4
            # The reading19b row and seed were evaluated together. Keep them
            # local to the locative phrase so a following という stays unchanged.
            if MODEL_SHA256 in DATOYU_MODELS and not guided:
                spoken, locative = re.subn("にお住まいだという情報", "にお住まいダトユー情報", spoken)
                if locative:
                    steps, seed = 4, 43
        if self.readings is not None:
            spoken = learned_text(spoken, self.readings)
            selected = short_seed(text, voice)
            if selected is not None and not guided:
                steps, seed = 4, selected
        smoother = None
        if dialogue and rate == RATE:
            smoother = LowPitchSmoother() if voice == "dandy" else PeriodicSmoother()
        playback = Playback(rate, smoother=smoother)
        self.active = uuid.uuid4().hex
        await self.send(type="synthesize", text=spoken, voice=voice, instructions=preset["instructions"],
                        steps=4 if guided else steps, seed=seed,
                        duration_scale=1.10 if guided else 1.0)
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
