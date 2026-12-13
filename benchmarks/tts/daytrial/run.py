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
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from common import PROTOCOL, atomic_json, run_logged, sha, time_left
from corpus import training_file

ORIGINAL_MF = "/srv/ai/models/Aratako/Irodori-TTS-v4.1-Small-MF/model.safetensors"
ORIGINAL_GGUF = "/srv/ai/models/sakasegawa/Irodori-TTS-v4.1-Small-MF-GGUF/Irodori-TTS-866M-MF-v4.1-F16.gguf"
BINARY = "/srv/ai/runtimes/speechcpp-0.12.0-miyabi-trial/release/speech"


def development_rank(result: dict) -> tuple:
    """Rank complete candidates by missing audio, target failures, then full PER."""
    if not result.get("complete") or result.get("protocol") != PROTOCOL:
        raise RuntimeError("incomplete or incompatible evaluation; use the original runner to resume older trials")
    return (result["missing_signal"], 1 - result["screen_pass_fraction"], result.get("timing_flags", 0),
            result["mean_phoneme_error_rate"])


def compare_readings(candidate: dict, baseline: dict) -> list[str]:
    flags = []
    if candidate["missing_signal"]:
        flags.append("missing signal")
    if candidate["screen_pass_fraction"] < baseline["screen_pass_fraction"]:
        flags.append("fewer readings passed screening than baseline")
    if candidate["mean_phoneme_error_rate"] > baseline["mean_phoneme_error_rate"]:
        flags.append("higher phoneme error rate than baseline")
    if candidate.get("timing_flags", 0) > baseline.get("timing_flags", 0):
        flags.append("more suspicious pauses or stalls")
    return flags


def comparison_flags(candidate: dict, baseline: dict) -> list[str]:
    flags = compare_readings(candidate, baseline)
    if candidate["signal_start_p95_s"] is None or candidate["signal_start_p95_s"] > .5:
        flags.append("estimated signal onset exceeds 500 ms or is unavailable")
    if candidate["rtf_p95"] > .3:
        flags.append("RTF exceeds 0.3")
    return flags


def student_rank(candidate: dict, baseline: dict, *, conversation: tuple[dict, dict] | None = None) -> tuple:
    """Prefer passing both latency and speech checks; retain a diagnostic fallback."""
    quality = development_rank(candidate)
    conversation_rank = development_rank(conversation[0]) if conversation else ()
    pairs = [(candidate, baseline)] + ([conversation] if conversation else [])
    return (any(compare_readings(*pair) for pair in pairs), any(comparison_flags(*pair) for pair in pairs),
            *conversation_rank, *quality,
            max(r["signal_start_p95_s"] if r["signal_start_p95_s"] is not None else 1e6 for r, _ in pairs),
            max(r["rtf_p95"] for r, _ in pairs))


def check_pair(control: dict, candidate: dict) -> None:
    for report in (control, candidate):
        development_rank(report)
    for key in ("reference_sha256", "seed", "steps", "kind", "n"):
        if control[key] != candidate[key]:
            raise ValueError(f"mismatched evaluation {key}")
    def signature(report):
        return [(r["id"], r["text"], r["reading"], r["voice"], r["instructions"]) for r in report["results"]]
    if signature(control) != signature(candidate):
        raise ValueError("mismatched evaluation texts or voices")


def read_approval(root: Path) -> dict:
    approval = json.loads((root / "review/ready.json").read_text())
    if not approval["ready"] or approval["protocol"] != PROTOCOL:
        raise RuntimeError("preflight review missing or incompatible")
    if "training_file" in approval and approval["training_file"] != str(training_file()):
        raise RuntimeError("preflight training script path changed")
    for path, expected in approval["sha256"].items():
        if sha(root / path) != expected:
            raise RuntimeError(f"preflight artifact changed: {path}")
    latents = json.loads((root / "review/latent-digests.json").read_text())
    for path, expected in latents.items():
        if sha(Path(path)) != expected:
            raise RuntimeError(f"training latent changed: {path}")
    return approval


