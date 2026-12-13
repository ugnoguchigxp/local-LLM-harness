"""Synthetic inference trial; all downloaded assets and results live outside the repo.

Run with the isolated trial Python. --source and --model-dir must be pinned local
upstream checkouts/assets. No services are created or existing models requested.
"""

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import time


def stats(values):
    ordered = sorted(values)
    position = (len(ordered) - 1) * 0.95
    low = int(position)
    high = min(low + 1, len(ordered) - 1)
    return {
        "count": len(values), "p50_ms": statistics.median(values),
        "p95_ms": ordered[low] + (ordered[high] - ordered[low]) * (position - low),
        "min_ms": min(values), "max_ms": max(values), "samples_ms": values,
    }


def worker(args):
    entered = time.perf_counter()
    import numpy as np
    import torch
    from lingsante_pulse import LingSantePulse

    import_ms = (time.perf_counter() - entered) * 1000
    torch.set_num_threads(8)
    torch.set_num_interop_threads(1)
    torch.set_float32_matmul_precision("highest")
    started = time.perf_counter()
    gpu = args.device == "cuda"
    if gpu:
        assert torch.cuda.is_available(), "ROCm device unavailable"
        torch.cuda.init()
        gpu_name = torch.cuda.get_device_name(0)
        gpu_arch = torch.cuda.get_device_properties(0).gcnArchName
        torch.cuda.synchronize()
        torch.cuda.reset_peak_memory_stats()
    else:
        gpu_name = gpu_arch = None
    device_init_ms = (time.perf_counter() - started) * 1000

    def sync():
        if gpu:
            torch.cuda.synchronize()

    checks = {}
    started = time.perf_counter()
    if args.branch == "waveform":
        model = LingSantePulse.from_pretrained(
            args.model_dir, device=args.device, local_files_only=True,
        )
        sync()
        load_ms = (time.perf_counter() - started) * 1000
        channels = ["ecg_ii", "ppg", "eeg_primary"] if args.channels == 3 else (
            ["ecg_" + lead.lower() for lead in
             ["I", "II", "III", "aVR", "aVL", "aVF", "V1", "V2", "V3", "V4", "V5", "V6"]]
            if args.channels == 12 else ["ecg_ii"]
        )
        signals = np.random.default_rng(42).normal(
            size=(args.batch, args.channels, args.seconds * 128),
        ).astype(np.float32)

        def infer():
            return model.encode(signals, sample_rate=128, channel_names=channels)

        def shape_of(result):
            return list(result["cls"].shape)
    else:
        from lingsante_pulse.cgm import extract
        load_ms = None  # Public extract reloads checkpoints on each invocation.
        with np.load(args.source / "examples/cgm_synthetic.npz", allow_pickle=False) as archive:
            payload = dict(archive)

        def infer():
            return extract(payload, device=args.device, memory_device=args.device)

        def shape_of(result):
            return list(result[0].shape)

    sync()
    started = time.perf_counter()
    result = infer()
    sync()
    first_ms = (time.perf_counter() - started) * 1000
    first_ready_ms = (time.perf_counter() - entered) * 1000
    expected_shape = [args.batch, args.channels * 256] if args.branch == "waveform" else [6, 146]
    assert shape_of(result) == expected_shape
    arrays = [result[k].numpy() for k in ("cls", "patch_mean")] if args.branch == "waveform" else [result[0]]
    assert all(np.isfinite(value).all() for value in arrays)
    checks["shape"] = expected_shape
    checks["finite"] = True

    durations = []
    for _ in range(args.repeats):
        started = time.perf_counter()
        repeated = infer()
        sync()
        durations.append((time.perf_counter() - started) * 1000)
        assert shape_of(repeated) == expected_shape
        repeated_arrays = [repeated[key].numpy() for key in ("cls", "patch_mean")] if args.branch == "waveform" else [repeated[0]]
        assert all(np.isfinite(value).all() for value in repeated_arrays)

    if args.reference_checks:
        tolerance = 1e-5 if args.branch == "waveform" else 2e-5
        if args.branch == "waveform":
            with np.load(args.source / "tests/waveform/reference_features.npz", allow_pickle=False) as reference:
                actual = model.encode(reference["signal"], channel_names="II")
                errors = {}
                for key in ("cls", "patch_mean"):
                    value = actual[key].numpy()
                    errors[key] = float(np.max(np.abs(value - reference[key])))
                    np.testing.assert_allclose(value, reference[key], atol=tolerance, rtol=tolerance)
            missing = np.linspace(-1, 1, 130, dtype=np.float32)
            missing[32:64] = np.nan
            present = np.ones(130, bool)
            present[100:] = False
            masked = model.encode(missing, channel_names="ecg_ii", sample_present=present, return_tokens=True)
            assert masked["patch_tokens"].shape == (1, 5, 256)
            assert masked["patch_valid"].tolist() == [[[True], [False], [True], [True], [False]]]
            checks["missing_and_padding_masks"] = True
            for label, kwargs in [
                ("unknown_channel_rejected", {"channel_names": "IMU"}),
                ("empty_observation_rejected", {"channel_names": "II", "observed": np.zeros(256, bool)}),
            ]:
                try:
                    model.encode(np.ones(256, np.float32), **kwargs)
                except ValueError:
                    checks[label] = True
                else:
                    raise AssertionError(label)
        else:
            with np.load(args.source / "tests/cgm/reference_features.npz", allow_pickle=False) as reference:
                errors = {"embedding": float(np.max(np.abs(result[0] - reference["embedding"])))}
                np.testing.assert_allclose(result[0], reference["embedding"], atol=tolerance, rtol=tolerance)
                np.testing.assert_array_equal(result[1], reference["history_days"])
            order = np.array([5, 1, 3, 0, 4, 2])
            shuffled = {key: value[order] for key, value in payload.items()}
            reordered, _ = extract(shuffled, device=args.device, memory_device=args.device)
            np.testing.assert_allclose(result[0], reordered[np.argsort(order)], atol=tolerance, rtol=tolerance)
            separate, _ = extract({key: value[:3] for key, value in payload.items()}, device=args.device, memory_device=args.device)
            np.testing.assert_allclose(result[0][:3], separate, atol=tolerance, rtol=tolerance)
            checks.update(history_days=result[1].tolist(), row_order_invariance=True, cross_subject_isolation=True)
        checks.update(reference_max_abs_errors=errors, reference_atol=tolerance, reference_rtol=tolerance)

    sync()
    print(json.dumps({
        "branch": args.branch, "device": args.device,
        "seconds": args.seconds if args.branch == "waveform" else None,
        "channels": args.channels if args.branch == "waveform" else None,
        "batch": args.batch if args.branch == "waveform" else 6,
        "python": sys.version.split()[0], "torch": torch.__version__, "hip": torch.version.hip,
        "gpu_name": gpu_name, "gpu_arch": gpu_arch, "threads_after_inference": torch.get_num_threads(),
        "import_ms": import_ms, "device_init_ms": device_init_ms, "load_ms": load_ms,
        "first_inference_ms": first_ms, "worker_entry_to_first_result_ms": first_ready_ms,
        "warm": stats(durations) if durations else None,
        "max_rss_mib": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024,
        "gpu_peak_allocated_mib": torch.cuda.max_memory_allocated() / 2**20 if gpu else 0,
        "gpu_peak_reserved_mib": torch.cuda.max_memory_reserved() / 2**20 if gpu else 0,
        "checks": checks,
    }), flush=True)


