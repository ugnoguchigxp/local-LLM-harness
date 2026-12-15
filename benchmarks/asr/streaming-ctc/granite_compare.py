"""Time standalone Granite utterances and independent short clips on Vulkan."""
import argparse
from dataclasses import asdict
import hashlib
import json
from pathlib import Path
import time

import numpy as np

from qwen_panel import panel, prefix


Q8_SHA = "666d2f7736bfa140f44d67ba7bcb0827aa5718462f13850af294d72c1f09b218"


def run_one(session, audio, tc):
    start = time.perf_counter()
    if np.max(np.abs(audio)) < 1e-5:
        return dict(text="", ms=(time.perf_counter() - start) * 1000, silent=True)
    try:
        result = session.run(audio, language="ja", timestamps="none")
    except (tc.OutputRepetition, tc.OutputTruncated) as e:
        # The HTTP wrapper would not return the partial output on these errors.
        return dict(text="", ms=(time.perf_counter() - start) * 1000, error=type(e).__name__)
    elapsed = (time.perf_counter() - start) * 1000
    return dict(text=result.text, ms=elapsed, timings=asdict(result.timings))


def full_clips(model, args, tc):
    # The 12 s HTTP limit is stricter than the native decoder limit. Keep
    # service settings for all supported inputs. Longer clips are exploratory.
    clips = list(panel(args.data, args.vad))
    with (args.out / "full.jsonl").open("x") as f:
        for context in (512, 1024):
            group = [(k, pcm, end) for k, pcm, end in clips if (len(pcm) <= 192000) == (context == 512)]
            with model.session(n_threads=16, n_ctx=context) as session:
                for i, (name, pcm, end) in enumerate(group):
                    samples = pcm * (.8 / max(1e-8, np.abs(pcm).max()))
                    if i == 0:
                        for _ in range(3):
                            run_one(session, samples, tc)
                    row = dict(name=name, samples=len(pcm), trigger=end, n_ctx=context,
                               **run_one(session, samples, tc))
                    print(json.dumps(row, ensure_ascii=False), file=f, flush=True)
                    if i % 10 == 0:
                        print("full", context, i, len(pcm) / 16, round(row["ms"]), flush=True)


def main():
    import transcribe_cpp as tc

    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("data", type=Path)
    p.add_argument("vad", type=Path)
    p.add_argument("weights", type=Path)
    p.add_argument("out", type=Path)
    p.add_argument("--wait", type=int, nargs="+", default=[96, 128, 320])
    p.add_argument("--full-only", action="store_true", help="Run after an existing prefix and raw trial")
    args = p.parse_args()
    if len(set(args.wait)) != len(args.wait) or min(args.wait) < 0:
        raise ValueError("Invalid waits")
    with args.weights.open("rb") as f:
        if hashlib.file_digest(f, "sha256").hexdigest() != Q8_SHA:
            raise ValueError("Expected Granite Speech 4.1 2B Q8_0")
    args.out.mkdir(exist_ok=args.full_only)
    with tc.Model(str(args.weights), backend="vulkan") as model:
        if model.device.kind != "vulkan" or model.capabilities.native_sample_rate != 16000:
            raise ValueError("Expected a 16 kHz Vulkan backend")
        config = dict(vars(args), sha256=Q8_SHA, device=model.device.kind, binding=tc.__version__,
                      capabilities=asdict(model.capabilities), language="ja", n_threads=16, n_ctx=512)
        if args.full_only:
            previous = json.loads((args.out / "config.json").read_text())
            if any(previous[k] != v for k, v in config.items()
                   if k in ("sha256", "device", "binding", "language", "n_threads", "n_ctx", "wait")):
                raise ValueError("Incompatible earlier trial")
            return full_clips(model, args, tc)
        (args.out / "config.json").write_text(json.dumps(config, default=str, indent=2))
        with model.session(n_threads=16, n_ctx=512) as session:
            with (args.out / "first.jsonl").open("x") as f:
                for i, (name, pcm, end) in enumerate(panel(args.data, args.vad)):
                    results = []
                    for wait in args.wait:
                        samples = prefix(pcm, end, wait)
                        if i == 0:
                            for _ in range(3):
                                run_one(session, samples, tc)
                        results.append(dict(wait=wait, **run_one(session, samples, tc)))
                    row = dict(name=name, trigger=end, results=results)
                    print(json.dumps(row, ensure_ascii=False), file=f, flush=True)
                    if i % 25 == 0:
                        print("clips", i, [round(r["ms"]) for r in results], flush=True)
            # Same eight raw windows as the single-stream Qwen replays. This
            # backend only starts after EOF and receives the entire utterance.
            clips = sorted(panel(args.data, args.vad),
                           key=lambda clip: hashlib.sha256(clip[0].encode()).digest())[:8]
            with (args.out / "raw.jsonl").open("x") as f:
                for i, (name, pcm, end) in enumerate(clips):
                    samples = pcm[max(0, end - 4096):]
                    if i == 0:
                        for _ in range(3):
                            run_one(session, samples, tc)
                    row = dict(name=name, samples=len(samples), trigger=end, **run_one(session, samples, tc))
                    print(json.dumps(row, ensure_ascii=False), file=f, flush=True)
        full_clips(model, args, tc)


if __name__ == "__main__":
    main()
