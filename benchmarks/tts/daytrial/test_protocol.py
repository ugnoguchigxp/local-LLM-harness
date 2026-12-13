from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from audio_quality import PhrasePacing, activity, playout, trim_quiet_edges
from common import atomic_json, edit_distance, run_logged
from corpus import build_corpus, phrase_reading, training_scripts
from evaluate import duration_check, evaluation_rows
from revision_corpus import PANEL
from prepare import verify_split
from stream_demo import PhraseBuffer, reading_override, wait_for_phrase
from run import PROTOCOL, check_pair, comparison_flags, completed_stage, development_rank, resume_state
from revision_data import assert_partitions
from teacher import normalize_phones


class ProtocolTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        directory = tempfile.TemporaryDirectory()
        cls.addClassCleanup(directory.cleanup)
        path = Path(directory.name) / "fixture.json"
        atomic_json(path, {
            "phrases": [[f"p{i}", f"r{i}"] for i in range(60)],
            "prefixes": [[f"c{i}-", f"v{i}-"] for i in range(8)],
            "adapt": [["tag", "extra", "reading"]],
            "retain": [["replay", "reading"]],
        })
        env = patch.dict(os.environ, MIYABI_TRAINING_DATA=str(path))
        env.start()
        cls.addClassCleanup(env.stop)

    def test_external_scripts_are_ordered_and_required_only_for_adaptation(self):
        self.assertEqual(phrase_reading(5), "r5")
        self.assertIn(("tag", "extra", "reading"), training_scripts()["adapt"])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "missing.json"
            with patch.dict(os.environ, MIYABI_TRAINING_DATA=str(path)):
                self.assertTrue(evaluation_rows("held-out"))
                with self.assertRaisesRegex(FileNotFoundError, "MIYABI_TRAINING_DATA"):
                    build_corpus()
                atomic_json(path, {"phrases": [["incomplete"]]})
                with self.assertRaisesRegex(ValueError, "phrases"):
                    build_corpus()

    def test_mf_comparison_uses_the_same_unique_jobs_and_separate_diagnostics(self):
        from compare_meanflow import LABELS, benchmark_rows, make_listening, streaming_metrics
        from stream_review import CASES
        from unittest.mock import patch
        tasks = benchmark_rows()
        self.assertEqual(tasks, benchmark_rows())
        self.assertEqual(sum(row["group"] != "control" for row in tasks), 22)
        self.assertEqual(sum(row["group"] == "control" for row in tasks), 4)
        self.assertFalse({r["text"] for r in tasks} & {r["text"] for r in evaluation_rows("held-out")})
        streams = [dict(voice=voice, text=text, key=case, group="stream", bridge_seconds=0.,
                        estimated_signal_from_first_character_s=.6, estimated_signal_from_phrase_commit_s=.3,
                        playback_deficit_including_input_wait_seconds=.1 if voice == "male" else 0.)
                   for voice in ("female", "male") for case, text in CASES.items()]
        self.assertEqual(streaming_metrics(streams)["max_deficit_s"], .1)
        with tempfile.TemporaryDirectory() as directory:
            from common import sha
            folder = Path(directory)
            clip = folder / "recording.wav"
            clip.write_bytes(b"fixture")
            digest = sha(clip)
            records = [dict(r, model=tag, audio=str(clip), audio_sha256=digest) for r in tasks + streams for tag in LABELS]
            with patch("compare_meanflow.write_form"):
                self.assertEqual(make_listening(folder, records, "step500", {}), 58)
                records[1]["text"] = "changed"
                with self.assertRaisesRegex(ValueError, "scripts differ"):
                    make_listening(folder, records, "step1000", {})

    def test_distillation_keeps_previous_review_and_rejects_changed_teacher(self):
        import json
        import sys
        from types import SimpleNamespace
        from unittest.mock import patch
        from common import sha
        from run import prepare_distillation
        with tempfile.TemporaryDirectory() as directory:
            parent, root = (Path(directory) / name for name in ("reviewed", "followup"))
            root.mkdir()
            for name in ("source-v4", "venv", "models", "converter", "references", "reference-mf-1000",
                         "rf-600", "gguf/rf-600"):
                (parent / name).mkdir(parents=True)
            checkpoint = parent / "rf-600/model.safetensors"
            checkpoint.write_bytes(b"teacher")
            digests = {}
            for name in ("train-manifest.jsonl", "valid-manifest.jsonl", "dataset-summary.json",
                         "reference-mf-1000/candidate-F16.gguf", "gguf/rf-600/candidate-F16.gguf"):
                (parent / name).write_text(name)
                digests[name] = sha(parent / name)
            atomic_json(parent / "review/latent-digests.json", {})
            atomic_json(parent / "review/ready.json",
                        dict(protocol=PROTOCOL, ready=True, deadline_at="2025-01-01T00:00:00+00:00", sha256=digests))
            status = dict(protocol=PROTOCOL, status="stopped-at-rf-review",
                          stages=[dict(name="rf-600-dev", status="completed")])
            atomic_json(parent / "status.json", status)
            control = dict(complete=True, protocol=PROTOCOL, kind="rf-dev", steps=40, n=1, seed=42,
                           missing_signal=0, mean_phoneme_error_rate=0., screen_pass_fraction=1.,
                           reference_sha256={"v": "hash"}, results=[dict(id="s", voice="v", text="a",
                                                                        reading="b", instructions="c")])
            atomic_json(parent / "evaluation/rf-control/summary.json", control)
            atomic_json(parent / "evaluation/rf-600-dev/summary.json",
                        dict(control, sha256=digests["gguf/rf-600/candidate-F16.gguf"], mean_phoneme_error_rate=.02))
            expected = sha(checkpoint)
            field = SimpleNamespace(contents=lambda: expected)
            reader = SimpleNamespace(fields={"larm.checkpoint_sha256": field})
            with patch.dict(sys.modules, {"gguf": SimpleNamespace(GGUFReader=lambda _: reader)}):
                with self.assertRaises(ValueError):
                    prepare_distillation(parent, parent, resume=False)
                review = prepare_distillation(root, parent, resume=False)
                self.assertEqual(review["rf_step"], 600)
                self.assertTrue(review["rf_warnings"])
                self.assertEqual(prepare_distillation(root, parent, resume=True), review)
                self.assertFalse((root / "train-manifest.jsonl").samefile(parent / "train-manifest.jsonl"))
                self.assertEqual(json.loads((parent / "status.json").read_text()), status)
                checkpoint.write_bytes(b"mutated")
                with self.assertRaisesRegex(ValueError, "weights differ"):
                    prepare_distillation(root, parent, resume=True)

    def test_late_input_can_only_extend_a_completed_boundary_within_budget(self):
        import queue
        from unittest.mock import Mock
        for sentence, budget in ((True, 8), (False, 4)):
            work = Mock()
            append = Mock()
            work.get.side_effect = [queue.Empty] * budget + ["next"]
            self.assertEqual(wait_for_phrase(work, lambda: 1., 2., append, sentence_end=sentence), "next")
            self.assertEqual(append.call_count, budget)
            self.assertAlmostEqual(work.get.call_args_list[0].kwargs["timeout"], .84)
            self.assertEqual(work.get.call_args_list[-1].kwargs, {})
            ready = queue.Queue()
            ready.put(None)
            self.assertIsNone(wait_for_phrase(ready, lambda: 4., 2., append, sentence_end=sentence))
            self.assertEqual(append.call_count, budget)

    def test_preflight_rejects_changed_training_inputs(self):
        from run import read_approval
        from common import sha
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            latent = root / "wave.pt"
            latent.write_bytes(b"verified")
            manifest = "review/latent-digests.json"
            atomic_json(root / manifest, {str(latent): sha(latent)})
            atomic_json(root / "review/ready.json", dict(ready=True, protocol=PROTOCOL,
                                                          sha256={manifest: sha(root / manifest)}))
            self.assertTrue(read_approval(root)["ready"])
            latent.write_bytes(b"modified")
            with self.assertRaisesRegex(RuntimeError, "latent changed"):
                read_approval(root)
            atomic_json(root / manifest, {})
            with self.assertRaisesRegex(RuntimeError, "artifact changed"):
                read_approval(root)

    def test_student_requires_speed_and_reading_coverage_together(self):
        from run import student_rank
        control = dict(protocol=PROTOCOL, complete=True, missing_signal=0, timing_flags=0,
                       screen_pass_fraction=.98, mean_phoneme_error_rate=.01,
                       signal_start_p95_s=.42, rtf_p95=.12)
        slower = dict(control, mean_phoneme_error_rate=.004, signal_start_p95_s=.7)
        misses = dict(control, mean_phoneme_error_rate=.004, screen_pass_fraction=.96)
        self.assertLess(student_rank(control, control), student_rank(slower, control))
        self.assertLess(student_rank(control, control), student_rank(misses, control))
        self.assertLess(student_rank(control, control, conversation=(control, control)),
                        student_rank(control, control, conversation=(misses, control)))

    def test_resume_ignores_partial_or_previous_round_checkpoints(self):
        from run import latest_saved
        from zipfile import ZipFile
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            for i in (500, 600):
                with ZipFile(root / f"checkpoint_{i:07}.pt", "w") as f:
                    f.writestr("state", b"example")
            (root / "checkpoint_0000700.pt").write_bytes(b"partial")
            self.assertEqual(latest_saved(root, 500, 1000), root / "checkpoint_0000600.pt")
            self.assertIsNone(latest_saved(root, 600, 1000))
            self.assertIsNone(latest_saved(root, 0, 600, lora=True))

    def test_reviewed_run_stops_before_distillation_or_finishes_both_seeds(self):
        import json
        import sys
        from datetime import datetime, timedelta, timezone
        from types import SimpleNamespace
        from unittest.mock import patch
        import run
        for regress in (True, False):
            with self.subTest(regress=regress), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                approval = {"ready": True, "protocol": PROTOCOL, "sha256": {},
                            "deadline_at": (datetime.now(timezone.utc) + timedelta(hours=5)).isoformat()}
                atomic_json(root / "review/ready.json", approval)
                atomic_json(root / "review/latent-digests.json", {})
                (root / "models/kana-whisper-ggml").mkdir(parents=True)
                (root / "models/kana-whisper-ggml/ggml-model.bin").touch()
                configs = root / "source-v4/configs"
                configs.mkdir(parents=True)
                for recipe in ("lora", "meanflow"):
                    (configs / f"train_v4_small_{recipe}.yaml").write_text("train: {}")
                def report(tag, kind, steps, seed=42, error=0.):
                    result = dict(protocol=PROTOCOL, complete=True, missing_signal=0, timing_flags=0,
                                  mean_phoneme_error_rate=error, screen_pass_fraction=1., signal_start_p95_s=.3,
                                  rtf_p95=.1, seed=seed, n=1, steps=steps, kind=kind, reference_sha256={},
                                  results=[dict(id="1", voice="v", text="a", reading="b", instructions="c",
                                                audio=str(root / "test.wav"))])
                    result["by_split"] = {"sample": result.copy()}
                    atomic_json(root / "evaluation" / tag / "summary.json", result)
                report("rf-control", "rf-dev", 40)
                report("previous-rf-dev", "rf-dev", 40)
                report("baseline-dev", "dev", 4)
                def fake_stage(command, log, **kwargs):
                    def value(arg):
                        return command[command.index(arg) + 1]
                    if "--output" in command:
                        target = Path(value("--output"))
                        (target.parent / "tokenizer").mkdir(parents=True, exist_ok=True)
                        target.touch()
                    elif command[1].endswith("convert_local.py"):
                        target = Path(value("--out"))
                        target.mkdir(parents=True)
                        (target / "test-F32.gguf").touch()
                    elif command[1] == "quantize":
                        Path(command[3]).touch()
                    elif "--tag" in command:
                        report(value("--tag"), value("--kind"), int(value("--steps")), int(value("--seed")),
                               .1 if regress and value("--kind") == "rf-dev" else 0.)
                    elif log.stem == "stream-review":
                        timing = dict(max_buffer_deficit_s=0., max_commit_s=.42, exact_readings=4)
                        atomic_json(root / "stream-review/summary.json",
                                    {"metrics": {"paced": timing, "raw": timing, "stall_paced": timing}})
                    return 0
                stub = SimpleNamespace(LORA_TARGET_PRESETS={"diffusion_attn": "^test$"})
                with (patch.object(sys, "argv", ["run", "--root", directory, "--rounds", "2", "--reviewed"]),
                      patch.dict(sys.modules, {"irodori_tts.lora": stub}),
                      patch.object(run, "run_logged", fake_stage), patch.object(run.signal, "signal"),
                      patch.object(run.shutil, "disk_usage", return_value=SimpleNamespace(free=2**40))):
                    run.main()
                state = json.loads((root / "status.json").read_text())
                self.assertEqual(state["deadline_at"], approval["deadline_at"])
                if regress:
                    self.assertEqual(state["status"], "stopped-at-rf-review")
                    self.assertFalse(completed_stage(state, "mf-train-1"))
                else:
                    self.assertEqual(state["selected_rf_step"], 100)
                    self.assertEqual(state["evaluated_round"], 2)
                    self.assertEqual(set(state["held_out_flags"]), {"42", "137"})
                    self.assertEqual(state["status"], "completed-with-human-review-pending")
                    self.assertFalse(state["quality_warnings"])
                self.assertFalse(state["production_changed"])

    def test_qa_keeps_long_vowels_within_a_clause(self):
        self.assertEqual(normalize_phones("d e pau i ch i".split()), "d e i ch i".split())
        self.assertEqual(normalize_phones("d e i ch i".split(), suffix_size=3), "d e i ch i".split())
        self.assertEqual(normalize_phones("k e i s a n".split()), "k e e s a n".split())

    def test_pacing_preserves_soft_sounds_and_internal_silence_across_chunks(self):
        sr = 1000
        silence = bytes(2 * sr)
        soft = b"\x25\x00" * 90
        vowel = b"\x00\x20" * 400
        pacing = PhrasePacing(sr)
        stream = pacing.chunks(iter([silence + soft + vowel + silence, silence,
                                     vowel + soft + silence]), "答えます。")
        self.assertTrue(next(stream).endswith(vowel + bytes(640)))
        self.assertEqual(b"".join(stream), bytes(3360) + vowel + soft + bytes(640))
        self.assertEqual(b"".join(pacing.chunks([silence + soft + vowel], "続いて、")),
                         bytes(200) + soft + vowel)
        self.assertEqual(b"".join(pacing.chunks([vowel], "次です。")), bytes(260) + vowel)
        with self.assertRaises(ValueError):
            list(pacing.chunks([silence], "無音。"))

    def test_final_evaluation_does_not_reuse_adaptation_or_development_material(self):
        assert_partitions()
        self.assertNotEqual({r["text"] for r in evaluation_rows("rf-dev")}, set())
        self.assertTrue({r["text"] for r in evaluation_rows("rf-dev")} <=
                        {r["text"] for r in evaluation_rows("dev")})
        report = dict(protocol=PROTOCOL, complete=True, missing_signal=0, mean_phoneme_error_rate=0.,
                      screen_pass_fraction=1., seed=42, n=1, steps=4, kind="dev", reference_sha256={"v":"hash"},
                      results=[dict(id="1", voice="v", text="a", reading="b", instructions="c")])
        for changes in ({"seed": 7}, {"reference_sha256": {}}, {"steps": 1}, {"results": []}):
            with self.assertRaises(ValueError):
                check_pair(report, dict(report, **changes))

    def test_recovery_keeps_completed_training_and_original_deadline(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "mf-train").mkdir()
            (root / "mf-train/checkpoint_final.pt").touch()
            state = {"status": "incomplete", "started_at": "2026-12-12T00:00:00+00:00", "evaluated_round": 1,
                     "deadline_at": "2026-12-13T00:00:00+00:00", "error": "export failed",
                     "stages": [{"name": name, "status": "completed"} for name in
                                ("export-adapted-rf", "mf-train-1", "round-1-dev", "mf-train-2")]}
            atomic_json(root / "status.json", state)
            recovered, started, deadline, first_round = resume_state(root, 0)
            self.assertEqual(first_round, 2)
            self.assertTrue(completed_stage(recovered, "mf-train-2"))
            self.assertEqual(deadline - started, 24 * 3600 - 120)
            self.assertEqual(recovered["recoveries"][-1]["previous_error"], "export failed")
            self.assertNotIn("error", recovered)
            with self.assertRaisesRegex(RuntimeError, "original deadline"):
                resume_state(root, deadline + 1)
            (root / "mf-train/checkpoint_final.pt").unlink()
            with self.assertRaisesRegex(RuntimeError, "checkpoint"):
                resume_state(root, 0)

    def test_original_phrase_holdout_does_not_leak(self):
        rows = build_corpus()
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        trained = {row["phrase_group"] for row in rows if row["split"] == "train"}
        unseen = {row["phrase_group"] for row in rows if row["split"] == "unseen_phrase"}
        self.assertTrue(trained)
        self.assertTrue(unseen)
        self.assertFalse(trained & unseen)
        self.assertTrue(all(row["context_group"] < 6 for row in rows if row["split"] == "train"))

    def test_development_covers_each_training_phrase_but_no_training_text(self):
        trained = [r for r in build_corpus() if r["split"] == "train" and r["context_group"] < 5]
        dev, test = evaluation_rows("dev"), evaluation_rows("test")
        self.assertEqual({r["phrase_group"] for r in trained}, {r["phrase_group"] for r in dev})
        texts = [{r["text"] for r in group} for group in (trained, dev, test)]
        texts.append({text for _, text, _ in PANEL})
        self.assertEqual(sum(map(len, texts)), len(set.union(*texts)))
        with self.assertRaisesRegex(ValueError, "audio_sha256"):
            verify_split([dict(text="a", audio_sha256="same")], [dict(text="b", audio_sha256="same")])

    def test_trim_keeps_quiet_consonants_and_internal_pause(self):
        import numpy as np
        body = np.r_[np.full(60, .002), np.full(580, .1), np.zeros(180), np.full(500, .1)]
        clean, check = trim_quiet_edges(np.r_[np.zeros(2500), body, np.zeros(920)], 1000)
        np.testing.assert_array_equal(clean, np.r_[np.zeros(120), body, np.zeros(160)])
        self.assertFalse(check["review"])
        self.assertAlmostEqual(activity(clean, 1000)["onset_s"], .18)
        self.assertTrue(trim_quiet_edges(np.zeros(3000), 1000)[1]["review"])
        long_pause = np.r_[np.ones(400), np.zeros(1850), np.ones(600)]
        self.assertIn("pause_s", trim_quiet_edges(long_pause, 1000)[1]["review"])

    def test_first_signal_includes_stalls_only_before_onset(self):
        events = [{"arrival": t, "samples": 100} for t in (.2, .45, 1.)]
        timing = playout(events, 1000, .12)
        self.assertAlmostEqual(timing["signal_start_s"], .47)
        self.assertAlmostEqual(timing["buffer_deficit_s"], .6)
        self.assertIsNone(playout(events, 1000, None)["signal_start_s"])

    def test_target_regression_is_not_hidden_by_a_better_average(self):
        baseline = dict(protocol=PROTOCOL, complete=True, missing_signal=0, mean_phoneme_error_rate=.03,
                        screen_pass_fraction=.95, signal_start_p95_s=.42, rtf_p95=.12)
        candidate = dict(baseline, mean_phoneme_error_rate=.02, screen_pass_fraction=.9, signal_start_p95_s=.8)
        self.assertLess(development_rank(baseline), development_rank(candidate))
        self.assertEqual(len(comparison_flags(candidate, baseline)), 2)
        for changes in ({"complete": False}, {"protocol": "legacy"}):
            with self.assertRaises(RuntimeError):
                development_rank(dict(candidate, **changes))

    def test_held_out_lengths_must_match_the_right_voice(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "valid-manifest.jsonl"
            path.write_text('{"context_group":5,"speaker_id":"qwen-fictional-male","phrase_group":3,"num_frames":100}\n')
            rows = [dict(phrase_group=3, voice="female", seconds=4.)]
            with self.assertRaises(ValueError):
                duration_check(rows, path)
            rows.append(dict(phrase_group=3, voice="male", seconds=3.5))
            self.assertEqual(duration_check(rows, path)["median_bias_s"], -.5)

    def test_stream_preserves_text_across_every_delta_boundary(self):
        text = "今日は、四月一日です。「そうですね。」と答えました。準備中"
        for width in range(1, len(text) + 1):
            buffer = PhraseBuffer()
            pieces = []
            for offset in range(0, len(text), width):
                pieces.extend(buffer.push(text[offset:offset + width]))
            pieces.extend(buffer.push("", final=True))
            self.assertEqual("".join(pieces), text)
            self.assertEqual(buffer.push("", final=True), [])

    def test_unclosed_quote_and_incomplete_number_are_retained(self):
        buffer = PhraseBuffer()
        self.assertEqual(buffer.push("「この部分は。まだ続"), [])
        self.assertEqual(buffer.push("きます。」と話しました。"), ["「この部分は。まだ続きます。」と話しました。"])
        self.assertEqual(buffer.push("価格は1.2"), [])
        self.assertEqual(buffer.push("万円です。"), ["価格は1.2万円です。"])

    def test_optional_connective_boundary_waits_for_lookahead_and_preserves_text(self):
        prefix = "もし週末に時間があったら"
        suffix = "一緒に散歩しませんか"
        for text, expected in ((prefix + suffix, [prefix, suffix]),
                               (prefix + "、" + suffix, [prefix + "、", suffix]),
                               ("「" + prefix + suffix + "」", ["「" + prefix + suffix + "」"]),
                               (prefix + "しいです。", [prefix + "しいです。"])):
            for boundary in range(len(text) + 1):
                buffer = PhraseBuffer(soft_breaks=True)
                chunks = buffer.push(text[:boundary]) + buffer.push(text[boundary:], final=True)
                self.assertEqual(chunks, expected)

    def test_phoneme_tokens_are_scored_as_tokens(self):
        self.assertEqual(edit_distance(["ky", "o", "o"], ["ky", "o", "o"]), 0)
        self.assertEqual(edit_distance(["ky", "o", "o"], ["k", "o"]), 2)

    def test_reading_override_reassembles_text_and_preserves_ambiguous_terms(self):
        rewrite = reading_override({"漸進的": "ぜんしんてき", "漸進": "ぜんしん", "ぜんしんてき": "べつ"})
        buffer = PhraseBuffer()
        self.assertFalse(buffer.push("漸進"))
        phrase, = buffer.push("的に改善します。")
        self.assertEqual(rewrite(phrase), "ぜんしんてきに改善します。")
        self.assertEqual(rewrite("人気のない道"), "人気のない道")
        with self.assertRaises(ValueError):
            reading_override({"人気": ""})

    def test_failed_command_is_not_reported_as_success(self):
        import sys
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            code = run_logged([sys.executable, "-c", "raise SystemExit(7)"],
                              root / "log.txt", timeout=5)
            self.assertEqual(code, 7)
            atomic_json(root / "state.json", {"returncode": code})
            self.assertFalse((root / "state.json.tmp").exists())

    def test_nonfinite_loss_and_timeout_stop_the_stage(self):
        import sys
        import time
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            with self.assertRaisesRegex(RuntimeError, "non-finite"):
                run_logged([sys.executable, "-c", "print('step=1 loss=nan rf=nan')"],
                           root / "nan.log", timeout=5)
            start = time.monotonic()
            with self.assertRaises(TimeoutError):
                run_logged([sys.executable, "-c", "import time; time.sleep(10)"],
                           root / "timeout.log", timeout=0.1)
            self.assertLess(time.monotonic() - start, 3)


if __name__ == "__main__":
    unittest.main()