def prepare_distillation(root: Path, parent: Path, *, resume: bool) -> dict:
    """Separate follow-up using the reviewed corpus and a named teacher, preserving its failed RF gate."""
    import gguf
    if root == parent or root.is_relative_to(parent) or parent.is_relative_to(root):
        raise ValueError("a follow-up must have its own directory")
    status = json.loads((parent / "status.json").read_text())
    if (status["status"] != "stopped-at-rf-review" or status.get("protocol") != PROTOCOL
            or not completed_stage(status, "rf-600-dev")):
        raise ValueError("expected the completed RF review and the 600-step evaluation")
    previous = read_approval(parent)
    checkpoint = parent / "rf-600/model.safetensors"
    digest = sha(checkpoint)
    model = parent / "gguf/rf-600/candidate-F16.gguf"
    result = json.loads((parent / "evaluation/rf-600-dev/summary.json").read_text())
    control = json.loads((parent / "evaluation/rf-control/summary.json").read_text())
    check_pair(control, result)
    if (sha(model) != result["sha256"] or
            gguf.GGUFReader(str(model)).fields["larm.checkpoint_sha256"].contents() != digest):
        raise ValueError("RF weights differ from those evaluated")
    for name in ("source-v4", "venv", "models", "converter", "references", "reference-mf-1000", "adapted-rf"):
        target = parent / ("rf-600" if name == "adapted-rf" else name)
        dest = root / name
        if not resume and not dest.exists():
            dest.symlink_to(target, target_is_directory=True)
        if not dest.samefile(target):
            raise ValueError(f"unexpected input: {dest}")
    for name in ("train-manifest.jsonl", "valid-manifest.jsonl", "dataset-summary.json"):
        dest = root / name
        if not resume and not dest.exists():
            shutil.copyfile(parent / name, dest)
        if sha(dest) != previous["sha256"][name]:
            raise ValueError(f"unexpected manifest: {dest}")
    return dict(parent=str(parent), parent_status=status["status"], parent_deadline=previous["deadline_at"],
                rf_step=600, rf_sha256=digest, rf_warnings=compare_readings(result, control),
                training_sha256=previous["sha256"]["train-manifest.jsonl"],
                reference_sha256=previous["sha256"]["reference-mf-1000/candidate-F16.gguf"])


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def completed_stage(state: dict, name: str) -> bool:
    return any(row["name"] == name and row["status"] == "completed" for row in state["stages"])


def latest_saved(folder: Path, start: int, end: int, *, lora: bool = False) -> Path | None:
    """Recover only complete periodic checkpoints within the active stage."""
    for step in range(end, start, -100):
        path = folder / f"checkpoint_{step:07d}"
        if lora:
            if not all((path / f).is_file() for f in
                       ("adapter_model.safetensors", "adapter_config.json", "irodori_lora_metadata.json")):
                continue
            data = path / "trainer_state.pt"
        else:
            path = data = path.with_suffix(".pt")
        if data.is_file() and zipfile.is_zipfile(data):
            return path
    return None


def resume_state(root: Path, now: float, *, reviewed: bool = False) -> tuple[dict, float, float, int]:
    """Resume training without extending the originally authorized deadline."""
    state = json.loads((root / "status.json").read_text())
    started = datetime.fromisoformat(state["started_at"]).timestamp()
    deadline = datetime.fromisoformat(state["deadline_at"]).timestamp() - 120
    if state["status"] != "incomplete" or deadline <= now:
        raise RuntimeError("resume requires an incomplete trial before its original deadline")
    if not reviewed and (not completed_stage(state, "export-adapted-rf") or not (root / "mf-train/checkpoint_final.pt").exists()):
        raise RuntimeError("resume requires completed RF adaptation and an MF checkpoint")
    # A dev job may finish before the selected checkpoint has been copied.
    # Only advance once selection and the stagnation counter were saved.
    first_round = state.get("evaluated_round", 0) + 1
    state.setdefault("recoveries", []).append({"resumed_at": utc_now(), "previous_error": state.get("error"),
                                               "previous_finished_at": state.get("finished_at")})
    for key in ("error", "finished_at", "elapsed_hours", "service_finished_at", "service_result", "stop_reason"):
        state.pop(key, None)
    state["status"] = "running"
    return state, started, deadline, first_round


