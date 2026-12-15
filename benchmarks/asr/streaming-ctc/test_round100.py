import itertools
import os
from pathlib import Path
import random
import unittest

import torch

from panel_eval import events
from kikimimi import load_release
from phase20 import preview_class
from quant_trial import convert, model_size
from replay import early_stream_class
from round100 import delayed_kl, trimmed_frames
from skip_trial import skips
from transducer import fastemit


class IterationTest(unittest.TestCase):
    @unittest.skipUnless(os.getenv("ASR_TRIAL_DIR"), "requires locally staged Kikimimi release")
    @torch.inference_mode()
    def test_int8_layer_selection_keeps_source_unchanged(self):
        model = load_release(Path(os.environ["ASR_TRIAL_DIR"]))
        if "x86" not in torch.backends.quantized.supported_engines:
            self.skipTest("PyTorch x86 quantization backend unavailable")
        previous = torch.backends.quantized.engine
        self.addCleanup(setattr, torch.backends.quantized, "engine", previous)
        torch.backends.quantized.engine = "x86"
        before = model_size(model)
        for name, count in [("ffn", 48), ("linear", 74)]:
            net = convert(model, name)
            info = model_size(net)
            self.assertEqual(info["layers"], count)
            self.assertLess(info["state_bytes"], before["state_bytes"])
            logits, _ = net(torch.zeros(1, 3200), torch.tensor([3200]))
            self.assertTrue(torch.isfinite(logits).all())
        self.assertEqual(before, model_size(model))

    def test_delayed_kl_direction_and_limits(self):
        torch.manual_seed(8)
        x = torch.randn(2, 5, 4, dtype=torch.double, requires_grad=True)
        teacher = torch.randn_like(x).log_softmax(-1).requires_grad_()
        lengths = [5, 3]
        for d in (0, 1, 2):
            got = delayed_kl(x, teacher, torch.tensor(lengths), d)
            logp = x.log_softmax(-1)
            terms = []
            for b, n in enumerate(lengths):
                for t in range(n):
                    terms.append(min((q.exp() * (q - teacher[b, t])).sum()
                                     for q in logp[b, t:min(n, t + d + 1)]))
            want = sum(terms) / sum(lengths)
            torch.testing.assert_close(got, want)
            gx, gy = torch.autograd.grad(got, (x, teacher), allow_unused=True)
            torch.testing.assert_close(gx, torch.autograd.grad(want, x)[0])
            self.assertIsNone(gy)

    def test_trim_does_not_count_tail_and_preserves_repeats(self):
        class FullCut(random.Random):
            def randint(self, a, b):
                return b

        # 32 pre-roll + 101 mel frames gives 34 encoded frames. Removing 300 ms
        # leaves 26, insufficient for 15 repeated labels separated by blanks.
        rows = [dict(seconds=1.)] * 2
        targets = torch.ones(2, 15, dtype=torch.long)
        lengths = torch.tensor([1, 15])
        self.assertEqual(trimmed_frames(rows, targets, lengths, FullCut(), 300).tolist(), [26, 34])
        self.assertEqual(trimmed_frames(rows, targets, lengths, FullCut(), 500).tolist(), [34, 34])
        self.assertEqual(trimmed_frames(rows, targets, lengths, FullCut(), 0, 160).tolist(), [38, 38])

    def test_strict_blank_threshold_and_history(self):
        blank = torch.tensor([[1., 1., 1., .9, 1., 1., 1., .99]])
        self.assertEqual(skips(blank, .9).int().tolist(), [[0, 0, 1, 0, 0, 0, 1, 1]])

    def test_transducer_does_not_collapse_repeated_characters(self):
        self.assertEqual(list(events([[1, 1], [], [1]], True)), [(0, 1), (0, 1), (2, 1)])
        self.assertEqual(list(events([1, 1, 0, 1], False)), [(0, 1), (3, 1)])

    @unittest.skipUnless(os.getenv("ASR_TRIAL_DIR"), "requires locally staged Kikimimi release")
    @torch.inference_mode()
    def test_preview_uses_only_half_a_block_and_keeps_live_boundaries(self):
        model = load_release(Path(os.environ["ASR_TRIAL_DIR"]))
        from stream_cache import Live, Stream

        torch.manual_seed(100)
        normal = Live(model, min_sec=.08, max_sec=.32, pause_sec=.08)
        early = Live(model, min_sec=.08, max_sec=.32, pause_sec=.08)
        normal.s = early_stream_class(Stream)(model)
        early.s = preview_class(Stream)(model)
        for chunk in [*torch.randn(12, 640), *torch.zeros(4, 640), *torch.randn(2, 640)]:
            before = early.s.pos
            early.s.preview(chunk[:320])
            self.assertEqual(early.s.pos, before + 1)
            self.assertEqual(normal.push(chunk), early.push(chunk))
            torch.testing.assert_close(normal.s.wav, early.s.wav)
            self.assertEqual(normal.s.at, early.s.at)
        self.assertEqual(normal.flush(), early.flush())

    def test_fastemit_label_gradients_match_exhaustive_alignment(self):
        torch.manual_seed(33)
        x = torch.randn(1, 3, 3, 4, requires_grad=True)
        labels = torch.tensor([[1, 2]])
        for weight in (0., .004, .5):
            got = fastemit(x, labels, torch.tensor([3]), torch.tensor([2]), weight)
            lp = x.log_softmax(-1)[0]
            scores = []
            for times in itertools.combinations_with_replacement(range(3), 2):
                u = 0
                score = 0
                for t in range(3):
                    while u < 2 and t == times[u]:
                        edge = lp[t, u, labels[0, u]]
                        score = score + edge + weight * (edge - edge.detach())
                        u += 1
                    score = score + lp[t, u, 0]
                scores.append(score)
            want = -torch.logsumexp(torch.stack(scores), 0)
            torch.testing.assert_close(got[0], want)
            torch.testing.assert_close(torch.autograd.grad(got.sum(), x)[0], torch.autograd.grad(want, x)[0])


if __name__ == "__main__":
    unittest.main()
