import hashlib
import json
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import patch

import voice_presets as voices


class VoicePresetsTests(unittest.TestCase):
    def test_dialogue_corpus_split(self):
        corpus = Path(__file__).resolve().parents[1] / "corpus/ja-dialogue-100.jsonl"
        rows = [json.loads(line) for line in corpus.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(Counter(r["split"] for r in rows), {"train": 100, "valid": 12, "test": 20})
        self.assertEqual(len({r["id"] for r in rows}), len(rows))
        self.assertEqual(len({r["spoken_text"] for r in rows}), len(rows))
        training = [r for r in rows if r["split"] == "train"]
        self.assertEqual(Counter(r["category"] for r in training),
                         dict.fromkeys(("greeting", "response", "table", "day", "assistance"), 20))
        tea = [r["split"] for r in rows if "温かい紅茶をお持ちしました" in r["spoken_text"]]
        self.assertEqual(tea, ["test"])

    def test_fixed_rate_avatars(self):
        self.assertEqual(set(voices.AVATARS), {"lady", "dandy", "maid", "calm"})
        self.assertEqual(voices.DEFAULT, "lady")
        self.assertEqual(voices.SPEED, 1.4)
        self.assertEqual(voices.canonical_name("male"), "dandy")
        self.assertEqual(voices.canonical_name("female"), "lady")
        for name in ("A", "B", "C", "female-original", "none", "A2", "../lady"):
            with self.assertRaises(ValueError):
                voices.canonical_name(name)

    def test_selection_and_changed_reference(self):
        with tempfile.TemporaryDirectory() as directory:
            refs = Path(directory)
            for name, filename, seed in (("lady", "maid.wav", 42), ("dandy", "dandy.wav", 42),
                                         ("maid", "maid-bright.wav", 42), ("calm", "lady.wav", 73)):
                ref = refs / filename
                ref.write_bytes(name.encode())
                digest = hashlib.sha256(ref.read_bytes()).hexdigest()
                with patch.dict(voices._CATALOG["avatars"][name], sha256=digest):
                    avatar = voices.resolve(refs) if name == "lady" else voices.resolve(refs, name)
                    self.assertEqual((avatar.name, avatar.seed, avatar.speed), (name, seed, 1.4))
                    self.assertEqual(avatar.reference, ref)
                    ref.write_bytes(b"changed")
                    with self.assertRaises(ValueError):
                        voices.resolve(refs, name)
