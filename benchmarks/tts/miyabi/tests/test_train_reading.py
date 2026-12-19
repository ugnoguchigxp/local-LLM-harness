import json
from pathlib import Path
import tempfile
import unittest

import numpy as np
from safetensors.numpy import load_file, save_file
from tokenizers import Tokenizer, models

from train_reading import HERE, KEY, append_piece, examples


class ReadingTests(unittest.TestCase):
    def test_mosezu_corpus(self):
        self.check_corpus("mosezu", "もせず", 25, 24, 19, 44,
                          "わたくしは確認もせず景色の話に逸れてしまいました。")

    def test_datoyu_corpus(self):
        self.check_corpus("datoyu", "だという", 30, 25, 29, 48,
                          "海辺にお住まいだという情報を確認しました。")

    def check_corpus(self, name, keyword, train, iro, qwen, cases, sentence):
        path = HERE / f"corpus/ja-{name}.jsonl"
        word, items = examples(path)
        self.assertEqual(word, keyword)
        self.assertEqual(len({r[1] for r in items}), train)
        self.assertEqual(sum(e == "iro" for e, *_ in items), iro)
        self.assertEqual(sum(e == "qwen" for e, *_ in items), qwen)
        rows = [json.loads(s) for s in path.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len({r["id"] for r in rows}), len(rows))
        tests = [r for r in rows if r["split"] == "test"]
        self.assertEqual(len(tests), cases)
        holdout = HERE / f"corpus/ja-{name}-holdout.jsonl"
        unseen = [json.loads(s) for s in holdout.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(unseen), 12)
        self.assertEqual(len({r["display_text"] for r in rows + unseen}), len(rows) + len(unseen))
        self.assertIn(sentence, [r["display_text"] for r in tests])
        for r in tests + unseen:
            self.assertEqual(r["split"], "test")
            self.assertEqual(r["display_text"], r["spoken_text"])
            self.assertNotIn("teachers", r)
        for r in rows + unseen:
            self.assertIn(r["keyword_reading"], r["expected_reading"])

    def test_append_preserves_existing_ids_and_weights(self):
        with tempfile.TemporaryDirectory() as directory:
            src = Path(directory) / "parent"
            dest = Path(directory) / "out"
            (src / "tokenizer").mkdir(parents=True)
            vocab = [("確認", -1.), ("もせず", -1.), ("モ", -5.), ("セ", -5.), ("ズ", -5.)]
            Tokenizer(models.Unigram(vocab, unk_id=0)).save(str(src / "tokenizer/tokenizer.json"))
            original = np.arange(10, dtype=np.float32).reshape(5, 2)
            new = np.array([23., 42.], dtype=np.float32)
            meta = {"config_json": json.dumps({"text_vocab_size": 5, "caption_vocab_size": 5}),
                    "text_encoder_config_json": json.dumps({"vocab_size": 5})}
            save_file({KEY: original, "other": new}, src / "model.safetensors", metadata=meta)
            result = append_piece(src, dest, "もせず", 1, "モセズ", new, ["確認もせず"])
            self.assertEqual(result["added_id"], 5)
            updated = load_file(dest / "model.safetensors")
            np.testing.assert_array_equal(updated[KEY][:-1], original)
            np.testing.assert_array_equal(updated[KEY][-1], new)
            np.testing.assert_array_equal(updated["other"], new)
            tokenizer = Tokenizer.from_file(str(dest / "tokenizer/tokenizer.json"))
            self.assertEqual(tokenizer.encode("確認もせず").ids, [0, 1])
            self.assertEqual(tokenizer.encode("確認モセズ").ids, [0, 5])
            with self.assertRaises(ValueError):
                append_piece(src, dest, "もせず", 1, "確認", new, [])

    def test_reject_leakage_and_bad_teacher_ids(self):
        row = dict(id="a", split="train", display_text="相談もせず", spoken_text="相談モセズ",
                   keyword="もせず", teachers={"qwen": "1" * 64, "iro": "2" * 64})
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "cases.jsonl"
            for invalid in [
                [row, dict(split="test", display_text=row["display_text"])],
                [row, dict(split="test", display_text=row["spoken_text"])],
                [row, row],
                [dict(row, teachers={"qwen": "1" * 64, "iro": "../other"})],
                [dict(row, spoken_text=row["display_text"])],
            ]:
                path.write_text("\n".join(map(json.dumps, invalid)), encoding="utf-8")
                with self.assertRaises(ValueError):
                    examples(path)
