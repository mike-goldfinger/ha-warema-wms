"""Tests for the expiry of "moving", the responding flag and state repeats.

"moving" is set when a move command is acknowledged and was only ever
cleared by a position poll reporting the blind standing. With the polls
unanswered it stayed set indefinitely, and so did everything waiting for the
blind to stop.

Covered here:

1. A blind counted as moving that has been silent for
   MOVING_REPLY_TIMEOUT is reported as standing, once.
2. Any reply re-arms the expiry.
3. POLL_FAILURES_NOT_RESPONDING unanswered polls in a row report the device
   as not responding; the next reply reports it as responding again.
4. An unchanged state is reported again after STATE_REPORT_INTERVAL, and
   not before.
5. When the silent travel is one of ours and was acknowledged, its target
   is reported as the position (``position_assumed``) until a poll answers.
"""

import os
import sys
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
from pywarema.stick import BlindPosition, WmsStick  # noqa: E402


class _NoTimer:
    def __init__(self, *_args, **_kwargs):
        self.daemon = False

    def start(self):
        return None

    def cancel(self):
        return None


class MovingExpiryTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(stick_mod.threading, "Timer", _NoTimer)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.reports = []
        self.stick = WmsStick(
            port="/dev/null",
            channel=17,
            pan_id="ABCD",
            key="0123456789ABCDEF0123456789ABCDEF",
            callback=lambda _err, msg: self.reports.append(msg["payload"]),
            auto_open=False,
        )
        self.blind = self.stick.blind_add(994624, "Venetian blind")
        self.blind.product_type = 0

    def _poll(self, answer: dict | None) -> None:
        """One complete poll; answer=None lets it time out for good."""
        self.stick.blind_get_position(self.blind.snr_hex, retry=0)
        self.stick._current_msg = self.stick._msg_queue.pop()
        if answer is None:
            self.stick._on_timeout()
            return
        self.stick._handle_received_msg(
            {
                "msg_type": "position",
                "snr": self.blind.snr_hex,
                "snr_num": self.blind.snr,
                "params": answer,
            }
        )

    def _silence(self, seconds: float) -> None:
        self.blind.last_reply_ts -= seconds

    # 1. -----------------------------------------------------------------
    def test_silent_moving_blind_is_reported_standing_once(self):
        self._poll({"position": 99, "angle": 0, "moving": True})
        self.reports.clear()
        self._silence(stick_mod.MOVING_REPLY_TIMEOUT + 1)

        with self.assertLogs(stick_mod._LOGGER, level="WARNING") as logs:
            self.assertTrue(self.stick._expire_moving(self.blind))
        self.assertEqual(len(logs.records), 1)
        self.assertFalse(self.stick._expire_moving(self.blind))

        self.assertEqual(len(self.reports), 1)
        self.assertFalse(self.reports[0]["moving"])
        self.assertEqual(self.reports[0]["position"], 99)

    def test_moving_blind_that_keeps_answering_does_not_expire(self):
        self._poll({"position": 50, "angle": 0, "moving": True})
        self._silence(stick_mod.MOVING_REPLY_TIMEOUT - 1)

        self.assertFalse(self.stick._expire_moving(self.blind))
        self.assertTrue(self.blind.pos_current.moving)

    def test_standing_blind_is_left_alone(self):
        self._poll({"position": 50, "angle": 0, "moving": False})
        self._silence(10 * stick_mod.MOVING_REPLY_TIMEOUT)

        self.assertFalse(self.stick._expire_moving(self.blind))

    def test_watch_moving_runs_the_expiry_and_stops_polling(self):
        self._poll({"position": 99, "angle": 0, "moving": True})
        self._silence(stick_mod.MOVING_REPLY_TIMEOUT + 1)
        self.stick._watch_moving_interval = 0.5

        self.stick._schedule_watch_moving()

        self.assertFalse(self.blind.pos_current.moving)
        self.assertFalse(self.stick._has_queued_msg("blindGetPos"))

    # 2. -----------------------------------------------------------------
    def test_reply_after_expiry_can_report_moving_again(self):
        self._poll({"position": 60, "angle": 0, "moving": True})
        self._silence(stick_mod.MOVING_REPLY_TIMEOUT + 1)
        self.stick._expire_moving(self.blind)

        self._poll({"position": 80, "angle": 0, "moving": True})
        self.assertTrue(self.blind.pos_current.moving)

        # ... and the expiry is armed again for the next silence.
        self._silence(stick_mod.MOVING_REPLY_TIMEOUT + 1)
        self.assertTrue(self.stick._expire_moving(self.blind))

    def test_move_acknowledgement_counts_as_a_reply(self):
        self.blind.pos_current = BlindPosition(pos=0, ang=0, moving=False)
        self.blind.last_reply_ts = 0.0  # never answered so far
        self.stick.blind_set_position(self.blind.snr, 100, 100)
        self.stick._current_msg = self.stick._msg_queue.pop(0)
        self.stick._handle_received_msg(
            {
                "msg_type": "blindMoveToPosResponse",
                "snr": self.blind.snr_hex,
                "snr_num": self.blind.snr,
                "params": {},
            }
        )

        self.assertTrue(self.blind.pos_current.moving)
        self.assertFalse(self.stick._expire_moving(self.blind))

    # 3. -----------------------------------------------------------------
    def test_not_responding_after_a_run_of_unanswered_polls(self):
        self._poll({"position": 50, "angle": 0, "moving": False})
        self.reports.clear()

        for _ in range(stick_mod.POLL_FAILURES_NOT_RESPONDING - 1):
            self._poll(None)
        self.assertTrue(self.blind.responding)
        self.assertEqual(self.reports, [])

        self._poll(None)
        self.assertFalse(self.blind.responding)
        self.assertEqual([r["responding"] for r in self.reports], [False])
        # Further failures do not report again.
        self._poll(None)
        self.assertEqual(len(self.reports), 1)

        self._poll({"position": 50, "angle": 0, "moving": False})
        self.assertTrue(self.blind.responding)
        self.assertEqual(self.reports[-1]["responding"], True)
        self.assertEqual(self.blind.poll_failures, 0)

    def test_a_single_answer_resets_the_failure_count(self):
        for _ in range(stick_mod.POLL_FAILURES_NOT_RESPONDING - 1):
            self._poll(None)
        self._poll({"position": 50, "angle": 0, "moving": False})
        for _ in range(stick_mod.POLL_FAILURES_NOT_RESPONDING - 1):
            self._poll(None)

        self.assertTrue(self.blind.responding)

    # 4. -----------------------------------------------------------------
    def test_unchanged_state_is_repeated_after_the_report_interval(self):
        answer = {"position": 50, "angle": 0, "moving": False}
        self._poll(answer)
        self.reports.clear()

        self._poll(answer)
        self.assertEqual(self.reports, [])

        self.blind.last_report_ts -= stick_mod.STATE_REPORT_INTERVAL + 1
        self._poll(answer)
        self.assertEqual(len(self.reports), 1)
        self.assertEqual(self.reports[0]["position"], 50)

        self._poll(answer)
        self.assertEqual(len(self.reports), 1)

    # 5. -----------------------------------------------------------------
    def _own_travel(self, target: int, acknowledged: bool = True) -> None:
        """Command a travel to ``target``; optionally acknowledge it."""
        self.stick.blind_set_position(self.blind.snr, target, 100)
        self.stick._current_msg = self.stick._msg_queue.pop(0)
        if acknowledged:
            self.stick._handle_received_msg(
                {
                    "msg_type": "blindMoveToPosResponse",
                    "snr": self.blind.snr_hex,
                    "snr_num": self.blind.snr,
                    "params": {},
                }
            )
        else:
            self.stick._current_msg = None

    def test_silent_own_travel_assumes_its_target(self):
        self._poll({"position": 0, "angle": 0, "moving": False})
        self._own_travel(100)
        self._poll({"position": 32, "angle": 0, "moving": True})
        self.reports.clear()
        self._silence(stick_mod.MOVING_REPLY_TIMEOUT + 1)

        with self.assertLogs(stick_mod._LOGGER, level="WARNING") as logs:
            self.assertTrue(self.stick._expire_moving(self.blind))
        self.assertIn("assuming it reached its target 100", logs.output[0])

        self.assertEqual(len(self.reports), 1)
        self.assertFalse(self.reports[0]["moving"])
        self.assertEqual(self.reports[0]["position"], 100)
        self.assertTrue(self.reports[0]["position_assumed"])

    def test_next_answer_replaces_the_assumed_position(self):
        self._poll({"position": 0, "angle": 0, "moving": False})
        self._own_travel(100)
        self._poll({"position": 32, "angle": 0, "moving": True})
        self._silence(stick_mod.MOVING_REPLY_TIMEOUT + 1)
        self.stick._expire_moving(self.blind)
        self.reports.clear()

        # The blind did not get all the way: the answer wins.
        self._poll({"position": 80, "angle": 0, "moving": False})
        self.assertEqual(self.reports[-1]["position"], 80)
        self.assertFalse(self.reports[-1]["position_assumed"])
        self.assertFalse(self.blind.position_assumed)

    def test_confirming_answer_is_reported_to_clear_the_flag(self):
        self._poll({"position": 0, "angle": 0, "moving": False})
        self._own_travel(100)
        self._poll({"position": 32, "angle": 0, "moving": True})
        self._silence(stick_mod.MOVING_REPLY_TIMEOUT + 1)
        self.stick._expire_moving(self.blind)
        self.reports.clear()

        # Same position as assumed: still reported, now as a reading.
        self._poll({"position": 100, "angle": 0, "moving": False})
        self.assertEqual(len(self.reports), 1)
        self.assertEqual(self.reports[0]["position"], 100)
        self.assertFalse(self.reports[0]["position_assumed"])

    def test_unacknowledged_travel_keeps_the_last_position(self):
        self._poll({"position": 32, "angle": 0, "moving": True})
        self._own_travel(100, acknowledged=False)
        self.reports.clear()
        self._silence(stick_mod.MOVING_REPLY_TIMEOUT + 1)

        self.assertTrue(self.stick._expire_moving(self.blind))
        self.assertEqual(self.reports[0]["position"], 32)
        self.assertFalse(self.reports[0]["position_assumed"])

    def test_travel_started_elsewhere_keeps_the_last_position(self):
        # No command of ours: a wall switch started this travel.
        self._poll({"position": 45, "angle": 0, "moving": True})
        self.reports.clear()
        self._silence(stick_mod.MOVING_REPLY_TIMEOUT + 1)

        with self.assertLogs(stick_mod._LOGGER, level="WARNING") as logs:
            self.stick._expire_moving(self.blind)
        self.assertIn("keeping its last reported position 45", logs.output[0])
        self.assertEqual(self.reports[0]["position"], 45)
        self.assertFalse(self.reports[0]["position_assumed"])

    def test_stop_forgets_the_target(self):
        self._poll({"position": 0, "angle": 0, "moving": False})
        self._own_travel(100)
        self._poll({"position": 32, "angle": 0, "moving": True})
        self.stick.blind_stop(self.blind.snr)
        self.reports.clear()
        self._silence(stick_mod.MOVING_REPLY_TIMEOUT + 1)

        self.stick._expire_moving(self.blind)
        self.assertEqual(self.reports[0]["position"], 32)
        self.assertFalse(self.reports[0]["position_assumed"])


if __name__ == "__main__":
    unittest.main()
