import json
import os
from pathlib import Path
import tempfile
import unittest

import torch

from kikimimi import load_release
from replay import early_stream_class
from score import bootstrap, decode, score, score_replays


class ScoreTest(unittest.TestCase):
    def test_ctc_repeats_blank_and_pre_roll(self):
        ids, need = decode([0, 2, 2, 0, 2, 3], {"onset": 110})
        self.assertEqual((ids, need), ([2, 2, 3], 10))

    def test_wrong_early_output_and_no_output(self):
        rows = [dict(name=k, target=[1], base=[0, 1], onset=0) for k in "abc"]
        stats = score(rows, {"a": [1, 0], "b": [2, 0], "c": [0, 0]}, {k: [0, 1] for k in "abc"})
        self.assertEqual(stats["paired"]["earlier"], 2)
        self.assertEqual(stats["both_correct"]["earlier"], 1)
        self.assertEqual(stats["missing"], 1)
        self.assertEqual(stats["errors"], 2)

    def test_incomplete_replay_rejected(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "replay.jsonl"
            path.write_text(json.dumps({"name": "a"}))
            with self.assertRaises(ValueError):
                score_replays([{"name": "a"}, {"name": "b"}], [path])

    def test_bootstrap_keeps_readings_together_and_pairs_seeds(self):
        rows = [dict(name=key, group="same sentence", ref="あ") for key in ("a", "b")]
        correct = {"a": "あ", "b": "あ"}
        one_error = {"a": "あ", "b": "い"}
        cfg = dict(seed=42, steps=160, order_sha256="fixed", penalty=0)
        runs = {"standard": (cfg, {}), "delay": ({**cfg, "penalty": .01}, {})}
        texts = {"base": one_error, "standard": correct, "delay": one_error}
        stats = bootstrap(rows, runs, texts)
        self.assertEqual(stats["dp=0,pfr=0"]["interval_pp"], [-50, -50])
        self.assertEqual(stats["dp=0.01,pfr=0"]["interval_pp"], [50, 50])
        cfg["seed"] = 73
        with self.assertRaises(ValueError):
            bootstrap(rows, runs, texts)


@unittest.skipUnless(os.getenv("ASR_TRIAL_DIR"), "requires locally staged Kikimimi release")
class FrontendTest(unittest.TestCase):
    @torch.inference_mode()
    def test_early_release_matches_full_convolution_at_arbitrary_boundaries(self):
        model = load_release(Path(os.environ["ASR_TRIAL_DIR"]))
        from stream_cache import Stream

        torch.manual_seed(17)
        audio = torch.randn(16000 + 317)
        expected, _ = model.sub((model.mel(audio[None]) + 6) / 4, torch.tensor([len(audio) // 160 + 1]))
        stream = early_stream_class(Stream)(model)
        for chunk in (160, 201, 639, 640, 1280, 3177):
            stream.reset()
            frames = []
            for piece in [*audio.split(chunk), None]:
                if piece is not None:
                    stream.wav = torch.cat([stream.wav, piece])
                stream._mel(piece is None)
                result = stream._sub(piece is None)
                if result is not None:
                    frames.append(result)
                    stream.pos += result.size(1)
                self.assertEqual(stream.pos, (stream.nmel + 3) // 4)
                self.assertLessEqual(len(stream.melq), 8)
                if chunk == 640 and len(stream.wav) == 640:
                    self.assertEqual(stream.pos, 1)
            torch.testing.assert_close(torch.cat(frames, 1), expected)


if __name__ == "__main__":
    unittest.main()
