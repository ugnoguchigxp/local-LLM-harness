import hashlib
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import voice_presets as voices


class VoicePresetsTests(unittest.TestCase):
    def test_only_two_fixed_rate_avatars(self):
        self.assertEqual(set(voices.AVATARS), {"lady", "dandy"})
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
            for name, seed in (("lady", 73), ("dandy", 42)):
                ref = refs / f"{name}.wav"
                ref.write_bytes(name.encode())
                digest = hashlib.sha256(ref.read_bytes()).hexdigest()
                with patch.dict(voices._CATALOG["avatars"][name], sha256=digest):
                    avatar = voices.resolve(refs) if name == "lady" else voices.resolve(refs, "male")
                    self.assertEqual((avatar.name, avatar.seed, avatar.speed), (name, seed, 1.4))
                    self.assertEqual(avatar.reference, ref)
                    ref.write_bytes(b"changed")
                    with self.assertRaises(ValueError):
                        voices.resolve(refs, name)
