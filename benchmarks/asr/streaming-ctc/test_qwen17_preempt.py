import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import torch

from qwen17_deadline import schedule
from qwen17_deadline_score import ending, margin_score, validate
from qwen17_lookahead import Continuations
from qwen17_pauses import jobs, repeated_cut, replay, reusable, schedule_key
from qwen17_preempt import defer_pending, displayed, preempt, should_interrupt
from qwen_stream import generate


class PreemptTest(unittest.TestCase):
    def test_defer_only_if_a_quiet_block_was_already_available(self):
        events = [dict(available=2000, finish=3070, ms=1070, text="未生成", ids=[1])]
        plan = schedule(events, 1920, 2080, 3320)
        self.assertFalse(defer_pending(events, 2001, 2080, plan))
        self.assertTrue(defer_pending(events, 2000, 2080, plan))
        self.assertEqual((plan["start"], plan["draft"], plan["fallback"]), (2080, [], ""))

    def test_normal_tick_is_held_until_resume_or_replaced_by_correction(self):
        # A normal update is due at 2000 ms. The first quiet block after
        # 1920 ms is known at 1960 ms on the 20 ms packet clock.
        blocks = [2560+i*512 for i in range(61)]
        early = list(jobs([*blocks, 2560+63*512]))
        self.assertEqual([x.ready for x in early], [2020, 2180])
        self.assertEqual(early[0].stop, 2560+32000)
        self.assertIsNone(early[0].voice)
        late = list(jobs([*blocks, 2560+66*512]))
        self.assertEqual([x.ready for x in late], [2080, 2280])
        self.assertEqual(late[0].resume, 2120)
        self.assertEqual(late[0].voice, 1920)
        self.assertEqual(list(jobs(blocks, defer=False))[0].ready, 2000)
        recovered = list(jobs([*blocks, 2560+66*512], recover=True))
        self.assertEqual([x.ready for x in recovered], [2080, 2120, 2280])
        self.assertEqual(recovered[1].stop, 2560+66*512)
        self.assertIsNone(recovered[1].voice)

    def test_reuse_depends_on_trigger_times_and_interruption_policy(self):
        long_speech = [2560+i*512 for i in range(85)]
        near_end = long_speech[:65]
        crossing = long_speech[:61]+long_speech[66:]
        def key(blocks, keep=None, recover=False):
            return schedule_key(blocks, 160, keep, True, recover)
        self.assertEqual(key(long_speech), key(long_speech, 320, True))
        self.assertNotEqual(key(near_end), key(near_end, 320))
        self.assertNotEqual(key(crossing), key(crossing, recover=True))
        events = list(jobs(crossing))
        prior = dict(pause=160, keep_recent=None, defer=True, voice=events[-1].voice,
                     request=events[-1].ready, trace=[dict(ready=j.ready, voice=j.voice) for j in events[:-1]])
        self.assertTrue(reusable(crossing, prior, (160, None, True, False)))
        self.assertFalse(reusable(crossing, prior, (160, None, True, True)))
        prior["trace"][0]["ready"] += 1
        with self.assertRaises(ValueError):
            reusable(crossing, prior, (160, None, True, False))

    def test_only_completed_output_releases_protection(self):
        def cuts(*events):
            return repeated_cut([dict(status=event) for event in events])
        self.assertTrue(cuts("interrupted", "cancelled", "dropped", "interrupted"))
        self.assertFalse(cuts("interrupted", "early", "interrupted"))
        self.assertFalse(cuts("interrupted", "normal", "interrupted"))

    @patch("qwen17_pauses.generate_resync")
    @patch("qwen17_pauses.generate")
    def test_protected_normal_update_can_finish_without_delaying_the_deadline(self, normal, correct):
        # A 160 ms pause interrupts the first regular update. When speech
        # resumes before the correction finishes, keep the next update alive.
        blocks = [2560+i*512 for i in range(130) if not 65 <= i < 74]
        normal.side_effect = [([1], dict(ms=300, text="途中", ended=False)),
                              ([2], dict(ms=2000, text="遅い通常更新", ended=True))]
        correct.side_effect = [([3], dict(ms=200, text="取消", ended=False)),
                               ([4], dict(ms=100, text="遅い補正", ended=True))]
        result = replay(SimpleNamespace(decode=str), np.ones(88000), blocks, 0, None, avoid_repeat=True)
        self.assertGreater(normal.call_args_list[0].kwargs["stop_ms"], 0)
        self.assertIsNone(normal.call_args_list[1].kwargs["stop_ms"])
        self.assertTrue(result["start"] > result["deadline"])
        self.assertEqual(result["text"], "")
        self.assertNotEqual(result["shown"], "遅い通常更新")

    @patch("qwen17_pauses.generate_resync")
    def test_cancelled_correction_never_seeds_or_replaces_new_text(self, decode):
        # Resumption is detected at 260 ms, before the first worker returns.
        decode.side_effect = [([42], dict(ms=150, text="古い", ended=True)),
                              ([3], dict(ms=100, text="新しい", ended=True))]
        asr = SimpleNamespace(decode=str)
        record = replay(asr, np.ones(16000), [2560, 2560+8*512], 0, None)
        self.assertEqual(record["trace"][0]["status"], "cancelled")
        self.assertEqual(decode.call_args_list[0].kwargs["stop_ms"], 100)
        self.assertEqual(record["draft"], [])
        self.assertEqual(record["fallback"], "")
        self.assertEqual(record["text"], "新しい")
        self.assertEqual(record["deadline"], 1656)

    @patch("qwen17_pauses.generate_resync")
    def test_pending_request_dropped_when_speech_already_resumed(self, decode):
        decode.return_value = [3], dict(ms=1400, text="遅い", ended=True)
        record = replay(SimpleNamespace(decode=str), np.ones(16000),
                        [2560, 2560+8*512], 300, None)
        self.assertEqual(record["trace"][0]["status"], "dropped")
        self.assertEqual(decode.call_count, 1)
        self.assertEqual(record["shown"], "")

    def test_recent_audio_can_finish_but_stale_audio_is_preempted(self):
        events = [dict(available=2000, finish=3000, ms=1000)]
        self.assertFalse(should_interrupt(events, 2320, 2480, 320))
        self.assertTrue(should_interrupt(events, 2321, 2481, 320))
        self.assertTrue(should_interrupt(events, 2320, 2480, None))
        self.assertFalse(should_interrupt(events, 2840, 3000, None))

    def test_proposals_require_support_and_are_bounded(self):
        predict = Continuations([[1, 2, 3, 4], [1, 2, 3, 4], [1, 2, 5, 6]])
        self.assertEqual(predict([1]), [2, 3])
        self.assertEqual(predict([5]), [])
        self.assertEqual(predict([]), [])

    def test_stop_only_after_synchronized_token(self):
        class Inputs(dict):
            __getattr__ = dict.__getitem__

        asr = SimpleNamespace(inputs=lambda _: Inputs(input_ids=torch.tensor([[1]])),
                              prefill=lambda *a, **kw: (torch.tensor([[0., 1.]]), None, None),
                              decode=str)
        ids, result = generate(asr, None, [], 8, stop_ms=0)
        self.assertEqual(ids, [1])
        self.assertFalse(result["ended"])

    @patch("qwen17_preempt.generate")
    def test_rerun_uses_only_available_audio_and_earlier_draft(self, generate_mock):
        events = [dict(available=2000, finish=2600, ms=600, ids=[1], text="前"),
                  dict(available=4000, finish=5200, ms=1200, ids=[1, 9], text="前後")]
        plan = schedule(events, voice=4100, request=4270, deadline=5500)
        generate_mock.return_value = [1, 2], dict(ms=300, text="前半", ended=False)
        active = preempt(None, np.zeros(160000), 8000, events, 4270, 5500, plan)
        args, kw = generate_mock.call_args
        self.assertEqual((len(args[1]), args[4], kw["stop_ms"]), (4096+64000, [1], 270))
        self.assertEqual(plan["draft"], [1, 2])
        self.assertEqual(plan["start"], 4300)
        self.assertEqual(plan["fallback"], "前")
        self.assertEqual(active["finish"], 4300)

    def test_deadline_preserves_latest_long_enough_text_without_partial_bytes(self):
        plan = dict(start=200, fallback="途中")
        result = dict(ms=1201, ended=True, text="遅い全文")
        progress = [(400, "先"), (800, "途中ま\ufffd"), (1200, "途中まで"), (1201, "時間外の続き")]
        self.assertEqual(displayed(plan, result, progress, None, 1400), ("partial", "途中まで"))
        self.assertEqual(displayed(plan, result, progress, None, 1399), ("fallback", "途中"))
        cut = dict(text="しばらく", finish=198, ended=False)
        self.assertEqual(displayed(plan, result, progress, cut, 1399), ("interrupted", "しばらく"))
        result.update(ms=1200, text="短い")
        self.assertEqual(displayed(plan, result, progress, cut, 1400), ("correction", "短い"))

    def test_reject_shifted_deadline_and_late_hypothesis(self):
        row = dict(name="a", start=170, request=170, voice=0, deadline=1400, used=False,
                   text="以前", fallback="以前", result=dict(ended=True, text="以後", ms=1231))
        validate(["a"], [row], [row])
        for changed in (dict(deadline=1401), dict(used=True), dict(text="以後"), dict(name="b")):
            with self.assertRaises(ValueError):
                validate(["a"], [{**row, **changed}], [row])
        row.update(source="partial", shown="途中", interrupted=None, progress=[(1231, "途中")])
        with self.assertRaises(ValueError):
            validate(["a"], [row], [row])

    def test_delivery_budget_does_not_borrow_results(self):
        row = dict(name="a", start=200, deadline=1400, fallback="前", interrupted=None,
                   progress=[(1149, "前後")], result=dict(ms=1151, text="前後。", ended=True))
        m = margin_score({"a": "前後"}, [row], 50)
        self.assertEqual(m, dict(on_time=0, complete=50., incremental=100.))
        self.assertIsNone(margin_score({"a": "前後"}, [row], 1201))
        row.update(trace=[dict(status="normal", finish=199)])
        self.assertIsNone(margin_score({"a": "前後"}, [row], 1202))
        row["trace"][0]["finish"] = 198
        self.assertEqual(margin_score({"a": "前後"}, [row], 1202)["complete"], 50.)

    def test_units_and_punctuation_in_endings(self):
        self.assertEqual(ending("待ち時間は三十分。"), ending("待ち時間は30分"))


if __name__ == "__main__":
    unittest.main()
