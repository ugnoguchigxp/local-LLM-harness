"""Run isolated, serial llama.cpp VLM comparisons with raw streaming evidence."""
import argparse
import base64
import hashlib
import io
import json
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import unicodedata
import urllib.error
import urllib.request

from PIL import Image, ImageOps
from provision import external, REVISIONS, sha

SOURCE_SNAPSHOT = Path(__file__).read_text()
SOURCE_SHA256 = hashlib.sha256(SOURCE_SNAPSHOT.encode()).hexdigest()


def normalized(value):
    value = unicodedata.normalize("NFKC", str(value)).casefold().strip()
    return re.sub(r"\s+", " ", value).strip(' .。\"\'`\n')


def grade(case, answer, truncated=False):
    if case["scoring"] == "manual":
        return None
    if truncated:
        return False
    if case["scoring"] == "json":
        try:
            parsed = json.loads(answer)
            return (parsed == case["expected"] and isinstance(parsed, dict)
                    and all(type(parsed[key]) is type(value) for key, value in case["expected"].items()))
        except (ValueError, TypeError):
            return False
    return normalized(answer) == normalized(case["expected"])


def stats(values):
    if not values:
        return None
    values = sorted(values)
    def percentile(p):
        at = (len(values)-1) * p
        low, high = math.floor(at), math.ceil(at)
        return values[low] + (values[high]-values[low]) * (at-low)
    return {"n": len(values), "p50": percentile(.5), "p95": percentile(.95),
            "mean": sum(values)/len(values), "min": values[0], "max": values[-1]}


