import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from safetensors.torch import save
import torch

from japanese_adapter import apply_t3
from stream_decoder import repeating_draft


class JapaneseAdapterTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "test.safetensors"
        layers = []
        for _ in range(5):
            attn = SimpleNamespace(q_proj=torch.nn.Linear(10, 10), v_proj=torch.nn.Linear(10, 6))
            layers.append(SimpleNamespace(self_attn=attn))
        self.net = SimpleNamespace(model=SimpleNamespace(layers=layers))
        self.state = {"gate.weight": torch.zeros(1, 10), "gate.bias": torch.zeros(1)}
        for i in range(4):
            for name, width in (("q_proj", 10), ("v_proj", 6)):
                self.state[f"{i}.{name}.a"] = torch.full((8, 10), i + 1.0)
                self.state[f"{i}.{name}.b"] = torch.ones(width, 8)

    def checkpoint(self):
        data = save(self.state)
        self.path.write_bytes(data)
        return patch("japanese_adapter.SHA256", hashlib.sha256(data).hexdigest())

    def test_merge_exactly_once_on_last_four_layers(self):
        projections = [proj.weight for layer in self.net.model.layers
                       for proj in (layer.self_attn.q_proj, layer.self_attn.v_proj)]
        original = [w.detach().clone() for w in projections]
        with self.checkpoint():
            status = apply_t3(self.net, self.path)
            self.assertEqual(status["merged_projections"], 8)
            with self.assertRaises(RuntimeError):
                apply_t3(self.net, self.path)
        for i, w in enumerate(projections):
            torch.testing.assert_close(w, original[i] + 16 * (i // 2))

    def test_unknown_checkpoint_and_wrong_shape_fail_before_merge(self):
        first = self.net.model.layers[1].self_attn.q_proj.weight
        original = first.detach().clone()
        self.path.write_bytes(b"invalid")
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            apply_t3(self.net, self.path)
        self.state["3.v_proj.b"] = torch.zeros(5, 8)
        with self.checkpoint(), self.assertRaisesRegex(ValueError, "projections"):
            apply_t3(self.net, self.path)
        self.assertTrue(torch.equal(first, original))

    def test_repetition_threshold_for_provisional_updates(self):
        for n in range(1, 6):
            motif = list(range(n))
            self.assertFalse(repeating_draft(motif * 3))
            self.assertTrue(repeating_draft([10] + motif * 4))
        self.assertFalse(repeating_draft(list(range(6)) * 4))
