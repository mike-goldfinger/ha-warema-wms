"""Synchronous reads wait for their answer from the moment they are sent.

A synchronous MB8 read queues its frame behind whatever is already waiting -
at startup a position poll for every device. Its answer window used to start
at enqueue: in issue #35 a product info read waited 3.6 s for its turn, timed
out 0.6 s before it was sent, and the answer that came 95 ms after sending
was dropped. The receiver then stayed at ``product_type=None``.

Covered here:

1. A read that waits in the queue longer than its timeout still gets its
   answer once it is sent.
2. A read that is sent but not answered times out ``timeout`` after sending.
3. A read that never leaves the queue gives up after ``SYNC_QUEUE_WAIT`` and
   is taken out of the queue, so it is not sent for nobody.
4. ``read_product_info`` fills in the product type in the issue #35 case.
"""

import os
import sys
import threading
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
from pywarema.stick import WmsMessage, WmsStick  # noqa: E402

SNR = "CA3B01"


class _InertTimer:
    """threading.Timer stand-in that never fires: the test drives the queue."""

    def __init__(self, *_args, **_kwargs):
        self.daemon = False

    def start(self):
        pass

    def cancel(self):
        pass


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


def _product_reply() -> dict:
    return {
        "msg_type": "mb8ReadResponse",
        "snr": SNR,
        "snr_num": 0,
        "params": {"block": 37, "addr": 12, "size": 4, "data": b"\x02\x03\x00\x01"},
    }


class SyncWaitFromSendTest(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.object(stick_mod.threading, "Timer", _InertTimer)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.stick = make_stick()
        self.stick.blind_add(SNR, "receiver")
        # Another device's poll occupies the slot: the read has to wait.
        self.stick._current_msg = WmsMessage("blindGetPos", "000001", {})

    def _later(self, delay: float, action) -> threading.Thread:
        def run():
            time.sleep(delay)
            action()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        return t

    def _free_slot_and_send(self) -> None:
        with self.stick._queue_lock:
            self.stick._current_msg = None
        self.stick._process_queue()

    # 1. -----------------------------------------------------------------
    def test_queued_longer_than_timeout_still_gets_answer(self):
        def send_then_answer():
            self._free_slot_and_send()
            time.sleep(0.05)
            self.stick._handle_received_msg(_product_reply())

        t = self._later(0.3, send_then_answer)
        data = self.stick._mb8_read_sync(SNR, block=37, addr=12, size=4, timeout=0.2)
        t.join()
        self.assertEqual(data, b"\x02\x03\x00\x01")

    # 2. -----------------------------------------------------------------
    def test_sent_but_unanswered_times_out_after_send(self):
        t = self._later(0.1, self._free_slot_and_send)
        start = time.monotonic()
        data = self.stick._mb8_read_sync(SNR, block=37, addr=12, size=4, timeout=0.2)
        elapsed = time.monotonic() - start
        t.join()
        self.assertIsNone(data)
        # 0.1 s in the queue + 0.2 s answer window, not 0.2 s from enqueue.
        self.assertGreaterEqual(elapsed, 0.28)
        self.assertLess(elapsed, 1.0)

    # 3. -----------------------------------------------------------------
    def test_never_sent_gives_up_and_leaves_queue(self):
        with mock.patch.object(stick_mod, "SYNC_QUEUE_WAIT", 0.2):
            data = self.stick._mb8_read_sync(
                SNR, block=37, addr=12, size=4, timeout=0.1
            )
        self.assertIsNone(data)
        self.assertFalse(
            any(m.cmd == "mb8Read" for m in self.stick._msg_queue),
            "a read given up on must not stay queued",
        )

    # 4. -----------------------------------------------------------------
    def test_read_product_info_behind_polls(self):
        def send_then_answer():
            self._free_slot_and_send()
            time.sleep(0.05)
            self.stick._handle_received_msg(_product_reply())

        t = self._later(0.3, send_then_answer)
        info = self.stick.read_product_info(SNR, timeout=0.2)
        t.join()
        self.assertEqual(info, (2, False))
        blind = self.stick._get_blind(SNR)
        self.assertEqual(blind.product_type, 2)
        self.assertFalse(blind.is_with_blinds)


if __name__ == "__main__":
    unittest.main()
