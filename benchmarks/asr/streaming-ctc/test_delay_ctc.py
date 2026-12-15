import itertools
import unittest

import torch
import torch.nn.functional as F

from delay_ctc import delay_ctc, peak_first


class DelayCTCTest(unittest.TestCase):
    def setUp(self):
        torch.manual_seed(42)

    def assert_loss_and_grad(self, got, want, logits):
        torch.testing.assert_close(got, want, atol=1e-9, rtol=1e-9)
        g = torch.autograd.grad(got.sum(), logits)[0]
        ref = torch.autograd.grad(want.sum(), logits)[0]
        torch.testing.assert_close(g, ref, atol=1e-9, rtol=1e-9)

    def test_matches_native_ctc_at_zero(self):
        x = torch.randn(3, 8, 5, dtype=torch.float64, requires_grad=True)
        y = torch.tensor([[1, 1, 2], [3, 4, 0], [0, 0, 0]])
        frames, lengths = torch.tensor([8, 6, 5]), torch.tensor([3, 2, 0])
        ref = F.ctc_loss(x.log_softmax(-1).transpose(0, 1), y, frames, lengths, reduction="none")
        self.assert_loss_and_grad(delay_ctc(x, y, frames, lengths), ref, x)

    def test_peak_first_uses_detached_future_and_ignores_padding(self):
        x = torch.randn(3, 5, 4, dtype=torch.float64, requires_grad=True)
        lengths = torch.tensor([5, 3, 1])
        got = peak_first(x, lengths)
        prob = (x.detach() / 10).softmax(-1)
        expected_grad = torch.zeros_like(x)
        for b, n in enumerate(lengths):
            here, later = prob[b, :n - 1], prob[b, 1:n]
            torch.testing.assert_close(got[b], (later * (later.log() - here.log())).sum())
            expected_grad[b, :n - 1] = (here - later) / 10
        torch.testing.assert_close(torch.autograd.grad(got.sum(), x)[0], expected_grad)

    def test_penalty_matches_all_paths(self):
        for seq in ([], [1], [1, 1], [2, 1]):
            x = torch.randn(1, 6, 3, dtype=torch.float64, requires_grad=True)
            logp = x[0].log_softmax(-1)
            scores = []
            for path in itertools.product(range(3), repeat=5):
                onset = [t for t, c in enumerate(path) if c and (not t or path[t - 1] != c)]
                if [path[t] for t in onset] == seq:
                    scores.append(sum(logp[t, c] for t, c in enumerate(path)) + .2 * sum(2 - t for t in onset))
            want = -torch.logsumexp(torch.stack(scores), 0)
            got = delay_ctc(x, torch.tensor([seq], dtype=torch.long),
                            torch.tensor([5]), torch.tensor([len(seq)]), .2)
            self.assert_loss_and_grad(got[0], want, x)

    def test_rejects_infeasible_repeats_and_blanks(self):
        for labels in ([2, 2], [0, 1]):
            with self.assertRaises(ValueError):
                delay_ctc(torch.randn(1, 2, 3), torch.tensor([labels]), torch.tensor([2]), torch.tensor([2]))


if __name__ == "__main__":
    unittest.main()
