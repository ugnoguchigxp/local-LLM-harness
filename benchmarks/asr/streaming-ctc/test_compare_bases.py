import unittest
from pathlib import Path
import os
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import torch

from compare_asr_bases import SERIAL, checked, hits, paired, serial, summary
from asr_candidate_report import fits_api
from asr_numbers import number_status, quantities
from granite_compare import run_one
from kana_prefix_replay import arrivals, replay
from lang_report import classify
from lang_update import JAPANESE, LANGUAGE, boost_language
from qwen_stream import replay as replay_qwen


class BaseComparisonTest(unittest.TestCase):
    def test_forced_languages_are_not_counted_as_detections(self):
        records = {"a": {"text": "現地", "detected": None}}
        report, hits = classify(records, {"a": "現地で"})
        self.assertIsNone(report["labels"])
        self.assertTrue(hits["a"])

    def test_residual_only_changes_the_language_decision(self):
        head = torch.nn.Identity()
        prompt = torch.zeros(2, 2, LANGUAGE + 1)
        prompt[0, -1, LANGUAGE] = 1.
        step = torch.zeros(2, 1, LANGUAGE + 1)
        state = {"weight": torch.zeros(1, LANGUAGE + 1), "bias": torch.ones(1)}
        with boost_language(head, state):
            self.assertTrue(torch.equal(head(prompt.clone()), prompt))
            tagged = head(step.clone())
            self.assertTrue(tagged[0, 0, JAPANESE].item() > 0)
            self.assertEqual(torch.count_nonzero(tagged).item(), 1)
            self.assertTrue(torch.equal(head(step.clone()), step))
            head(prompt)
        self.assertTrue(torch.equal(head(step.clone()), step))

    def test_counter_spelling_is_interchangeable(self):
        for a, b in [("三十分", "３０分"), ("百八枚", "108枚"), ("一日", "1日"),
                     ("1万9500平方キロメートル", "19,500km²"), ("千枚", "1,000枚"),
                     ("八十パーセント", "80%"), ("二〇二六年", "2026年"), ("ふたり", "2人")]:
            self.assertEqual(quantities(a), quantities(b))

    def test_units_and_numbers_must_match_independently(self):
        ref = quantities("30分")[1]
        self.assertEqual(number_status(ref, quantities("三十分")[1]), "一致")
        self.assertEqual(number_status(ref, quantities("三十秒")[1]), "単位に差")
        self.assertEqual(number_status(ref, quantities("十三分")[1]), "数値または個数に差")
        self.assertNotEqual(quantities("百八杯")[1], quantities("108枚")[1])
        self.assertNotEqual(quantities("1平方キロメートル"), quantities("1平方メートル"))

    def test_non_numeric_words_are_preserved(self):
        s = "唯一の銀行で一時的に十分な休憩を取った。一部の人が数十人を迎えた。"
        self.assertEqual(quantities(s), (s, []))

    def test_granite_api_duration_limit(self):
        self.assertTrue(fits_api(192000))
        self.assertFalse(fits_api(192001))

    def test_granite_silence_and_truncation_yield_no_credit(self):
        session = Mock()
        tc = SimpleNamespace(OutputRepetition=ValueError, OutputTruncated=OverflowError)
        silent = run_one(session, np.zeros(1600), tc)
        self.assertEqual(silent["text"], "")
        session.run.assert_not_called()
        session.run.side_effect = OverflowError()
        failure = run_one(session, np.ones(1600), tc)
        self.assertEqual(failure["error"], "OverflowError")
        self.assertEqual(failure["text"], "")

    def test_batch_backend_does_not_supply_token_confidence(self):
        ref = {"1": dict(first="あ", kana="あ")}
        pred = {"1": dict(first="あ", kana="あ", elapsed=200, confidence=None)}
        result = summary(pred, ref, 200, True)
        self.assertEqual(result["correct"], 1)
        self.assertNotIn("shown_90", result)

    def test_draft_verification_preserves_fixed_text(self):
        recognizer = SimpleNamespace(first=lambda _: ({"ms": 50}, None), decode=lambda _: "声")
        signal = np.zeros(4096 + 3*32000, dtype=np.float32)
        for every, second in [(False, []), (True, [1, 2, 3, 4, 5, 6])]:
            with patch("qwen_stream.generate", side_effect=lambda *a: (list(range(1, 7)), {"ms": 100})) as gen:
                result = replay_qwen(recognizer, signal, 4096, verify_last=not every, verify_all=every)
                self.assertEqual(gen.call_args_list[1].args[-1], second)
                self.assertEqual(gen.call_args_list[2].args[2], [1])
                self.assertEqual(gen.call_args_list[2].args[-1], [2, 3, 4, 5, 6])
                self.assertEqual(result["after_eof"], 100)

    def test_late_or_unreadable_tokens_are_not_correct(self):
        refs = {k: dict(kana="あ", first="ア", text="ア") for k in ("a", "b", "c", "d")}
        token = dict(first="あ", kana="あ", elapsed=200, confidence=.95)
        items = dict(a=token, b=dict(token, elapsed=200.01), c=None,
                     d=dict(token, first="", kana=""))
        stats = summary(items, refs, 200, True)
        self.assertEqual(stats["kana_correct"], 1)
        self.assertEqual(stats["direct"], {"n": 4, "correct": 1})
        self.assertEqual(stats["correct"], 0)
        self.assertEqual(stats["shown_90"], 1)
        self.assertEqual(sum(hits(items, refs, 199).values()), 0)

    def test_cannot_change_trigger_or_duplicate_recordings(self):
        row = dict(name="a", trigger=512)
        with self.assertRaises(ValueError):
            checked([row, row], {"a": 512})
        with self.assertRaises(ValueError):
            checked([row], {"a": 1024})

    def test_paired_resampling_groups_repeated_sentence(self):
        rows = {name: {"text": "同じ文"} for name in ("a", "b")}
        result = paired(rows, dict(a=True, b=False), dict(a=False, b=False))
        self.assertEqual(result["ci95"], [50, 50])

    def test_available_audio_never_exceeds_current_clock(self):
        for start in (4096, 4288):
            clock = list(arrivals(start, start + 16000, False))
            self.assertTrue(all(pos <= start + t * 16 for pos, t in clock))
            self.assertEqual(clock[0], (3840, 0))
        self.assertEqual(list(arrivals(4096, 4160, False))[-1], (4160, 4))
        self.assertEqual(next(arrivals(5120, 6000, True)), (320, -300))

    def test_replay_queues_behind_pending_work_and_counts_revision(self):
        token = dict(first="雨", kana="あ", confidence=.95, ms=50)
        rows = {"x": dict(first="雨", kana="あ")}
        arms = {w: {"x": token} for w in SERIAL}
        arms[128] = {"x": dict(token, confidence=.1, ms=160)}
        arms[416] = {"x": dict(token, first="飴")}
        result = serial(arms, rows, rows)
        self.assertEqual(result[224]["returned"], 0)  # 128 + 160 + 50 > 300
        self.assertEqual(result[320]["first_stable_correct"], 0)
        self.assertEqual(result[320]["kana_stable_correct"], 1)

    @unittest.skipUnless("ASR_TRIAL_DIR" in os.environ, "requires the staged Kikimimi release")
    @torch.inference_mode()
    def test_preview_and_partial_tail_match_stock_live_feed(self):
        from phase20 import preview_class
        from replay import load_run
        from qwen_panel import prefix

        root = Path(os.environ["ASR_TRIAL_DIR"])
        model = load_run(root)
        from stream_cache import Stream, Live
        for tail in (0, 50, 320, 501):
            pcm = np.random.default_rng(42).normal(0, .03, size=640*34 + tail).astype("float32")
            end = 4096
            test = replay(model, preview_class(Stream), pcm, end, complete=True)
            live = Live(model)
            x = np.concatenate((prefix(pcm, end, 0), pcm[end:]))
            done, _ = live.push(torch.from_numpy(x[:640*34]))
            expected = done + live.s.feed(x[640*34:], end=True)
            self.assertEqual(test["text"], expected)
