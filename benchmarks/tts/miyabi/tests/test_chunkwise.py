"""Run with the pinned Miyabi trial venv, the benchmark and v4 on PYTHONPATH."""

import unittest

import torch
from train_chunkwise import block_mask, mse_per_utterance, speaker_name


class ChunkwiseTests(unittest.TestCase):
    def setUp(self):
        self.valid = torch.tensor([[True, True, True, False]])
        self.conditions = (
            None,
            torch.tensor([[True, False]]),
            None,
            torch.tensor([[True]]),
            None,
            torch.tensor([[False, True]]),
        )

    def test_same_block_is_visible_and_padding_stays_hidden(self):
        mask = block_mask(self.valid, self.conditions, 2)[0, 0]
        self.assertEqual(mask[:2, :4].tolist(), [[True, True, False, False]] * 2)
        self.assertEqual(mask[2, :4].tolist(), [True, True, True, False])
        self.assertEqual(mask[:, 4:].tolist(), [[True, False, True, False, True]] * 4)

    def test_full_phrase_control(self):
        full = block_mask(self.valid, self.conditions, 0)
        torch.testing.assert_close(full, block_mask(self.valid, self.conditions, 4))
        self.assertTrue(full[0, 0, 0, 2])

    def test_future_audio_is_irrelevant_to_first_block(self):
        mask = block_mask(self.valid, self.conditions, 2)
        q = torch.ones(1, 1, 4, 2)
        k = torch.ones(1, 1, mask.size(-1), 2)
        v = torch.zeros_like(k)
        shifted = v.clone()
        shifted[:, :, 2] += 10
        attention = torch.nn.functional.scaled_dot_product_attention
        a = attention(q, k, v, attn_mask=mask)
        b = attention(q, k, shifted, attn_mask=mask)
        torch.testing.assert_close(a[:, :, :2], b[:, :, :2])
        self.assertGreater((a[:, :, 2] - b[:, :, 2]).abs().max().item(), 0)

    def test_validation_uses_each_utterance_once(self):
        actual = torch.tensor([[[2.0], [30.0]], [[1.0], [1.0]]])
        valid = torch.tensor([[True, False], [True, True]])
        errors = mse_per_utterance(actual, torch.zeros_like(actual), valid)
        self.assertEqual(errors.tolist(), [4.0, 1.0])

    def test_reference_mapping(self):
        for key, expected in [
            ("qwen-fictional-female", "female"),
            ("qwen-clear-female", "clear-female"),
            ("replay-male", "male"),
        ]:
            self.assertEqual(speaker_name({"speaker_id": key}), expected)


if __name__ == "__main__":
    unittest.main()
