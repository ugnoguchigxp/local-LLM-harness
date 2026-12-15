import unittest

import numpy as np
import torch
from torch.nn import functional as F

from qwen_adapter import leading, predict, project
from qwen_panel import prefix, trigger
from qwen_report import compare, gated_preview, metrics
from qwen_stream import accepted_count, finish_time, rollback


class QwenTest(unittest.TestCase):
    def test_trigger_uses_block_end_and_context(self):
        class Fake:
            def __init__(self):
                self.calls = []

            def run(self, _, data):
                self.calls.append(data["input"])
                return np.array([.5 if len(self.calls) == 2 else .1]), data["state"]

        vad = Fake()
        pcm = np.arange(1800, dtype=np.float32)
        self.assertEqual(trigger(vad, pcm), 1024)
        np.testing.assert_array_equal(vad.calls[1][0], pcm[448:1024])

    def test_history_can_be_short_and_future_cannot_change_input(self):
        pcm = np.arange(2000, dtype="float32")
        x = prefix(pcm, 512, 32)
        self.assertEqual(len(x), 288 * 16)
        self.assertEqual(x[-1], 1023)
        pcm[1024:] = -1
        np.testing.assert_array_equal(x, prefix(pcm, 512, 32))
        with self.assertRaises(ValueError):
            prefix(pcm, 512, 300)

    def test_token_rollback_does_not_split_unicode(self):
        def decode(seq):
            return bytes(seq).decode("utf8", errors="replace")

        self.assertEqual(decode(rollback(list("発話".encode()), decode, 1)), "発")
        self.assertEqual(rollback([12, 13], decode), [])

    def test_draft_cannot_accept_tokens_after_first_mismatch(self):
        self.assertEqual(accepted_count([1, 2, 3], [1, 5, 3, 4]), 1)
        self.assertEqual(accepted_count([1, 2, 3], [1, 2, 3, 4]), 3)
        self.assertEqual(accepted_count([], [4]), 0)

    def test_service_clock_counts_queue_and_wait(self):
        self.assertEqual(finish_time(2050, 2000, 150), 2200)
        self.assertEqual(finish_time(1500, 2000, 150), 2150)

    def test_gate_counts_misses_and_backlog_without_oracle(self):
        cases = [("今", .9, "明", .95), ("え", .5, "明", .9), ("。", .99, "か", .2)]
        rows = {str(i): dict(results=[dict(text=a, confidence=p, wait=320, ms=400),
                                     dict(text=b, confidence=q, wait=640, ms=100)])
                for i, (a, p, b, q) in enumerate(cases)}
        refs = {k: "明日" for k in rows}
        s = gated_preview(compare(rows, refs, refs))
        self.assertEqual((s["shown"], s["correct"], s["withheld"]), (2, 1, 1))
        self.assertEqual(s["trigger_to_display"]["p50"], 770)

    def test_first_letter_and_revocation(self):
        self.assertEqual(leading("「７人です」"), "7人です」")
        self.assertEqual(leading("。\ufffd"), "")
        row = dict(results=[dict(text=t, ms=90, wait=i * 320, confidence=.99)
                            for i, t in enumerate(("今日", "金", "今日"))])
        series = compare({"k": row}, {"k": "「今日の」"}, {"k": "今日は"})
        self.assertEqual(metrics(series[0])["correct"], 1)
        self.assertEqual(metrics(series[0])["stable"], 0)
        self.assertEqual(metrics(series[0])["cutoff"][128]["correct"], 0)
        self.assertEqual(metrics(series[640])["stable"], 1)
        self.assertEqual(metrics(series[640])["cutoff"][0]["correct"], 0)

    def test_restricted_update_matches_full_softmax_and_argmax(self):
        torch.manual_seed(7)
        x, w = torch.randn(8, 12), torch.randn(20, 12)
        chosen = torch.tensor([3, 5, 8])
        base, mass, scores, ids = project(x, w, chosen)
        delta = torch.randn_like(base)
        adjusted = x @ w.T
        adjusted[:, chosen] += delta
        labels = torch.randint(3, (8,))
        loss = F.cross_entropy(torch.cat([base + delta, mass[:, None]], 1), labels)
        torch.testing.assert_close(loss, F.cross_entropy(adjusted, chosen[labels]))
        torch.testing.assert_close(predict(base + delta, chosen, scores, ids), adjusted.argmax(-1))


if __name__ == "__main__":
    unittest.main()