def write_report(root: Path, state: dict) -> None:
    fragments = ["<!doctype html><html lang='ja'><meta charset='utf-8'><title>みやび（Miyabi）1日試行</title>",
                 "<h1>みやび（Miyabi）の低遅延日本語TTS試行</h1>",
                 "<p>自動照合による暫定結果です。アクセント・自然さの人間評価は未実施です。</p>"]
    for base, title in (("stream-review", "改訂版の試聴"), ("review/stream", "保存した1000更新版の句間調整")):
        if (root / base / "listening/index.html").exists():
            fragments.append(f"<p><a href='{base}/listening/index.html'>{title}</a></p>")
    fields = {"状態": "status", "直近の処理": "current_stage", "RFの選抜位置": "selected_rf_step",
              "MF候補の回": "best_round", "開発用の注意点": "best_dev_flags", "終了理由": "stop_reason"}
    for title, key in fields.items():
        if key in state:
            fragments.append(f"<p>{title}　{html.escape(str(state[key]))}</p>")
    fragments.append("<details><summary>実行記録</summary><pre>" +
                     html.escape(json.dumps(state, ensure_ascii=False, indent=2)) + "</pre></details>")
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
    parser.add_argument("--resume", action="store_true", help="resume using the original deadline")
    parser.add_argument("--reviewed", action="store_true", help="use separately reviewed data and the remaining trial budget")
    parser.add_argument("--distill-from", type=Path, help="new offline MF experiment using a past reviewed RF-600 checkpoint")
    args = parser.parse_args()
    if args.distill_from:
        if args.reviewed or args.rounds != 2 or args.hours > 4:
            parser.error("--distill-from requires --rounds 2 and an explicit budget of at most four hours")
        args.distill_from = args.distill_from.resolve()
        args.reviewed = True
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
             "human_review": "pending", "production_changed": False, "protocol": PROTOCOL, "stages": []}
    first_round = 1
    if not args.resume and (root / "status.json").exists():
        raise RuntimeError("use --resume or start a new trial directory")
    if args.distill_from:
        followup = prepare_distillation(root, args.distill_from, resume=args.resume)
        state.update(reviewed=True, distillation=followup, selected_rf_step=followup["rf_step"])
    elif args.reviewed:
        approved = read_approval(root)
        end_at = datetime.fromisoformat(approved["deadline_at"]).timestamp()
        if end_at <= started + 120 or end_at > started + 86400:
            raise RuntimeError("invalid review deadline")
        deadline = min(deadline, end_at - 120)
        state.update(reviewed=True, deadline_at=datetime.fromtimestamp(deadline + 120, timezone.utc).isoformat())
    if args.resume:
        state, started, deadline, first_round = resume_state(root, time.time(), reviewed=args.reviewed)
        if state.get("protocol") != PROTOCOL or state.get("reviewed", False) != args.reviewed:
            raise RuntimeError("use the original runner snapshot to resume an earlier evaluation protocol")
        if args.distill_from:
            if state.get("distillation") != followup:
                raise RuntimeError("distillation inputs changed")
        elif state.get("distillation") or (args.reviewed and deadline > end_at - 120):
            raise RuntimeError("cannot extend the original trial")
    env = {**os.environ, "GPU_MAX_HW_QUEUES": "1", "TORCH_ROCM_AOTRITON_ENABLE_EXPERIMENTAL": "1",
           "MIOPEN_FIND_MODE": "FAST", "OMP_NUM_THREADS": "8", "OPENBLAS_NUM_THREADS": "8",
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUNBUFFERED": "1", "WANDB_DISABLED": "true"}
    env["MIYABI_TRAINING_DATA"] = str(training_file())
    env["TTS_KANA_MODEL"] = str(root / "models/kana-whisper-ggml/ggml-model.bin")
    if not Path(env["TTS_KANA_MODEL"]).exists():
        raise RuntimeError("the pinned Kana Whisper conversion must pass preflight before starting the trial")
    stop_heartbeat = threading.Event()

    def heartbeat():
        while not stop_heartbeat.wait(30):
            if args.reviewed:
                dataset = json.loads((root / "dataset-summary.json").read_text())
                atomic_json(root / "heartbeat.json", {"updated_at": utc_now(), "train_clips": dataset["train_clips"],
                            "current_stage": state.get("current_stage"), "remaining_hours": time_left(deadline) / 3600})
                continue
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
        except BaseException:
            row["status"] = "failed"
            raise
        finally:
            row["finished_at"] = utc_now()
            save()

    def evaluate(model: str, tag: str, kind: str, steps: int = 4, seed: int = 42):
        saved = root / "evaluation" / tag / "summary.json"
        if args.resume and completed_stage(state, tag) and saved.exists():
            report = json.loads(saved.read_text())
            digest = sha(Path(model))
            if (report.get("complete") and report["sha256"] == digest and report["kind"] == kind
                    and report["seed"] == seed and report["steps"] == steps):
                return report
        stage(tag, [student, str(scripts / "evaluate.py"), "--root", str(root),
                    "--model", model, "--tag", tag, "--kind", kind, "--steps", str(steps),
                    "--seed", str(seed)] + (["--asr-jobs", "4"] if args.distill_from else []), 3600)
        return json.loads(saved.read_text())

    def export(checkpoint: Path, output: Path):
        stage("export-" + output.name, [student, str(source / "convert_checkpoint_to_safetensors.py"),
              str(checkpoint), "--output", str(output / "model.safetensors"), "--force"], 900)

    def convert(checkpoint_dir: Path, tag: str) -> Path:
        target = root / "gguf" / tag
        stage("convert-" + tag, [student, str(scripts / "convert_local.py"), "--root", str(root),
              "--checkpoint-dir", str(checkpoint_dir), "--out", str(target)], 1200)
        f32, = list(target.glob("*F32.gguf"))
        f16 = target / "candidate-F16.gguf"
        stage("quantize-" + tag, [BINARY, "quantize", str(f32), str(f16), "--type", "f16"], 600)
        f32.unlink()
        return f16

    def select_teacher():
        control = json.loads((root / "evaluation/rf-control/summary.json").read_text())
        previous = json.loads((root / "evaluation/previous-rf-dev/summary.json").read_text())
        check_pair(control, previous)
        state["rf_comparison"] = {}
        passing = []
        for step in (100, 300, 600):
            tag = f"rf-{step}"
            ckpt = root / f"rf-lora/checkpoint_{step:07}"
            export(ckpt, root / tag)
            gguf = convert(root / tag, tag)
            trial = evaluate(str(gguf), f"{tag}-dev", "rf-dev", 40)
            check_pair(control, trial)
            flags = compare_readings(trial, control)
            state["rf_comparison"][tag] = {"flags": flags, "per": trial["mean_phoneme_error_rate"],
                                          "vs_previous": compare_readings(trial, previous),
                                          "timing_flags": trial["timing_flags"]}
            if not flags:
                passing.append((development_rank(trial), step))
            save()
        if not passing:
            state.update(status="stopped-at-rf-review",
                         stop_reason="no adapted teacher preserved RF development readings and timing")
            return False
        # Prefer the earliest checkpoint if every measured quality metric ties.
        _, step = min(passing)
        export(root / f"rf-lora/checkpoint_{step:07}", root / "adapted-rf")
        state["selected_rf_step"] = step
        save()
        return True

    try:
        save()
        if not args.resume and not args.reviewed:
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
        else:
            baseline = json.loads(((args.distill_from or root) / "evaluation/baseline-dev/summary.json").read_text())
        development_rank(baseline)
        state["baseline_dev_per"] = baseline["mean_phoneme_error_rate"]
        if not args.distill_from and not completed_stage(state, "rf-lora"):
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
            command = [student, str(source / "train.py"), "--config", str(root / "rf-lora.yaml"),
                       "--manifest", str(root / "train-manifest.jsonl"), "--init-checkpoint",
                       str(root / "models/irodori-rf/model.safetensors"), "--no-wandb", "--no-progress"]
            if args.resume and (last := latest_saved(root / "rf-lora", 0, 600, lora=True)):
                command += ["--resume", str(last)]
            stage("rf-lora", command, 3 * 3600)
        conversational_base = None
        if args.reviewed:
            if not state.get("selected_rf_step") and not select_teacher():
                return
        elif not completed_stage(state, "export-adapted-rf"):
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
        best_rank = tuple(state["best_rank"]) if "best_rank" in state else None
        stagnant = state.get("no_improvement_rounds", 0)
        for round_index in range(first_round, args.rounds + 1):
            if stagnant >= 2 or state.get("selection_complete"):
                break
            trained = (args.resume and completed_stage(state, f"mf-train-{round_index}"))
            if not trained and time_left(deadline) < 2 * 3600:
                state["stop_reason"] = "reserved time for final evaluation"
                break
            mf["train"]["max_steps"] = round_index * 500
            (root / "mf-train.yaml").write_text(yaml.safe_dump(mf, allow_unicode=True))
            command = ([student, str(scripts / "train_warm_start.py"), "--source", str(source),
                        "--warm-start", ORIGINAL_MF] if round_index == 1 else
                       [student, str(source / "train.py"), "--resume", str(root / "mf-train/checkpoint_final.pt")])
            if args.resume and (last := latest_saved(root / "mf-train", (round_index - 1) * 500, round_index * 500)):
                command = [student, str(source / "train.py"), "--resume", str(last)]
            command += ["--config", str(root / "mf-train.yaml"), "--manifest", str(root / "train-manifest.jsonl"),
                        "--no-wandb", "--no-progress"]
            if not trained:
                trained = stage(f"mf-train-{round_index}", command,
                                min(3 * 3600, time_left(deadline) - 3600), required=False)
            if not trained and state["stages"][-1]["status"] != "timed_out":
                raise RuntimeError("MeanFlow training failed; inspect the stage log")
            checkpoint = root / "mf-train/checkpoint_final.pt"
            if not trained:
                saved = latest_saved(root / "mf-train", (round_index - 1) * 500, round_index * 500)
                if not saved:
                    raise RuntimeError("MeanFlow timed out before a checkpoint was saved")
                checkpoint = saved
                state["stop_reason"] = "MeanFlow stage allowance reached; evaluating the last saved checkpoint"
            export(checkpoint, root / "latest-mf")
            candidate = convert(root / "latest-mf", f"round-{round_index}")
            result = evaluate(str(candidate), f"round-{round_index}-dev", "dev")
            check_pair(baseline, result)
            conversation = None
            if args.reviewed:
                if conversational_base is None:
                    conversational_base = evaluate(ORIGINAL_GGUF, "baseline-conversation", "conversation-dev")
                conversational = evaluate(str(candidate), f"round-{round_index}-conversation", "conversation-dev")
                check_pair(conversational_base, conversational)
                conversation = (conversational, conversational_base)
            rank = student_rank(result, baseline, conversation=conversation)
            if best_rank is None or rank < best_rank:
                best_rank, stagnant = rank, 0
                (root / "best-mf").mkdir(exist_ok=True)
                shutil.copy2(root / "latest-mf/model.safetensors", root / "best-mf/model.safetensors")
                shutil.copytree(root / "latest-mf/tokenizer", root / "best-mf/tokenizer", dirs_exist_ok=True)
                shutil.copy2(candidate, root / "best-mf/candidate-F16.gguf")
                state["best_round"] = round_index
                state["best_rank"] = rank
                state["best_dev_per"] = result["mean_phoneme_error_rate"]
                state["best_dev_flags"] = comparison_flags(result, baseline)
                if conversation:
                    state["best_dev_flags"] += ["conversation: " + flag for flag in comparison_flags(*conversation)]
            else:
                stagnant += 1
            state["no_improvement_rounds"] = stagnant
            state["evaluated_round"] = round_index
            save()
            if not trained:
                break
            if stagnant >= 2:
                state["stop_reason"] = "development screening did not improve for two rounds"
                break
        if not (root / "best-mf/candidate-F16.gguf").exists():
            raise RuntimeError("no distilled candidate completed within the budget")
        state["selection_complete"] = True
        state["evaluation_incomplete"] = False
        state["test_flags"] = {}
        for steps in ((4,) if args.reviewed else (4, 2, 1)):
            if time_left(deadline) < 1200:
                state["evaluation_incomplete"] = True
                break
            control = evaluate(ORIGINAL_GGUF, f"baseline-mf-{steps}-test", "test", steps)
            adapted = evaluate(str(root / "best-mf/candidate-F16.gguf"), f"adapted-mf-{steps}-test", "test", steps)
            check_pair(control, adapted)
            state["test_flags"][str(steps)] = {
                split: comparison_flags(result, control["by_split"][split])
                for split, result in adapted["by_split"].items()}
        if args.reviewed:
            state["held_out_flags"] = {}
            for seed in (42, 137):
                if time_left(deadline) < 720:
                    state["evaluation_incomplete"] = True
                    break
                control = evaluate(ORIGINAL_GGUF, f"held-original-{seed}", "held-out", seed=seed)
                incumbent = evaluate(str(root / "reference-mf-1000/candidate-F16.gguf"),
                                     f"held-reference-{seed}", "held-out", seed=seed)
                adapted = evaluate(str(root / "best-mf/candidate-F16.gguf"),
                                   f"held-candidate-{seed}", "held-out", seed=seed)
                check_pair(control, adapted)
                check_pair(incumbent, adapted)
                state["held_out_flags"][str(seed)] = {"vs_original": comparison_flags(adapted, control),
                                                      "vs_reference": comparison_flags(adapted, incumbent)}
            stage("stream-review", [student, str(scripts / "stream_review.py"), "--root", str(root),
                  "--out", str(root / "stream-review"), "--model", str(root / "best-mf/candidate-F16.gguf")], 600)
            metrics = json.loads((root / "stream-review/summary.json").read_text())["metrics"]
            state["stream_metrics"] = metrics
            state["stream_flags"] = []
            if metrics["paced"]["max_buffer_deficit_s"] > .02:
                state["stream_flags"].append("playback gap at 30 characters/s")
            if metrics["stall_paced"]["max_buffer_deficit_s"] > .02:
                state["stream_flags"].append("playback gap under stalled input")
            if metrics["paced"]["max_commit_s"] > .5:
                state["stream_flags"].append("some paced phrases exceed 500 ms after commit")
            if metrics["paced"]["exact_readings"] < metrics["raw"]["exact_readings"]:
                state["stream_flags"].append("check pacing and segmentation for dropped phonemes")
            state["quality_warnings"] = bool(
                state["best_dev_flags"] or state["stream_flags"] or
                any(flags for by_split in state["test_flags"].values() for flags in by_split.values()) or
                any(flags for by_seed in state["held_out_flags"].values() for flags in by_seed.values()))
        stage("stream-adapted", [student, str(scripts / "stream_demo.py"), "--out", str(root / "stream-adapted"),
              "--model", str(root / "best-mf/candidate-F16.gguf"),
              "--voice", "male", "--warmup", "--pace", "--bridge-wait", "--reference",
              str(root / "references/inference-male.wav")], 300)
        state["status"] = "incomplete" if state["evaluation_incomplete"] else "completed-with-human-review-pending"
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
