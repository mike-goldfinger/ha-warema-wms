"""Tests for the command queue's in-flight slot and its timeout timer.

The queue sends one message at a time: the message in flight occupies a slot
(``_current_msg``) until its reply or its timeout. ``_process_queue`` is
kicked from many timer threads (every poll, every reply, every timeout), and
two things could go wrong:

1. The "is the slot free?" check was outside the lock that guards the pop.
   Two threads could both see a free slot and each take a message; the first
   one lost the slot and its ``on_end`` was never called.
2. The timeout timer was a field of the stick, not of the message. A timer
   that outlived its message (reply arrived between send and timer start)
   fired later and aborted whatever message was in flight by then.

Covered here:

1. Concurrent ``_process_queue`` calls put exactly one message in flight.
2. A timeout that belongs to a message no longer in flight is ignored.
3. A reply cancels the timer of the message it answers.
4. The timer exists before the frame is written.
5. ``_has_queued_msg`` also sees the message in flight.
6. A timeout and a reply for the same message: ``on_end`` runs once.
"""

import os
import sys
import threading
import types
import unittest
from unittest import mock

sys.modules.setdefault(
    "serial", types.SimpleNamespace(Serial=object, SerialException=Exception)
)

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "custom_components",
        "warema_wms",
    ),
)

import pywarema.stick as stick_mod  # noqa: E402
from pywarema.stick import WmsMessage, WmsStick  # noqa: E402


class _RecordingTimer:
    """threading.Timer stand-in that never fires but remembers its callback."""

    instances = []

    def __init__(self, delay, callback, *_args, **_kwargs):
        self.delay = delay
        self.callback = callback
        self.started = False
        self.cancelled = False
        self.daemon = False
        type(self).instances.append(self)

    def start(self):
        self.started = True

    def cancel(self):
        self.cancelled = True


def make_stick() -> WmsStick:
    stick = WmsStick(
        port="/dev/null",
        channel=17,
        pan_id="ABCD",
        key="0123456789ABCDEF0123456789ABCDEF",
        callback=lambda *_: None,
        auto_open=False,
    )
    stick._send_frame = lambda frame: True
    return stick


def _poll(snr_hex: str) -> WmsMessage:
    return WmsMessage("blindGetPos", snr_hex, {})


def _position_reply(snr_hex: str) -> dict:
    return {
        "msg_type": "position",
        "snr": snr_hex,
        "snr_num": 0,
        "params": {"position": 50, "angle": 0, "moving": False},
    }


class QueueSlotTest(unittest.TestCase):
    def setUp(self):
        _RecordingTimer.instances = []
        patcher = mock.patch.object(stick_mod.threading, "Timer", _RecordingTimer)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stick = make_stick()

    def _timeout_timer(self, msg: WmsMessage) -> _RecordingTimer:
        self.assertIsNotNone(msg.timer)
        return msg.timer

    # 1. -----------------------------------------------------------------
    def test_concurrent_process_queue_sends_one_message(self):
        sent = []
        gate = threading.Barrier(8)
        self.stick._send_frame = lambda frame: sent.append(frame) or True
        for i in range(8):
            self.stick._msg_queue.append(_poll(f"{i + 1:06X}"))
        first = self.stick._msg_queue[0]

        def kick():
            gate.wait()
            self.stick._process_queue()

        # threading.Thread is not patched, only threading.Timer.
        threads = [threading.Thread(target=kick) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(len(sent), 1)
        self.assertIs(self.stick._current_msg, first)
        self.assertEqual(len(self.stick._msg_queue), 7)

    # 2. -----------------------------------------------------------------
    def test_timeout_of_a_message_no_longer_in_flight_is_ignored(self):
        ended = []
        first, second = _poll("000001"), _poll("000002")
        second.on_end = lambda err, *_: ended.append(err)
        self.stick._msg_queue += [first, second]

        self.stick._process_queue()
        stale_timer = self._timeout_timer(first)
        self.stick._handle_received_msg(_position_reply("000001"))
        self.stick._process_queue()
        self.assertIs(self.stick._current_msg, second)

        # The first message's timer fires although the message was answered.
        stale_timer.callback()

        self.assertIs(self.stick._current_msg, second)
        self.assertEqual(ended, [])
        self.assertNotIn(second, self.stick._msg_queue)

    # 3. -----------------------------------------------------------------
    def test_reply_cancels_the_timer_of_its_message(self):
        msg = _poll("000001")
        self.stick._msg_queue.append(msg)
        self.stick._process_queue()
        timer = self._timeout_timer(msg)

        self.stick._handle_received_msg(_position_reply("000001"))

        self.assertTrue(timer.cancelled)
        self.assertIsNone(msg.timer)
        self.assertIsNone(self.stick._current_msg)

    # 4. -----------------------------------------------------------------
    def test_timer_is_running_before_the_frame_is_written(self):
        msg = _poll("000001")
        seen = {}

        def send(_frame):
            seen["timer"] = msg.timer
            seen["started"] = msg.timer is not None and msg.timer.started
            return True

        self.stick._send_frame = send
        self.stick._msg_queue.append(msg)
        self.stick._process_queue()

        self.assertIsNotNone(seen["timer"])
        self.assertTrue(seen["started"])

    # 5. -----------------------------------------------------------------
    def test_has_queued_msg_counts_the_message_in_flight(self):
        self.stick._msg_queue.append(_poll("000001"))
        self.stick._process_queue()

        self.assertEqual(self.stick._msg_queue, [])
        self.assertTrue(self.stick._has_queued_msg("blindGetPos", "000001"))
        self.assertFalse(self.stick._has_queued_msg("blindGetPos", "000002"))
        self.assertFalse(self.stick._has_queued_msg("blindMoveToPos", "000001"))

    # 6. -----------------------------------------------------------------
    def test_reply_then_timeout_ends_the_message_once(self):
        ended = []
        msg = _poll("000001")
        msg.retry = 0
        msg.on_end = lambda err, *_: ended.append(err)
        self.stick._msg_queue.append(msg)
        self.stick._process_queue()
        timer = self._timeout_timer(msg)

        self.stick._handle_received_msg(_position_reply("000001"))
        timer.callback()

        self.assertEqual(ended, [""])

    def test_timeout_without_retry_reports_timeout_and_frees_the_slot(self):
        ended = []
        msg = _poll("000001")
        msg.retry = 0
        msg.on_end = lambda err, *_: ended.append(err)
        self.stick._msg_queue.append(msg)
        self.stick._process_queue()

        self._timeout_timer(msg).callback()

        self.assertEqual(ended, ["timeout"])
        self.assertIsNone(self.stick._current_msg)
        self.assertEqual(self.stick._msg_queue, [])

    def test_timeout_with_retry_requeues_the_same_message(self):
        msg = _poll("000001")
        msg.retry = 1
        self.stick._msg_queue.append(msg)
        self.stick._process_queue()

        self._timeout_timer(msg).callback()

        self.assertIsNone(self.stick._current_msg)
        self.assertEqual(self.stick._msg_queue, [msg])
        self.assertEqual(msg.retry, 0)


if __name__ == "__main__":
    unittest.main()
