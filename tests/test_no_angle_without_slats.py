"""Tests for the angle byte of a move command on products without slats.

A blindMoveToPos frame has one byte for the slat angle. A roller shutter or
an awning has no slats, so the byte is sent as 0xFF ("not used"). Products
with slats, and devices that were never identified, get the angle as before.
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
from pywarema.protocol import encode_cmd  # noqa: E402
from pywarema.stick import WmsStick  # noqa: E402


class _NoTimer:
    def __init__(self, *_args, **_kwargs):
        self.daemon = False

    def start(self):
        return None

    def cancel(self):
        return None


def move_frame(product_type, is_with_blinds, position, angle) -> str:
    stick = WmsStick(
        port="/dev/null",
        channel=17,
        pan_id="ABCD",
        key="0123456789ABCDEF0123456789ABCDEF",
        callback=lambda *_: None,
        auto_open=False,
    )
    blind = stick.blind_add(0x013BCA, "shutter")
    blind.product_type = product_type
    blind.is_with_blinds = is_with_blinds
    with mock.patch.object(stick_mod.threading, "Timer", _NoTimer):
        stick.blind_set_position(0x013BCA, position, angle)
    msg = next(m for m in stick._msg_queue if m.cmd == "blindMoveToPos")
    return encode_cmd(msg.cmd, msg.snr, msg.params)["cmd"]


class NoAngleWithoutSlatsTest(unittest.TestCase):
    def test_roller_shutter_gets_no_angle(self):
        self.assertTrue(move_frame(2, False, 100, 100).endswith("707003C8FFFFFF}"))
        self.assertTrue(move_frame(2, False, 50, -100).endswith("70700364FFFFFF}"))
        self.assertTrue(move_frame(2, False, 0, -100).endswith("70700300FFFFFF}"))

    def test_roller_shutter_with_unread_flag_gets_no_angle(self):
        self.assertTrue(move_frame(2, None, 100, 100).endswith("707003C8FFFFFF}"))

    def test_venetian_blind_keeps_angle(self):
        self.assertTrue(move_frame(0, True, 100, 100).endswith("707003C8CAFFFF}"))
        self.assertTrue(move_frame(0, True, 0, -100).endswith("7070030034FFFF}"))

    def test_unidentified_device_keeps_angle(self):
        self.assertTrue(move_frame(None, None, 100, 100).endswith("707003C8CAFFFF}"))

    def test_slats_flag_wins_over_product_type(self):
        self.assertTrue(move_frame(2, True, 100, 100).endswith("707003C8CAFFFF}"))


if __name__ == "__main__":
    unittest.main()
