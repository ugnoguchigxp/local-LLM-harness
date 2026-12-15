import unittest
from unittest.mock import patch

import numpy as np

from qwen17_stream_audit import Detector, PacedInput, arrivals, delayed_probes, endpoint_test, paced
from qwen17_deadline import at_deadline, schedule


class FakeVad:
    def __init__(self, probs=()):
        self.probs = iter(probs)
        self.blocks = []

    def run(self, _, inputs):
        self.blocks.append(inputs["input"][0])
        return np.array(next(self.probs, 0.)), inputs["state"]


class StreamAuditTest(unittest.TestCase):
    def test_correction_never_borrows_a_future_draft(self):
        events = [
            dict(available=2000, finish=2800, ms=800, text="前", ids=[1]),
            dict(available=4000, finish=4500, ms=500, text="途中", ids=[2]),
            dict(available=6000, finish=6400, ms=400, text="以後", ids=[3]),
        ]
        plan = schedule(events, voice=5800, request=5960, deadline=7200)
        self.assertEqual(plan["draft"], [2])
        self.assertEqual(plan["control"], "以後")
        self.assertEqual(plan["fallback"], "途中")
        self.assertEqual(at_deadline(plan, dict(ended=True, ms=1240, text="補正"), 7200),
                         (True, "補正"))
        self.assertEqual(at_deadline(plan, dict(ended=True, ms=1241, text="遅延"), 7200),
                         (False, "途中"))

    def test_inflight_update_cannot_extend_the_send_deadline(self):
        busy = [dict(available=2000, finish=3700, ms=1700, text="遅延", ids=[7])]
        plan = schedule(busy, voice=2100, request=2260, deadline=3500)
        self.assertEqual(plan["start"], 3700)
        self.assertEqual(plan["fallback"], "")
        self.assertFalse(at_deadline(plan, dict(ended=True, ms=1, text="遅延"), 3500)[0])

    def test_packet_order_history_and_remainder(self):
        signal = np.arange(3217, dtype=np.float32)
        session = FakeVad()
        detector = Detector(session)
        positions = [p for packet in arrivals(signal) for p, _ in detector.push(packet)]
        self.assertEqual(positions, list(range(512, 3218, 512)))
        np.testing.assert_array_equal(session.blocks[0][:64], np.zeros(64))
        np.testing.assert_array_equal(session.blocks[1][:64], signal[448:512])
        restored = np.concatenate([x[64:] for x in session.blocks]+[detector.tail])
        np.testing.assert_array_equal(restored, signal)

    def test_pause_is_not_always_end_of_utterance(self):
        session = FakeVad([.6]*3 + [.1]*5 + [.8]*3 + [.1]*10)
        result = endpoint_test(session, np.zeros(21*512, np.float32), 512, (160, 240))
        self.assertTrue(result["cuts"][160]["resumed"])
        self.assertFalse(result["cuts"][240]["resumed"])
        self.assertEqual(result["extra_ms"], 8)

    def test_fast_path_and_low_confidence_fallback(self):
        probes = [dict(wait=w, ms=100, text="初", confidence=p)
                  for w, p in zip((80, 320, 640), (1., .2, .8))]
        row = dict(name="one", early=probes)
        probe = dict(wait=960, ms=150, text="音", confidence=.91)
        self.assertEqual(delayed_probes(row), (200, 740, ""))
        self.assertEqual(delayed_probes(row, dict(name="one", later=[probe])), (350, 1110, "音"))
        probes[1]["confidence"] = .95
        self.assertEqual(delayed_probes(row), (100, 420, "初"))

    def test_silent_packet_does_not_trigger(self):
        source = PacedInput(FakeVad(), 700)
        with patch("qwen17_stream_audit.time.sleep"):
            source.receive(np.zeros(700, np.float32))
        buf, trigger, eof = source.wait(320)
        self.assertEqual(len(buf), 700)
        self.assertIsNone(trigger)
        self.assertIsNotNone(eof)

    def test_short_clip_flushes_once_even_when_no_preview_fits(self):
        pcm = np.ones(807, np.float32)
        with patch("qwen17_stream_audit.time.sleep"), patch(
                "qwen17_stream_audit.generate_resync", return_value=([1], dict(text="短い"))) as end:
            result = paced(None, FakeVad([.7]), pcm, 512)
        self.assertEqual(result["events"], [])
        self.assertEqual(result["packets"], 3)
        end.assert_called_once()
        np.testing.assert_array_equal(end.call_args.args[1], pcm)
