import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from safetensors.torch import save_file
import torch

from qwen_adapter import project
from qwen_ja_features import teacher_input
from qwen_ja_output import punctuation
from qwen_ja_report import full, read_transcripts
from qwen_ja_train import adjusted_logits, batch, examples, order_hash, schedule


class JapaneseTrainingTest(unittest.TestCase):
    def test_punctuation_tokens_never_include_words_or_empty_fragments(self):
        for text in ("、", "。」", "・"):
            self.assertTrue(punctuation(text))
        for text in ("", "朝、", "3", "  ", "�"):
            self.assertFalse(punctuation(text))

    def test_frozen_vocabulary_keeps_full_loss_and_punctuation_gradient(self):
        hidden = torch.tensor([[.1, .3], [.5, .2]])
        weight = torch.arange(12, dtype=torch.float32).reshape(6, 2) * .1
        selected = torch.tensor([1, 3, 5])
        delta = torch.tensor([[.2, -.1]], requires_grad=True)
        original = adjusted_logits(hidden @ weight.T, hidden, selected[1:2], delta)
        direct = torch.nn.functional.cross_entropy(original, selected[:2])
        base, mass, _, _ = project(hidden, weight, selected)
        restricted = adjusted_logits(base, hidden, torch.tensor([1]), delta)
        compressed = torch.nn.functional.cross_entropy(torch.cat([restricted, mass[:, None]], 1),
                                                       torch.tensor([0, 1]))
        torch.testing.assert_close(compressed, direct)
        torch.testing.assert_close(torch.autograd.grad(compressed, delta), torch.autograd.grad(direct, delta))

    def test_fixed_batches_consume_each_epoch_in_full(self):
        rows = [{"name": str(i)} for i in range(100)]
        steps = list(schedule(rows, 42))
        self.assertEqual(len(steps), 160)
        self.assertEqual({len(s) for s in steps}, {8})
        trace = [int(r["name"]) for step in steps for r in step]
        for start in range(0, 1200, 100):
            self.assertEqual(sorted(trace[start:start+100]), list(range(100)))
        self.assertEqual(order_hash(steps), order_hash(schedule(rows, 42)))
        self.assertNotEqual(order_hash(steps), order_hash(schedule(rows, 73)))

    def test_mixed_check_belongs_to_first_clip(self):
        with TemporaryDirectory() as location:
            root = Path(location)
            for k, part in enumerate(("synth", "real")):
                rows = [dict(name=f"{part}-{i}") for i in range(100)]
                (root / f"{part}.json").write_text(json.dumps(rows))
                save_file({"check/0": torch.tensor(k), f"{part}-0/0": torch.tensor(k)},
                          root / f"{part}.safetensors")
            for n in (0, 50, 100):
                rows, features = examples(root, n)
                self.assertEqual(sum(r["name"].startswith("real-") for r in rows), n)
                self.assertEqual(features["check/0"], features[rows[0]["name"] + "/0"])

    def test_last_label_is_never_exposed(self):
        model = SimpleNamespace(config=SimpleNamespace(audio_token_id=99),
                                get_audio_features=lambda *_: torch.tensor([[42.]]),
                                get_input_embeddings=lambda: lambda t: t.float().unsqueeze(-1))
        x = SimpleNamespace(input_ids=torch.tensor([[1, 99, 3]]),
                            input_features=None, feature_attention_mask=None)
        self.assertEqual(teacher_input(model, x, [4, 5, 6]).flatten().tolist(), [1, 42, 3, 4, 5])
        self.assertEqual(teacher_input(model, x, [4]).flatten().tolist(), [1, 42, 3])

    def test_no_loss_on_prompts_or_padding_and_equal_weight_per_file(self):
        rows = [dict(name="a", target=[1, 2], first=7), dict(name="b", target=[3], first=8)]
        features = {f"{k}/{ms}": torch.ones(size if not ms else 2, 4)
                    for k, size in [("a", 5), ("b", 3)] for ms in [0, 128, 320]}
        x, idx, labels, weights = batch(rows, features, .1, "cpu")
        self.assertEqual(x.shape, (6, 5, 4))
        self.assertEqual(idx.tolist(), [3, 4, 6, 11, 17, 21, 26])
        self.assertEqual(labels.tolist(), [1, 2, 7, 7, 3, 8, 8])
        torch.testing.assert_close(weights, torch.tensor([.25, .25, .025, .025, .5, .025, .025]))

    def test_output_delta_has_gradients_and_leaves_other_logits_unchanged(self):
        hidden = torch.ones(1, 2, 3)
        logits = torch.zeros(1, 2, 5)
        delta = torch.nn.Parameter(torch.ones(2, 3))
        result = adjusted_logits(logits, hidden, torch.tensor([4, 1]), delta)
        self.assertEqual(result[0, 1].tolist(), [0, 3, 0, 0, 3])
        self.assertFalse(logits.any())
        result.sum().backward()
        torch.testing.assert_close(delta.grad, torch.full((2, 3), 2.))

    def test_duplicate_transcript_is_not_silently_dropped(self):
        with TemporaryDirectory() as location:
            root = Path(location)
            rows = [dict(name=k, seconds=1, text=k) for k in ("a", "b")]
            for part, row in zip(("synthetic", "fleurs"), rows, strict=True):
                (root / f"base-{part}.jsonl").write_text(json.dumps(row) + "\n")
            self.assertEqual(read_transcripts(root, "base", rows), {"a": "a", "b": "b"})
            with (root / "base-fleurs.jsonl").open("a") as f:
                print(json.dumps(rows[-1]), file=f)
            with self.assertRaises(ValueError):
                read_transcripts(root, "base", rows)

    @patch("qwen_ja_report.phonetic", lambda t: t.removesuffix("。"))
    def test_paired_gain_averages_seeds_without_counting_extra_files(self):
        rows = [dict(name="a", text="はい。", group="one", kana="はい")]
        baseline = {"a": "はい"}
        result = full(rows, [{"a": "はい。"}, baseline], baseline)
        self.assertEqual(result["written"]["clips"], 1)
        self.assertEqual(result["written"]["errors"], [0, 1])
        self.assertEqual(result["no_punctuation"]["exact"], [1, 1])
        self.assertEqual(result["kana"]["cer_pct"], 0)
        self.assertAlmostEqual(result["accuracy_gain_95_pp"][0], 100/6)