def request(port, case, edge, image_first=True):
    started = time.perf_counter()
    content = [{"type": "text", "text": case["question"]}]
    images = []
    for path, expected in zip(case["images"], case["image_sha256"], strict=True):
        if sha(path) != expected:
            raise ValueError(f"image changed: {path}")
        with Image.open(path) as opened:
            image = ImageOps.exif_transpose(opened).convert("RGB")
            image.thumbnail((edge, edge), Image.Resampling.LANCZOS)
            buffer = io.BytesIO()
            image.save(buffer, format="PNG")
        data = buffer.getvalue()
        images.append({"size": list(image.size), "png_sha256": hashlib.sha256(data).hexdigest()})
        content.append({"type": "image_url", "image_url": {"url": "data:image/png;base64," + base64.b64encode(data).decode()}})
    if image_first:
        content = content[1:] + content[:1]
    payload = {"model": "trial", "messages": [{"role": "user", "content": content}],
               "temperature": 0, "seed": 20261206, "max_tokens": case.get("max_tokens", 96),
               "stream": True, "stream_options": {"include_usage": True}, "cache_prompt": False,
               "chat_template_kwargs": {"enable_thinking": False}}
    req = urllib.request.Request(f"http://127.0.0.1:{port}/v1/chat/completions",
                                 data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    events, answer, ttft, finish = [], "", None, None
    with urllib.request.urlopen(req, timeout=180) as response:
        for line in response:
            if not line.startswith(b"data: ") or line.strip() == b"data: [DONE]":
                continue
            event = json.loads(line[6:])
            events.append(event)
            for choice in event.get("choices", []):
                part = choice.get("delta", {}).get("content") or ""
                if part and ttft is None:
                    ttft = (time.perf_counter()-started)*1000
                answer += part
                finish = choice.get("finish_reason") or finish
    timings = next((e["timings"] for e in reversed(events) if "timings" in e), {})
    usage = next((e["usage"] for e in reversed(events) if e.get("usage")), {})
    return {"answer": answer, "ttft_ms": ttft, "e2e_ms": (time.perf_counter()-started)*1000,
            "finish_reason": finish, "truncated": finish == "length", "timings": timings, "usage": usage,
            "input_images": images, "events": events, "correct": grade(case, answer, finish == "length")}


class Monitor:
    def __init__(self, pid):
        self.pid, self.rows, self.stop = pid, [], threading.Event()
        self.thread = threading.Thread(target=self.run, daemon=True)

    def run(self):
        while not self.stop.is_set():
            try:
                status = Path(f"/proc/{self.pid}/status").read_text()
                rss = int(re.search(r"VmRSS:\s+(\d+)", status)[1]) / 1024
                gpu = {str(p): int(p.read_text()) for p in Path("/sys/class/drm").glob("card*/device/mem_info_vram_used")}
                self.rows.append({"monotonic": time.monotonic(), "rss_mib": rss, "host_gpu_vram_bytes": gpu,
                                  "load1": os.getloadavg()[0]})
            except (FileNotFoundError, TypeError, ValueError):
                pass
            self.stop.wait(.2)

    def close(self):
        self.stop.set()
        self.thread.join()


def model_paths(name, model_root, baseline):
    if name.startswith("lfm3"):
        quant = "Q8_0" if name.endswith("q8") else "QAD-Q4_0"
        return baseline/f"LFM3-VL-2B-{quant}.gguf", baseline/"mmproj-LFM3-VL-2B-F16.gguf"
    size = "490M" if "490" in name else "850M"
    quant = "q4_k_m-imat" if name.endswith("q4") else "q8_0"
    folder = model_root/f"VisionPsy2-{size}-GGUF"/REVISIONS[size]
    return folder/f"VisionPsy2-{size}-{quant}.gguf", folder/f"mmproj-VisionPsy2-{size}-q8.gguf"


def run(args, name, cases):
    output = external(args.work / f"{args.phase}-{args.backend}-{name}")
    lm, projector = model_paths(name, args.models_root, args.baseline)
    command = [str(args.server), "-m", str(lm), "--mmproj", str(projector), "--ctx-size", "8192",
               "--parallel", "1", "--threads", "8", "--threads-batch", "8", "--batch-size", "512",
               "--ubatch-size", "256", "--host", "127.0.0.1", "--port", str(args.port), "--alias", "trial",
               "--fit", "off", "--jinja", "--chat-template-kwargs", '{"enable_thinking":false}',
               "--no-cache-prompt", "--cache-ram", "0", "--no-webui", "--image-min-tokens", "64",
               "--image-max-tokens", "2048"]
    command += ["-dev", "none", "-ngl", "0", "--no-mmproj-offload"] if args.backend == "cpu" else ["-dev", "Vulkan0", "-ngl", "999", "--flash-attn", "on"]
    version = subprocess.run([str(args.server), "--version"], capture_output=True, text=True, check=True)
    metadata = {"name": name, "backend": args.backend, "phase": args.phase, "command": command,
                "image_order": "images before question (official VisionPsy2 example)",
                "benchmark_sha256": SOURCE_SHA256,
                "engine_version": version.stdout+version.stderr, "model_sha256": sha(lm),
                "projector_sha256": sha(projector), "weight_bytes": lm.stat().st_size+projector.stat().st_size,
                "utc_started": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                "source_revision": subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip(),
                "host": os.uname().nodename, "platform": os.uname().release,
                "load_before": os.getloadavg(), "rows": []}
    metadata["processes_before"] = subprocess.check_output(["ps", "-eo", "pid,comm,pcpu,pmem", "--sort=-pcpu"], text=True).splitlines()[:16]
    (output/"benchmark-source.py").write_text(SOURCE_SNAPSHOT)
    def save():
        (output/"results.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2)+"\n")
    save()
    start = time.perf_counter()
    monitor = None
    with (output/"server.log").open("w") as log:
        env = {**os.environ, "HIP_VISIBLE_DEVICES": "-1", "ROCR_VISIBLE_DEVICES": "-1"}
        proc = subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=env)
        try:
            monitor = Monitor(proc.pid)
            monitor.thread.start()
            while time.perf_counter()-start < 180:
                if proc.poll() is not None:
                    raise RuntimeError(f"server exited {proc.returncode}; see {output/'server.log'}")
                try:
                    with urllib.request.urlopen(f"http://127.0.0.1:{args.port}/health", timeout=1) as response:
                        if response.status == 200:
                            break
                except (urllib.error.URLError, TimeoutError):
                    time.sleep(.2)
            else:
                raise TimeoutError("server did not become ready")
            metadata["startup_ms"] = (time.perf_counter()-start)*1000
            # Explicit warmup is excluded; all subsequent requests disable prompt reuse.
            metadata["warmup"] = request(args.port, cases[0], args.edge)
            schedule = [(case, args.edge, 0) for case in cases]
            if args.phase == "latency":
                selected = [c for c in cases if c["id"] in ("caption-desk-spill", "jp-json")]
                schedule = [(case, edge, repeat) for repeat in range(args.repeats) for edge in (512, 1024) for case in selected]
            for case, edge, repeat in schedule:
                row = {"id": case["id"], "group": case["group"], "question": case["question"],
                       "expected": case.get("expected"), "edge": edge, "repeat": repeat}
                try:
                    row.update(request(args.port, case, edge))
                except Exception as exc:
                    row.update(error=f"{type(exc).__name__}: {exc}", correct=False if case["scoring"] != "manual" else None)
                metadata["rows"].append(row)
                save()
                print(json.dumps({"model": name, "backend": args.backend, "id": row["id"], "edge": edge,
                                  "answer": row.get("answer"), "correct": row.get("correct"),
                                  "e2e_ms": row.get("e2e_ms"), "error": row.get("error")}, ensure_ascii=False), flush=True)
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
            if monitor:
                monitor.close()
                (output/"resources.json").write_text(json.dumps(monitor.rows)+"\n")
                metadata["peak_rss_mib"] = max((r["rss_mib"] for r in monitor.rows), default=None)
            save()
    groups = sorted({r["group"] for r in metadata["rows"]})
    metadata["summary"] = {group: {"correct": sum(r.get("correct") is True for r in metadata["rows"] if r["group"] == group),
                                   "n": sum(r["group"] == group for r in metadata["rows"]),
                                   "errors": sum(bool(r.get("error")) for r in metadata["rows"] if r["group"] == group),
                                   "e2e_ms": stats([r["e2e_ms"] for r in metadata["rows"] if r["group"] == group and "e2e_ms" in r]),
                                   "ttft_ms": stats([r["ttft_ms"] for r in metadata["rows"] if r["group"] == group and r.get("ttft_ms") is not None])}
                           for group in groups}
    save()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--server", type=Path, required=True)
    parser.add_argument("--models-root", type=Path, default=Path("/srv/ai/models/qvac"))
    parser.add_argument("--baseline", type=Path, default=Path("/srv/ai/models/lfm3-vl-2b-gguf"))
    parser.add_argument("--models", nargs="+", choices=["850-q8", "490-q8", "850-q4", "lfm3-q4", "lfm3-q8"],
                        default=["850-q8", "490-q8", "850-q4", "lfm3-q4", "lfm3-q8"])
    parser.add_argument("--backend", choices=["cpu", "vulkan"], default="cpu")
    parser.add_argument("--phase", choices=["quality", "latency"], default="quality")
    parser.add_argument("--port", type=int, default=18973)
    parser.add_argument("--edge", type=int, default=1024)
    parser.add_argument("--repeats", type=int, default=3)
    args = parser.parse_args()
    args.work = external(args.work)
    cases = json.loads((args.work/"dataset.json").read_text())["cases"]
    for name in args.models:
        run(args, name, cases)


if __name__ == "__main__":
    main()