def gpu_memory():
    device = Path("/sys/class/drm/card1/device")
    return {name: int((device / name).read_text()) for name in
            ("mem_info_gtt_used", "mem_info_vram_used") if (device / name).exists()}


def launch(args, branch, device, case, repeats, reference_checks=False):
    command = [sys.executable, str(Path(__file__).resolve()), "--worker", "--source", str(args.source),
               "--model-dir", str(args.model_dir), "--branch", branch, "--device", device,
               "--seconds", str(case[0]), "--channels", str(case[1]), "--batch", str(case[2]),
               "--repeats", str(repeats)]
    if reference_checks:
        command.append("--reference-checks")
    environment = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1",
                       OMP_NUM_THREADS="8", MKL_NUM_THREADS="8", GPU_MAX_HW_QUEUES="1",
                       PYTHONDONTWRITEBYTECODE="1")
    started = time.perf_counter()
    before = gpu_memory()
    peaks = dict(before)
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               text=True, env=environment, start_new_session=True)
    try:
        while True:
            try:
                stdout, stderr = process.communicate(timeout=0.05)
                break
            except subprocess.TimeoutExpired:
                for name, value in gpu_memory().items():
                    peaks[name] = max(peaks.get(name, 0), value)
                if time.perf_counter() - started > 300:
                    process.kill()
                    stdout, stderr = process.communicate()
                    raise TimeoutError(f"Trial exceeded 300 seconds: {command}")
        elapsed = (time.perf_counter() - started) * 1000
        if process.returncode:
            raise RuntimeError(f"Worker exited {process.returncode}: {stderr[-12000:]}")
        result = json.loads(stdout.strip().splitlines()[-1])
        # The process has exited; sample global memory after a short driver grace.
        time.sleep(0.25)
        result.update(process_wall_ms=elapsed, exit_code=process.returncode,
                      global_gpu_memory_before=before, global_gpu_memory_peak=peaks,
                      global_gpu_memory_after_exit=gpu_memory(), stderr=stderr)
        return result
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--reference-checks", action="store_true")
    parser.add_argument("--branch", choices=["waveform", "cgm"], default="waveform")
    parser.add_argument("--device", choices=["cpu", "cuda"], default="cpu")
    parser.add_argument("--seconds", type=int, default=10)
    parser.add_argument("--channels", type=int, choices=[1, 3, 12], default=1)
    parser.add_argument("--batch", type=int, default=1)
    parser.add_argument("--repeats", type=int, default=30)
    parser.add_argument("--cold-runs", type=int, default=10)
    args = parser.parse_args()
    if not __debug__:
        parser.error("Assertions must remain enabled for inference validation")
    if args.seconds < 1 or args.batch < 1 or args.repeats < 0 or args.cold_runs < 0:
        parser.error("seconds/batch must be positive; repeats/cold-runs must be nonnegative")
    if args.worker:
        return worker(args)
    if args.repeats < 1:
        parser.error("The benchmark requires at least one warm repetition")
    if args.output is None or args.output.exists():
        parser.error("Provide a new --output directory outside the repository")
    for parent in Path(__file__).resolve().parents:
        if (parent / ".git").exists() and args.output.resolve().is_relative_to(parent):
            parser.error("Benchmark outputs must be outside the repository")
    args.output.mkdir(parents=True)
    report = {"started_utc": datetime.now(timezone.utc).isoformat(), "runs": [],
              "benchmark_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
              "note": "Synthetic inference only. Global GPU memory includes unrelated workloads; cold means a fresh process with filesystem caches retained."}
    def save():
        (args.output / "results.json").write_text(json.dumps(report, indent=2) + "\n")
    for branch in ("waveform", "cgm"):
        for device in ("cpu", "cuda"):
            cases = [(10, 1, 1), (30, 3, 1), (30, 12, 1), (10, 1, 8)] if branch == "waveform" else [(10, 1, 1)]
            for index, case in enumerate(cases):
                print(f"Benchmark {branch} {device} {case}", flush=True)
                result = launch(args, branch, device, case, args.repeats, index == 0)
                result["kind"] = "warm_matrix"
                report["runs"].append(result)
                save()
            for index in range(args.cold_runs):
                print(f"Fresh process {branch} {device} {index + 1}/{args.cold_runs}", flush=True)
                result = launch(args, branch, device, (10, 1, 1), 0)
                result["kind"] = "cold"
                report["runs"].append(result)
                save()
    report["completed_utc"] = datetime.now(timezone.utc).isoformat()
    save()
    print(f"Results: {args.output / 'results.json'}", flush=True)


if __name__ == "__main__":
    main()
