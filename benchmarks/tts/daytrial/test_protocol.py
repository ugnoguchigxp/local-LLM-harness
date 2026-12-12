from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from common import atomic_json, edit_distance, run_logged
from corpus import build_corpus
from stream_demo import PhraseBuffer


class ProtocolTest(unittest.TestCase):
    def test_original_phrase_holdout_does_not_leak(self):
        rows = build_corpus()
        self.assertEqual(len({row["id"] for row in rows}), len(rows))
        trained = {row["phrase_group"] for row in rows if row["split"] == "train"}
        unseen = {row["phrase_group"] for row in rows if row["split"] == "unseen_phrase"}
        self.assertTrue(trained)
        self.assertTrue(unseen)
        self.assertFalse(trained & unseen)
        self.assertTrue(all(row["context_group"] < 6 for row in rows if row["split"] == "train"))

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

    def test_phoneme_tokens_are_scored_as_tokens(self):
        self.assertEqual(edit_distance(["ky", "o", "o"], ["ky", "o", "o"]), 0)
        self.assertEqual(edit_distance(["ky", "o", "o"], ["k", "o"]), 2)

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
