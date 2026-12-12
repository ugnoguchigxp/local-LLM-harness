"""Bounded, restart-observable one-day trial. All large artifacts live outside Git."""
from __future__ import annotations

import argparse
import fcntl
import html
import json
import os
import shutil
import signal
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from common import atomic_json, run_logged, time_left

ORIGINAL_MF = "/srv/ai/models/Aratako/Irodori-TTS-v4.1-Small-MF/model.safetensors"
ORIGINAL_GGUF = "/srv/ai/models/sakasegawa/Irodori-TTS-v4.1-Small-MF-GGUF/Irodori-TTS-866M-MF-v4.1-F16.gguf"
BINARY = "/srv/ai/runtimes/speechcpp-0.12.0-irodori-trial/release/speech"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def write_report(root: Path, state: dict) -> None:
    fragments = ["<!doctype html><html lang='ja'><meta charset='utf-8'><title>Irodori 1日試行</title>",
                 "<h1>Irodoriの低遅延日本語TTS試行</h1>",
                 "<p>自動照合による暫定結果です。アクセント・自然さの人間評価は未実施です。</p>",
                 "<pre>" + html.escape(json.dumps(state, ensure_ascii=False, indent=2)) + "</pre>"]
    dataset = root / "dataset-summary.json"
    if dataset.exists():
        fragments.append("<h2>データ</h2><pre>" + html.escape(dataset.read_text()) + "</pre>")
    for path in sorted((root / "evaluation").glob("*/summary.json")):
        report = json.loads(path.read_text())
        summary = {key: value for key, value in report.items() if key != "results"}
        fragments.append("<h2>" + html.escape(path.parent.name) + "</h2><pre>" +
                         html.escape(json.dumps(summary, ensure_ascii=False, indent=2)) + "</pre>")
        for row in report["results"][:6]:
            relative = Path(row["audio"]).relative_to(root).as_posix()
            fragments.append("<p>" + html.escape(row["text"]) + "</p><audio controls src='" +
                             html.escape(relative, quote=True) + "'></audio>")
    fragments.append("</html>")
    (root / "report.html").write_text("\n".join(fragments))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--hours", type=float, default=24)
    parser.add_argument("--rounds", type=int, default=6)
    args = parser.parse_args()
    if not 0 < args.hours <= 24 or not 1 <= args.rounds <= 6:
        parser.error("hours must be in (0,24], rounds in [1,6]")
    root = args.root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    lock = (root / "runner.lock").open("w")
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    scripts, source = Path(__file__).resolve().parent, root / "source-v4"
    student, teacher = str(root / "venv/bin/python"), str(root / "teacher-venv/bin/python")
    import yaml
    started = time.time()
    deadline = started + args.hours * 3600 - 120
    state = {"status": "running", "started_at": utc_now(),
             "deadline_at": datetime.fromtimestamp(started + args.hours * 3600, timezone.utc).isoformat(),
             "human_review": "pending", "production_changed": False, "stages": []}
    env = {**os.environ, "GPU_MAX_HW_QUEUES": "1", "TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL": "1",
           "MIOPEN_FIND_MODE": "FAST", "OMP_NUM_THREADS": "8", "OPENBLAS_NUM_THREADS": "8",
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "WANDB_DISABLED": "true"}
    env["TTS_KANA_MODEL"] = str(root / "models/kana-whisper-ggml/ggml-model.bin")
    if not Path(env["TTS_KANA_MODEL"]).exists():
        raise RuntimeError("the pinned Kana Whisper conversion must pass preflight before starting the trial")
    stop_heartbeat = threading.Event()

    def heartbeat():
        while not stop_heartbeat.wait(30):
            records = list((root / "teacher").glob("*.json"))
            accepted = 0
            for path in records:
                try:
                    accepted += bool(json.loads(path.read_text()).get("accepted"))
                except (OSError, ValueError):
                    pass
            atomic_json(root / "heartbeat.json", {"updated_at": utc_now(), "records": len(records),
                                                  "accepted": accepted, "current_stage": state.get("current_stage"),
                                                  "remaining_hours": time_left(deadline) / 3600})

    def interrupted(_signum, _frame):
        raise KeyboardInterrupt("trial process interrupted")

    signal.signal(signal.SIGTERM, interrupted)
    heartbeat_thread = threading.Thread(target=heartbeat, daemon=True)
    heartbeat_thread.start()

    def save():
        state["updated_at"] = utc_now()
        atomic_json(root / "status.json", state)
        write_report(root, state)

    def stage(name: str, command: list[str], seconds: float, *, required: bool = True) -> bool:
        if shutil.disk_usage(root).free < 30 * 1024**3:
            raise RuntimeError("less than 30 GiB disk free; stopping the experiment")
        row = {"name": name, "started_at": utc_now(), "status": "running", "command": command}
        state["stages"].append(row)
        state["current_stage"] = name
        save()
        try:
            result = run_logged(command, root / "logs" / f"{name}.log",
                                timeout=min(seconds, time_left(deadline)), cwd=source, env=env)
            row.update(returncode=result, status="completed" if result == 0 else "failed")
            if result != 0 and required:
                raise RuntimeError(f"stage {name} failed with exit {result}")
            return result == 0
        except TimeoutError:
            row["status"] = "timed_out"
            if required:
                raise
            return False
        finally:
            row["finished_at"] = utc_now()
            save()

    def evaluate(model: str, tag: str, kind: str, steps: int = 4):
        stage(tag, [student, str(scripts / "evaluate.py"), "--root", str(root),
                    "--model", model, "--tag", tag, "--kind", kind, "--steps", str(steps)], 3600)
        return json.loads((root / "evaluation" / tag / "summary.json").read_text())

    def export(checkpoint: Path, output: Path):
        stage("export-" + output.name, [student, str(source / "convert_checkpoint_to_safetensors.py"),
              str(checkpoint), "--output", str(output / "model.safetensors")], 900)

    def convert(checkpoint_dir: Path, tag: str) -> Path:
        target = root / "gguf" / tag
        stage("convert-" + tag, [student, str(scripts / "convert_local.py"), "--root", str(root),
              "--checkpoint-dir", str(checkpoint_dir), "--out", str(target)], 1200)
        f32, = list(target.glob("*F32.gguf"))
        f16 = target / "candidate-F16.gguf"
        stage("quantize-" + tag, [BINARY, "quantize", str(f32), str(f16), "--type", "f16"], 600)
        f32.unlink()
        return f16

    try:
        save()
        # Generation is resumable at each clip; partial progress remains useful
        # if the six-hour generation allowance is reached.
        teacher_ok = stage("teacher", [teacher, str(scripts / "teacher.py"), "--root", str(root),
                                       "--seconds", str(6 * 3600)], 6 * 3600 + 300, required=False)
        state["teacher_finished_normally"] = teacher_ok
        marker = root / "teacher-finished.json"
        state["teacher_corpus_complete"] = marker.exists() and json.loads(marker.read_text()).get("full_corpus", False)
        # A failed generator must not be mistaken for a full corpus. The next
        # stage enforces minimum accepted clips before any model is trained.
        stage("preservation", [teacher, str(scripts / "preserve.py"), "--root", str(root)], 3600)
        stage("prepare", [student, str(scripts / "prepare.py"), "--root", str(root)], 2 * 3600)
        baseline = evaluate(ORIGINAL_GGUF, "baseline-dev", "dev")
        evaluate(ORIGINAL_GGUF, "baseline-test", "test")
        cfg = yaml.safe_load((source / "configs/train_v4_small_lora.yaml").read_text())
        cfg["train"].update(
            batch_size=2, gradient_accumulation_steps=4, num_workers=0,
            dataloader_cuda_prefetch=False, ref_max_seconds=6., max_text_len=128,
            max_caption_len=128, max_steps=600, log_every=10, save_every=100,
            checkpoint_best_n=0, valid_ratio=0., valid_every=0, gradient_checkpointing=True,
            learning_rate=1e-5, pretrained_text_encoder_learning_rate=1e-6,
            lr_scheduler="none", allow_tf32=False, output_dir=str(root / "rf-lora"))
        # The upper text-backbone layers and text projector supplement the
        # acoustic LoRA. Do not adapt every encoder layer on this small corpus.
        from irodori_tts.lora import LORA_TARGET_PRESETS
        diffusion = LORA_TARGET_PRESETS["diffusion_attn"][1:-1]
        cfg["train"]["lora_target_modules"] = (
            "^(?:" + diffusion + r"|pretrained_text_backbone\.backbone\.layers\.(?:21|22|23|24)\.attn\.(?:Wqkv|Wo)"
            r"|text_encoder\.(?:projector|residual_up|residual_down))$")
        (root / "rf-lora.yaml").write_text(yaml.safe_dump(cfg, allow_unicode=True))
        stage("rf-lora", [student, str(source / "train.py"), "--config", str(root / "rf-lora.yaml"),
              "--manifest", str(root / "train-manifest.jsonl"), "--init-checkpoint",
              str(root / "models/irodori-rf/model.safetensors"), "--no-wandb", "--no-progress"], 3 * 3600)
        export(root / "rf-lora/checkpoint_final", root / "adapted-rf")
        mf = yaml.safe_load((source / "configs/train_v4_small_meanflow.yaml").read_text())
        mf["train"].update(
            batch_size=2, gradient_accumulation_steps=1, num_workers=0,
            dataloader_cuda_prefetch=False, ref_max_seconds=6., max_text_len=128, max_caption_len=128,
            log_every=10, save_every=100, checkpoint_best_n=0, valid_ratio=0., valid_every=0,
            gradient_checkpointing=True, learning_rate=3e-6, optimizer="adamw", lr_scheduler="none",
            allow_tf32=False, output_dir=str(root / "mf-train"),
            teacher_checkpoint=str(root / "adapted-rf/model.safetensors"),
            meanflow_teacher_chunk_size=2, meanflow_teacher_branch_batch_size=1,
            meanflow_teacher_fuse_base_branch=False)
        best_score, stagnant = None, 0
        state["baseline_dev_per"] = baseline["mean_phoneme_error_rate"]
        for round_index in range(1, args.rounds + 1):
            if time_left(deadline) < 2 * 3600:
                state["stop_reason"] = "reserved time for final evaluation"
                break
            mf["train"]["max_steps"] = round_index * 500
            (root / "mf-train.yaml").write_text(yaml.safe_dump(mf, allow_unicode=True))
            command = ([student, str(scripts / "train_warm_start.py"), "--source", str(source),
                        "--warm-start", ORIGINAL_MF] if round_index == 1 else
                       [student, str(source / "train.py"), "--resume", str(root / "mf-train/checkpoint_final.pt")])
            command += ["--config", str(root / "mf-train.yaml"), "--manifest", str(root / "train-manifest.jsonl"),
                        "--no-wandb", "--no-progress"]
            trained = stage(f"mf-train-{round_index}", command,
                            min(3 * 3600, time_left(deadline) - 3600), required=False)
            if not trained and state["stages"][-1]["status"] != "timed_out":
                raise RuntimeError("MeanFlow training failed; inspect the stage log")
            checkpoint = root / "mf-train/checkpoint_final.pt"
            if not trained:
                saved = sorted((root / "mf-train").glob("checkpoint_[0-9]*.pt"))
                if not saved:
                    raise RuntimeError("MeanFlow timed out before a checkpoint was saved")
                checkpoint = saved[-1]
                state["stop_reason"] = "MeanFlow stage allowance reached; evaluating the last saved checkpoint"
            export(checkpoint, root / "latest-mf")
            candidate = convert(root / "latest-mf", "latest")
            result = evaluate(str(candidate), f"round-{round_index}-dev", "dev")
            score = result["mean_phoneme_error_rate"]
            if score is None:
                raise RuntimeError("no score from development evaluation")
            if best_score is None or score < best_score - 0.0001:
                best_score, stagnant = score, 0
                (root / "best-mf").mkdir(exist_ok=True)
                shutil.copy2(root / "latest-mf/model.safetensors", root / "best-mf/model.safetensors")
                shutil.copytree(root / "latest-mf/tokenizer", root / "best-mf/tokenizer", dirs_exist_ok=True)
                shutil.copy2(candidate, root / "best-mf/candidate-F16.gguf")
                state["best_round"] = round_index
                state["best_dev_per"] = best_score
            else:
                stagnant += 1
            save()
            if not trained:
                break
            if stagnant >= 2:
                state["stop_reason"] = "no development PER improvement for two rounds; human listening still required"
                break
        if not (root / "best-mf/candidate-F16.gguf").exists():
            raise RuntimeError("no distilled candidate completed within the budget")
        for steps in (4, 2, 1):
            if time_left(deadline) < 1800:
                state["evaluation_incomplete"] = True
                break
            evaluate(str(root / "best-mf/candidate-F16.gguf"), f"adapted-mf-{steps}-test", "test", steps)
        stage("stream-adapted", [student, str(scripts / "stream_demo.py"), "--out", str(root / "stream-adapted"),
              "--model", str(root / "best-mf/candidate-F16.gguf"),
              "--reference", str(root / "references/inference-male.wav")], 300)
        state["status"] = "completed-with-human-review-pending"
    except BaseException as error:
        state["status"] = "incomplete"
        state["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        stop_heartbeat.set()
        heartbeat_thread.join(timeout=35)
        state["finished_at"] = utc_now()
        state["elapsed_hours"] = (time.time() - started) / 3600
        save()
        lock.close()


if __name__ == "__main__":
    main()
