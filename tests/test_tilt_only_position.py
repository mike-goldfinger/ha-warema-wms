"""Tests for the position a tilt-only command names.

A blindMoveToPos frame is one target state: position and slat angle
together. A tilt-only command ("turn the slats, do not travel") therefore
has to name a position, and until now that was the last *polled* position.
Two things went wrong with it on venetian blinds:

- Tilt during a closing travel: the blind was seen at 72 %, so 72 % became
  the target and the blind stopped there.
- Tilt after a travel whose last poll was missed: the blind had arrived at
  100 % but was last seen at 99 %, so the tilt command drove it back up by
  one percent.

The stick now resolves the position itself (callers pass ``None``):

1. While a travel of our own is under way: its target.
2. Otherwise: the last polled position.
3. Slat roofs (no position axis): none, as before.
4. The target is forgotten when a poll *sent after the acknowledgement*
   reports the blind standing, on stop, and when the travel command was
   never acknowledged.
"""

import os
import sys
import time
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
from pywarema.stick import BlindPosition, WmsMessage, WmsStick  # noqa: E402


class _NoTimer:
    def __init__(self, *_args, **_kwargs):
        self.daemon = False

    def start(self):
        return None

    def cancel(self):
        return None


def make_stick() -> WmsStick:
    return WmsStick(
        port="/dev/null",
        channel=17,
        pan_id="ABCD",
        key="0123456789ABCDEF0123456789ABCDEF",
        callback=lambda *_: None,
        auto_open=False,
    )


class TiltOnlyPositionTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(stick_mod.threading, "Timer", _NoTimer)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stick = make_stick()
        self.blind = self.stick.blind_add(994624, "Venetian blind")
        self.blind.product_type = 0
        self.blind.pos_current = BlindPosition(pos=0, ang=0, moving=False)

    def _send_next(self, cmd: str | None = None) -> WmsMessage:
        """Take a queued message 'in flight', as _process_queue would."""
        queue = self.stick._msg_queue
        index = 0
        if cmd is not None:
            index = next(i for i, m in enumerate(queue) if m.cmd == cmd)
        msg = queue.pop(index)
        self.stick._current_msg = msg
        msg.com_ts = time.time()
        return msg

    def _ack(self) -> None:
        self.stick._handle_received_msg(
            {
                "msg_type": "blindMoveToPosResponse",
                "snr": self.blind.snr_hex,
                "snr_num": self.blind.snr,
                "params": {},
            }
        )

    def _poll_reply(self, position: int, moving: bool) -> None:
        self.stick._handle_received_msg(
            {
                "msg_type": "position",
                "snr": self.blind.snr_hex,
                "snr_num": self.blind.snr,
                "params": {"position": position, "angle": 0, "moving": moving},
            }
        )

    def _poll(self, position: int, moving: bool) -> None:
        """One complete poll: queued, sent, answered."""
        self.stick.blind_get_position(self.blind.snr_hex)
        self._send_next("blindGetPos")
        self._poll_reply(position, moving)

    def _last_move(self) -> WmsMessage:
        return [m for m in self.stick._msg_queue if m.cmd == "blindMoveToPos"][-1]

    def _travel_to(self, position: int) -> None:
        """Command a travel and have the motor acknowledge it."""
        self.stick.blind_set_position(self.blind.snr, position, 100)
        self._send_next("blindMoveToPos")
        self._ack()

    # 1. -----------------------------------------------------------------
    def test_tilt_during_own_travel_names_the_travel_target(self):
        self._travel_to(100)
        self._poll(72, moving=True)

        self.stick.blind_set_position(self.blind.snr, None, 0)

        self.assertEqual(self._last_move().params["pos"], 100)

    def test_tilt_after_missed_final_poll_names_the_travel_target(self):
        # The blind has arrived, but its last answer was "99 %, moving".
        self._travel_to(100)
        self._poll(99, moving=True)

        self.stick.blind_set_position(self.blind.snr, None, 0)

        self.assertEqual(self._last_move().params["pos"], 100)

    def test_moving_expiry_keeps_the_travel_target(self):
        self._travel_to(100)
        self._poll(99, moving=True)
        self.blind.last_reply_ts -= stick_mod.MOVING_REPLY_TIMEOUT + 1

        self.assertTrue(self.stick._expire_moving(self.blind))
        self.stick.blind_set_position(self.blind.snr, None, 0)

        self.assertEqual(self._last_move().params["pos"], 100)

    # 2. -----------------------------------------------------------------
    def test_tilt_while_standing_names_the_polled_position(self):
        self._poll(40, moving=False)

        self.stick.blind_set_position(self.blind.snr, None, 50)

        self.assertEqual(self._last_move().params["pos"], 40)
        # A tilt-only command is not a travel: it leaves no target behind.
        self.assertIsNone(self.blind.move_target)

    def test_tilt_with_unknown_position_sends_none_and_requests_a_poll(self):
        self.blind.pos_current = BlindPosition(pos=-1, ang=0, moving=False)

        self.stick.blind_set_position(self.blind.snr, None, 50)

        self.assertIsNone(self._last_move().params["pos"])
        self.assertTrue(self.stick._has_queued_msg("blindGetPos", self.blind.snr_hex))

    # 3. -----------------------------------------------------------------
    def test_slat_roof_never_names_a_position(self):
        self.blind.product_type = 27  # SlatRoofL60
        self.blind.move_target = 100

        self.stick.blind_set_position(self.blind.snr, None, 50)

        self.assertIsNone(self._last_move().params["pos"])

    # 4. -----------------------------------------------------------------
    def test_standing_poll_after_ack_clears_the_target(self):
        self._travel_to(100)
        self._poll(100, moving=False)

        self.assertIsNone(self.blind.move_target)
        self.stick.blind_set_position(self.blind.snr, None, 0)
        self.assertEqual(self._last_move().params["pos"], 100)

    def test_standing_poll_sent_before_the_ack_keeps_the_target(self):
        # A poll is already on the air when the travel is commanded; the
        # motor answers it "standing" because it has not set off yet.
        self.stick.blind_get_position(self.blind.snr_hex)
        poll = self._send_next("blindGetPos")
        poll.com_ts = time.time() - 1.0
        self.stick.blind_set_position(self.blind.snr, 100, 100)
        self._poll_reply(0, moving=False)
        self.assertEqual(self.blind.move_target, 100)

        self._send_next("blindMoveToPos")
        self._ack()
        self.assertEqual(self.blind.move_target, 100)

    def test_stop_clears_the_target(self):
        self._travel_to(100)
        self._poll(30, moving=True)

        self.stick.blind_stop(self.blind.snr_hex, get_pos_on_stop=False)
        self.assertIsNone(self.blind.move_target)

        self.stick.blind_set_position(self.blind.snr, None, 0)
        self.assertEqual(self._last_move().params["pos"], 30)

    def test_unacknowledged_travel_leaves_no_target(self):
        self.stick.blind_set_position(self.blind.snr, 100, 100)
        move = self._send_next("blindMoveToPos")
        move.retry = 0
        self.stick._on_timeout()

        self.assertIsNone(self.blind.move_target)

    def test_superseded_travel_does_not_clear_the_new_target(self):
        self.stick.blind_set_position(self.blind.snr, 100, 100)
        self._send_next("blindMoveToPos")
        self.stick.blind_set_position(self.blind.snr, 20, 100)
        self.stick._on_timeout()  # the first, superseded command

        self.assertEqual(self.blind.move_target, 20)

    def test_new_travel_replaces_the_target(self):
        self._travel_to(100)
        self._travel_to(20)

        self.stick.blind_set_position(self.blind.snr, None, 0)
        self.assertEqual(self._last_move().params["pos"], 20)


if __name__ == "__main__":
    unittest.main()
