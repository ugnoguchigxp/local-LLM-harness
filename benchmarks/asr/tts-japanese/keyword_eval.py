"""Score Japanese keyword WAVs with an isolated local ASR provider and its Silero detector."""
import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import re
import time
import unicodedata
import wave


def normalize(text):
    return "".join(unicodedata.normalize("NFKC", text).split())


def prompts(terms, case):
    reference = case["text"].format(**{k: t["surface"] for k, t in terms.items()})
    spoken = case.get("spoken", case["text"]).format(**{k: t["reading"] for k, t in terms.items()})
    return reference, spoken


def score(terms, template, text):
    wanted = set(re.findall(r"\{(\w+)\}", template))
    if not wanted.issubset(terms):
        raise ValueError("Unknown keyword in test case")
    output = normalize(text)
    present = {k for k, term in terms.items() if normalize(term["surface"]) in output}
    variants = {k for k, term in terms.items()
                if any(normalize(v) in output for v in term.get("variants", []))} - present
    return {"hits": sorted(wanted & present), "variants": sorted(wanted & variants),
            "misses": sorted(wanted - present - variants),
            "insertions": sorted((present | variants) - wanted)}


def audio(path, detector):
    import numpy as np
    with wave.open(str(path), "rb") as wav:
        if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (16000, 1, 2):
            raise ValueError(f"Expected 16 kHz mono PCM16 in {path}")
        raw = wav.readframes(wav.getnframes())
    pcm = bytes(320 * 16 * 2) + raw + bytes(1600 * 16 * 2)
    samples = np.frombuffer(pcm, dtype="<i2").astype("float32") / 32768
    last = max((end for end in range(512, len(samples)+1, 512)
                if detector.voiced(samples[end-512:end])), default=0)
    if not last:
        raise ValueError(f"No voice detected in {path}")
    if last + 22400 > 480000:
        raise ValueError("Clip plus silence exceeds the streaming limit")
    return pcm, last


async def stream(url, model, pcm, last):
    import websockets
    async with websockets.connect(url, proxy=None) as ws:
        await ws.send(json.dumps(dict(type="start", id="probe", model=model, language="ja",
                                      sample_rate=16000, channels=1, format="s16le")))
        ready = json.loads(await asyncio.wait_for(ws.recv(), 15))
        if ready.get("type") != "ready" or ready["model"] != model:
            raise RuntimeError(ready.get("code", "Unexpected ready"))
        events = []
        start = time.monotonic()
        deadline = start + last / 16000 + 1.4

        async def receive():
            async for raw in ws:
                received = time.monotonic()
                msg = json.loads(raw)
                if msg["type"] == "error":
                    raise RuntimeError(msg["code"])
                if msg["type"] == "done":
                    return msg["text"]
                if msg["type"] in ("partial", "correction") and received <= deadline:
                    events.append(msg)
            raise RuntimeError("No terminal event")

        reader = asyncio.create_task(receive())
        try:
            # No sample past the simulated deadline may affect the visible text.
            for i in range(0, (last + 22400) // 320 * 640, 640):
                await asyncio.sleep(max(0, start + (i+640)/32000 - time.monotonic()))
                await ws.send(pcm[i:i+640])
            await asyncio.sleep(max(0, deadline - time.monotonic()))
            await ws.send(json.dumps(dict(type="finish", id="probe")))
            final = await asyncio.wait_for(reader, 15)
        finally:
            reader.cancel()
            await asyncio.gather(reader, return_exceptions=True)
        return {"visible": events[-1]["text"] if events else "", "final": final}


async def run(args):
    import httpx
    import onnxruntime as ort
    from stream_decoder import Detector
    panel = json.loads(args.panel.read_text(encoding="utf-8"))
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = opts.inter_op_num_threads = 1
    session = ort.InferenceSession(str(args.vad), opts, providers=["CPUExecutionProvider"])
    addr = f"127.0.0.1:{args.port}"
    route = "/v1/audio/transcriptions"
    with httpx.Client(base_url="http://" + addr, timeout=30, trust_env=False) as client:
        health = client.get("/health").raise_for_status().json()
        if not health["streaming"]:
            raise RuntimeError("Streaming unavailable")
        model = health["model"]
        with args.output.open("x", encoding="utf-8") as out:
            for case in panel["cases"]:
                for speaker in args.speakers:
                    path = args.audio / f"{speaker}-{case['id']}.wav"
                    pcm, last = audio(path, Detector(session))
                    results = await stream("ws://" + addr + route + "/stream", model, pcm, last)
                    wav = path.read_bytes()
                    results["file"] = client.post(route, data={"model": model, "language": "ja"},
                                                  files={"file": ("sample.wav", wav, "audio/wav")}
                                                  ).raise_for_status().json()["text"]
                    scores = {k: score(panel["terms"], case["text"], v) for k, v in results.items()}
                    reference, spoken = prompts(panel["terms"], case)
                    row = dict(case=case["id"], kind=case["kind"], speaker=speaker,
                               reference=reference, spoken=spoken,
                               model=model, adapter=health.get("adapter"), last_voice=last,
                               sha256=hashlib.sha256(wav).hexdigest(), results=results, scores=scores)
                    print(json.dumps(row, ensure_ascii=False), file=out, flush=True)
                    print(path.stem, results, flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("audio", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--vad", type=Path, required=True)
    parser.add_argument("--speakers", nargs="+", required=True)
    parser.add_argument("--panel", type=Path, default=Path(__file__).with_name("keywords-ja.json"))
    asyncio.run(run(parser.parse_args()))
