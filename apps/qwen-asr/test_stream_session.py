import asyncio
import threading
from types import SimpleNamespace
import unittest

from stream_session import BLOCK, INTERVAL, LIMIT, PAUSE, Job, StreamSlot, Turn


class StreamTest(unittest.IsolatedAsyncioTestCase):
    def turn(self):
        self.speech = True
        detector = SimpleNamespace(voiced=lambda _: self.speech)
        return Turn(SimpleNamespace(detector=lambda: detector), "test")

    def test_recover_one_tick_after_resumption_and_withdraw_old_correction(self):
        turn = self.turn()
        turn.feed(bytes(61*BLOCK*2))
        self.speech = False
        turn.feed(bytes(PAUSE*2))
        self.assertTrue(turn.held)
        self.assertTrue(turn.pending.correction)
        turn.running = turn.pending
        turn.pending = None
        self.speech = True
        turn.feed(bytes(BLOCK*2))
        self.assertTrue(turn.stop.is_set())
        self.assertFalse(turn.pending.correction)
        turn.publish(turn.running, "古い補正", True)
        self.assertEqual(turn.text, "")

    def test_no_consecutive_normal_preemption(self):
        turn = self.turn()
        turn.running = Job(INTERVAL, INTERVAL, False)
        turn.cut = True
        turn.enqueue(Job(INTERVAL+PAUSE, INTERVAL, True))
        self.assertFalse(turn.stop.is_set())
        turn.cut = False
        turn.enqueue(Job(INTERVAL+PAUSE, INTERVAL, True))
        self.assertTrue(turn.stop.is_set())

    def test_drop_unverified_bytes_and_prevent_regression(self):
        turn = self.turn()
        turn.running = job = Job(1024, 0, False)
        for text in ["三十", "三", "三十\ufffd"]:
            turn.publish(job, text)
        self.assertEqual(turn.text, "三十")
        turn.publish(job, "30分", True)
        self.assertEqual(turn.text, "30分")
        turn.complete()
        turn.publish(job, "遅延", True)
        self.assertEqual(turn.text, "30分")

    def test_limits(self):
        turn = self.turn()
        for data in (b"", bytes(3), bytes(65538)):
            with self.assertRaises(ValueError):
                turn.feed(data)
        turn.size = LIMIT
        with self.assertRaises(ValueError):
            turn.feed(bytes(2))

    async def test_next_start_waits_only_for_a_closed_turn(self):
        lock = threading.Lock()
        slot = StreamSlot(lock)
        first, second = self.turn(), self.turn()
        with lock:
            self.assertFalse(await slot.acquire(first))
        self.assertTrue(await slot.acquire(first))
        self.assertFalse(await slot.acquire(second))
        first.complete()
        waiting = asyncio.create_task(slot.acquire(second))
        await asyncio.sleep(0)
        self.assertFalse(waiting.done())
        self.assertTrue(lock.locked())
        slot.release()
        self.assertTrue(await waiting)
        self.assertTrue(lock.locked())
        slot.release()
        self.assertFalse(lock.locked())

    async def test_no_speech_and_explicit_finish(self):
        turn = self.turn()
        self.speech = False
        turn.feed(bytes(6400))
        turn.finish()
        self.assertTrue(turn.closed)
        self.assertIsNone(turn.pending)
        turn = self.turn()
        self.speech = True
        turn.feed(bytes(6400))
        turn.decoder.decode = lambda *args: ([1], "確認", True)
        turn.finish()
        await asyncio.wait_for(turn.worker(), timeout=2)
        self.assertTrue(turn.closed)
        self.assertEqual(turn.text, "確認")
        self.assertEqual(turn.corrected, turn.voice)
