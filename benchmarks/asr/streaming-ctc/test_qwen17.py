import csv
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from types import SimpleNamespace

import torch

from qwen17_labels import cuts, inspect, labels
from qwen17_round import compare_audio, newest, stops
from qwen17_resync import generate_resync
from qwen17_score import export_pairs, gated, report, reuse_body, score
from qwen17_train import LoRA, forward, schedule, targets
from qwen17_windows import reusable
from qwen_stream import repeating


class StreamingTrial(unittest.TestCase):
    def test_repeating_partial(self):
        self.assertFalse(repeating([]))
        self.assertFalse(repeating([3, 4, 5]*3))
        self.assertTrue(repeating([1] + [3, 4, 5]*4))
        self.assertFalse(repeating([3, 4, 5]*4 + [2]))

    def test_last_cut_is_unique(self):
        for n in (80, 160, 640, 1280, 1920, 2000, 4000):
            for delta in (-1, 0, 1):
                end = n*16+delta
                for trial in (cuts(end), stops(end, 2000)):
                    self.assertEqual(trial, sorted(set(trial)))
                    self.assertEqual(trial[-1], end)

    def test_pending_audio(self):
        due = stops(16*4300, 1280)
        self.assertEqual(newest(due, 1, 3839), 1)
        self.assertEqual(newest(due, 1, 3840), 2)
        self.assertEqual(newest(due, 1, 4300), 3)

    def test_resync_does_not_skip_verification(self):
        class Inputs(dict):
            __getattr__ = dict.__getitem__

        class Cache(list):
            def crop(self, n):
                del self[n:]

        target = [5, 2, 4, 6, 2, 9, 8]
        def run(input_ids, past_key_values, use_cache):
            logits = []
            for value in input_ids[0].tolist():
                past_key_values.append(value)
                seen = list(past_key_values)[1:]
                nxt = (target + [151645])[len(seen)] if seen == target[:len(seen)] else 7
                logits.append(nxt)
            scores = torch.zeros(1, len(logits), 151646)
            scores[0, torch.arange(len(logits)), logits] = 1
            return SimpleNamespace(last_hidden_state=scores, past_key_values=past_key_values)

        def prefill(data, cache, keep):
            out = run(data.input_ids, Cache(), cache)
            return out.last_hidden_state[:, -keep:], None, out.past_key_values

        asr = SimpleNamespace(inputs=lambda _: Inputs(input_ids=torch.tensor([[1]])),
                              net=SimpleNamespace(model=run, lm_head=lambda x: x),
                              prefill=prefill, decode=str)
        for draft in [[], target, [5, 1, 2, 4, 3, 6, 2, 9, 8], [5, 6, 2, 2, 9, 8], [5]*250]:
            ids, event = generate_resync(asr, None, draft)
            self.assertTrue(event["ended"])
            self.assertEqual(target, ids)
        # One valid continuation followed by a wrong token. Rejection must
        # rewind the cache to the accepted prefix, including the fixed IDs.
        progress = []
        ids, event = generate_resync(asr, None, [], fixed=target[:2],
                                     lookahead=lambda seen: target[len(seen):len(seen)+1]+[42],
                                     on_progress=lambda ms, text: progress.append(text))
        self.assertEqual(target, ids)
        self.assertTrue(event["ended"])
        self.assertEqual(event["fixed"], 2)
        self.assertGreater(event["hits"], 0)
        self.assertGreater(event["proposed"], event["hits"])
        self.assertTrue(all("42" not in item for item in progress))

    def test_window_not_assumed_safe(self):
        x = torch.zeros(2, 802)
        a = torch.zeros(106, 4)
        self.assertIsNone(compare_audio((x[:, :-1], a), (x, a)))
        b = a.clone()
        b[103] += 1
        self.assertEqual(compare_audio((x, a), (x, b)), dict(mel=0., encoded=1., windows=1))

    def test_cache_is_a_contiguous_unchanged_prefix(self):
        old = torch.zeros(1, 3, 2402)
        new = torch.zeros(1, 3, 2510)
        self.assertEqual(reusable(old, new, 800), 3)
        self.assertEqual(reusable(old[..., :-1], new, 800), 2)
        new[0, 2, 800] = 1
        self.assertEqual(reusable(old, new, 800), 1)
        new[0, 1, 0] = 1
        self.assertEqual(reusable(old, new, 800), 0)

    def test_reject_incomplete_greedy(self):
        target = [10, 11, 12]
        self.assertEqual(inspect(target, [10, 11, 19, 151645]), (2, False))
        self.assertEqual(inspect(target, [10, 151645, 12, 100]), (1, True))
        self.assertEqual(inspect(target, [*target, 151645]), (3, True))
        self.assertEqual(inspect(target, [*target, 10]), (3, False))

    def test_only_whole_earlier_hypotheses(self):
        rows = [dict(matched=k, complete=c) for k, c in
                [(2, False), (1, True), (2, False), (3, True), (2, False)]]
        labels(rows, [10, 11, 12], str)
        self.assertEqual([r["k"] for r in rows], [0, 1, 1, 1, 3])
        self.assertEqual([r["group"] for r in rows], ["hold", "stable", "hold", "hold", "full"])

    def test_numeric_and_units(self):
        self.assertEqual(score({"f": "三十分"}, {"f": "30分"})["canonical"], 100)
        self.assertEqual(score({"f": "三十分"}, {"f": "30秒"})["matched"], 0)
        with self.assertRaises(ValueError):
            score({"a": "一"}, {"b": "一"})

    def test_paired_export(self):
        early = [dict(wait=w, token=2, ms=100., text="三") for w in (80, 320, 640)]
        probe = dict(name="a", early=early)
        event = dict(text="30分", available=2000)
        body = dict(probe, events=[event], skipped=0, after_eof=550.)
        paired = reuse_body([probe], [body])
        with TemporaryDirectory() as out:
            path = Path(out) / "results.csv"
            export_pairs(path, {"a": "三十分"}, {"trial": paired})
            with path.open(encoding="utf-8-sig") as f:
                row, = csv.DictReader(f)
                self.assertEqual(row["trial 200ms内正解"], "1")
                self.assertEqual(row["trial 編集距離"], "0")
        with self.assertRaises(ValueError):
            reuse_body([probe], [dict(body, name="b")])

    def test_serial_deadline_and_abstention(self):
        rows = [dict(name=n, early=[dict(wait=w, text=text, confidence=.95, ms=ms)
                     for w, ms in [(80, 140), (320, 400), (640, 100)]])
                for n, text in (("a", "空"), ("b", ""))]
        refs = {"a": "空", "b": "海"}
        self.assertEqual(gated(refs, rows, "agreement")["shown800"], 0)
        result = report(refs, rows)
        self.assertEqual(result["confidence"]["shown800"], 1)
        self.assertEqual(result["preview"]["correct200"], 0)
        self.assertEqual(result["preview"]["correct"], 1)
        with self.assertRaises(ValueError):
            report(refs, rows[::-1])


