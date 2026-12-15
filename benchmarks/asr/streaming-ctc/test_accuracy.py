import itertools
import os
from pathlib import Path
import unittest

import torch
from torch import nn
from torch.nn import functional as F

from accuracy_report import digit_score, normalize, written_score
from kikimimi import load_release
from mtp_trial import entries, future_loss
from punctuate import example, add_marks, format_counts
from score import distance, edits


class AccuracyTest(unittest.TestCase):
    def test_ctc_entries_include_repeats_only_after_blank(self):
        path = torch.tensor([3, 3, 0, 3, 2, 2, 0])
        self.assertEqual(entries(path, [3, 3, 2]).tolist(), [0, 3, 4])
        with self.assertRaises(ValueError):
            entries(path, [3, 2])

    def test_future_loss_uses_token_offsets_and_ignores_padding(self):
        x = torch.randn(2, 7, 4, requires_grad=True)
        starts = [torch.tensor([0, 3, 4]), torch.tensor([2, 5])]
        labels = torch.tensor([[3, 3, 2], [2, 1, 0]])
        got = future_loss(x, [nn.Identity(), nn.Identity()], starts, labels)
        next_one = F.cross_entropy(x[[0, 0, 1], [0, 3, 2]], torch.tensor([3, 2, 1]))
        next_two = F.cross_entropy(x[0, :1], torch.tensor([2]))
        torch.testing.assert_close(got, (next_one + next_two) / 2)
        got.backward()
        active = torch.nonzero(x.grad.abs().sum(-1)).tolist()
        self.assertEqual(active, [[0, 0], [0, 3], [1, 2]])
        short = future_loss(x[:1], [nn.Identity()], [torch.tensor([2])], labels[:1])
        self.assertEqual(short.item(), 0.)

    def test_alignment_counts(self):
        words = ["".join(w) for k in range(4) for w in itertools.product("あい", repeat=k)]
        for ref, text in itertools.product(words, repeat=2):
            self.assertEqual(len(list(edits(ref, text))), distance(ref, text))
        self.assertEqual(list(edits("を", "お")), [("を", "お")])
        self.assertEqual(list(edits("てー", "て")), [("ー", "")])
        self.assertEqual(list(edits("あ", "あい")), [("", "い")])

    def test_punctuation_only_and_normalization(self):
        self.assertEqual(normalize(" ＡＩ が、７個。\n"), "AIが、7個。")
        self.assertEqual(normalize("彼は、カレーを７個。", True), "彼はカレーを7個")
        self.assertNotEqual(normalize("７個"), normalize("七個"))
        text, labels = example("今、５個です。")
        self.assertEqual(text, "今5個です")
        self.assertEqual(add_marks("今５個です", labels), "今、５個です。")
        self.assertEqual(add_marks("Ａ B", [1, 2]), "Ａ、 B。")
        with self.assertRaises(ValueError):
            add_marks("今日は。", [0, 0, 0])

    def test_score_weights_characters_and_groups_repeated_sentences(self):
        rows = [dict(name="a", group="x", text="あ"), dict(name="b", group="x", text="あ"),
                dict(name="c", group="y", text="いいいいいいいいいい")]
        arm = dict(a="う", b="あ", c="いいいいいいいいいえ")
        result = written_score(rows, [arm, arm])
        self.assertEqual(result["groups"], 2)
        self.assertEqual(result["clips"], 3)
        self.assertEqual(result["errors"], [2, 2])
        self.assertAlmostEqual(result["accuracy_pct"], 100 * (1 - 2/12))
        self.assertEqual(result["exact"], [1, 1])
        self.assertEqual(result["at_least_90"], [2, 2])
        with self.assertRaises(ValueError):
            written_score(rows, [dict(a="あ")])

    def test_digits_preserve_span_order_and_detect_insertions(self):
        rows = [dict(name="a", text="７枚から8枚に。"), dict(name="b", text="一つ")]
        scores = digit_score(rows, [dict(a="7枚から８枚", b="1つ"), dict(a="8枚から7枚", b="一つ")])
        self.assertEqual(scores, dict(clips=1, exact=[1, 0], spurious=[1, 0]))

    def test_counter_formats_only_recognized_numeric_forms(self):
        self.assertEqual(format_counts("千九百七十八年、二〇二六年の三十分"), "1978年、2026年の30分")
        self.assertEqual(format_counts("一方、四国と八王子に二人。"), "一方、四国と八王子に2人。")
        self.assertEqual(format_counts("何千年、数十人、一時的、十分な"), "何千年、数十人、一時的、十分な")
        self.assertEqual(format_counts("十百回と二三十個"), "十百回と二三十個")

    @unittest.skipUnless(os.getenv("ASR_TRIAL_DIR"), "requires locally staged Kikimimi release")
    def test_default_fp32(self):
        model = load_release(Path(os.environ["ASR_TRIAL_DIR"]))
        self.assertEqual({p.dtype for p in model.parameters()}, {torch.float32})
        self.assertFalse(model.training)
        self.assertEqual(model.look, 0)


if __name__ == "__main__":
    unittest.main()