class LearningTrial(unittest.TestCase):
    def test_empty_partial_and_end(self):
        self.assertEqual(targets([-100], "hold"), ([-100], [0]))
        self.assertEqual(targets([3, -100], "stable"), ([3, -100], [1, 0]))
        self.assertEqual(targets([3, 151645], "full"), ([3, 151645], [-100, -100]))
        rows = [(None, torch.ones((1, 4)), [-100], "hold")]
        gate = torch.nn.Linear(4, 1)
        ce, bce = forward(rows, None, gate, "cpu")
        self.assertEqual(ce.item(), 0)
        self.assertTrue(torch.isfinite(bce))
        bce.backward()
        self.assertGreater(gate.bias.grad.item(), 0)

    def test_mix_per_batch(self):
        parent = dict(full=["f"], stable=["s"], hold=["w"])
        for b in schedule([parent], "t3", 2, 42):
            self.assertEqual(b, list("ffffssww"))
        with self.assertRaises(ValueError):
            next(schedule([dict(parent, stable=[])], "t1", 1, 42))

    def test_low_rank_merge(self):
        x = torch.randn(2, 3)
        base = torch.nn.Linear(3, 5, bias=False).requires_grad_(False)
        update = LoRA(base)
        torch.testing.assert_close(update(x), base(x))
        with torch.no_grad():
            update.b.weight.fill_(.01)
        merged = base.weight + 2 * update.b.weight @ update.a.weight
        torch.testing.assert_close(update(x), x @ merged.T)
