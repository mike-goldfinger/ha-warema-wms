"""Tests for the serial link failure paths (USB stick or socket:// via ser2net).

pyserial is supplied by Home Assistant in production.  Stub it here like the
other protocol tests so this stays runnable with the standard library alone.
"""

import os
import sys
import types
import unittest
from unittest.mock import patch

sys.modules.setdefault("serial", types.SimpleNamespace(Serial=object))
_serial_stub = sys.modules["serial"]
if not hasattr(_serial_stub, "SerialException"):
    _serial_stub.SerialException = type("SerialException", (IOError,), {})

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "custom_components",
        "warema_wms",
    ),
)

from pywarema import stick as stick_module  # noqa: E402
from pywarema.stick import WmsMessage, WmsStick  # noqa: E402

SerialException = stick_module.serial.SerialException


class FakeSerial:
    """Minimal serial port double."""

    def __init__(self, read_exc=None, write_exc=None):
        self.is_open = True
        self.read_exc = read_exc
        self.write_exc = write_exc
        self.written = []

    def read(self, _size):
        if self.read_exc is not None:
            raise self.read_exc
        return b""

    def write(self, data):
        if self.write_exc is not None:
            raise self.write_exc
        self.written.append(data)

    def close(self):
        self.is_open = False


class TimerSpy:
    """Record timers without starting background threads."""

    instances = []

    def __init__(self, delay, callback):
        self.delay = delay
        self.callback = callback
        self.cancelled = False
        self.__class__.instances.append(self)

    def start(self):
        pass

    def cancel(self):
        self.cancelled = True


def _message(cmd="blindGetPos"):
    return WmsMessage(cmd, "000001", {})


class TestOpenSerial(unittest.TestCase):
    """The port must be passed positionally: serial_for_url(url, ...)."""

    def test_serial_for_url_gets_port_positionally(self):
        stick = WmsStick(
            port="socket://192.168.1.2:8638",
            channel=17,
            pan_id="ABCD",
            key="0123456789ABCDEF0123456789ABCDEF",
            callback=lambda *_: None,
            auto_open=False,
        )
        calls = []

        def fake_serial_for_url(*args, **kwargs):
            calls.append((args, kwargs))
            return FakeSerial()

        with patch.multiple(
            stick_module.serial,
            create=True,
            serial_for_url=fake_serial_for_url,
            EIGHTBITS=8,
            PARITY_NONE="N",
            STOPBITS_ONE=1,
        ):
            stick._open_serial()

        self.assertEqual(len(calls), 1)
        args, kwargs = calls[0]
        self.assertEqual(args, ("socket://192.168.1.2:8638",))
        self.assertNotIn("port", kwargs)
        self.assertEqual(kwargs["write_timeout"], 1.0)


class FakeSocket:
    def __init__(self, fail=()):
        self.options = {}
        self.fail = set(fail)

    def setsockopt(self, level, option, value):
        if option in self.fail:
            raise OSError("not supported")
        self.options[(level, option)] = value


class TestTcpKeepalive(unittest.TestCase):
    """A gateway that vanishes silently must be noticed (#25)."""

    def _open(self, port_path, port):
        stick = WmsStick(
            port=port_path,
            channel=17,
            pan_id="ABCD",
            key="0123456789ABCDEF0123456789ABCDEF",
            callback=lambda *_: None,
            auto_open=False,
        )
        with patch.multiple(
            stick_module.serial,
            create=True,
            serial_for_url=lambda *a, **k: port,
            EIGHTBITS=8,
            PARITY_NONE="N",
            STOPBITS_ONE=1,
        ):
            return stick._open_serial()

    def test_socket_port_gets_keepalive(self):
        import socket

        port = FakeSerial()
        port._socket = FakeSocket()
        self.assertIs(self._open("socket://192.168.1.2:8638", port), port)
        opts = port._socket.options
        self.assertEqual(opts[(socket.SOL_SOCKET, socket.SO_KEEPALIVE)], 1)
        if hasattr(socket, "TCP_KEEPIDLE"):
            self.assertEqual(
                opts[(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE)],
                stick_module.TCP_KEEPALIVE_IDLE,
            )
            self.assertEqual(
                opts[(socket.IPPROTO_TCP, socket.TCP_KEEPCNT)],
                stick_module.TCP_KEEPALIVE_COUNT,
            )
        if hasattr(socket, "TCP_USER_TIMEOUT"):
            self.assertEqual(
                opts[(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT)],
                stick_module.TCP_USER_TIMEOUT_MS,
            )

    def test_unsupported_option_is_skipped(self):
        import socket

        port = FakeSerial()
        port._socket = FakeSocket(fail={getattr(socket, "TCP_KEEPIDLE", -1)})
        self._open("socket://192.168.1.2:8638", port)
        self.assertEqual(
            port._socket.options[(socket.SOL_SOCKET, socket.SO_KEEPALIVE)], 1
        )

    def test_usb_port_and_missing_socket_are_left_alone(self):
        port = FakeSerial()
        self.assertIs(self._open("/dev/ttyUSB0", port), port)
        self.assertIs(self._open("socket://192.168.1.2:8638", FakeSerial()).is_open, True)


class TestSerialFailures(unittest.TestCase):
    """A dead link must trigger a reconnect from both the read and write side."""

    def setUp(self):
        TimerSpy.instances.clear()
        self.stick = WmsStick(
            port="socket://192.168.1.2:8638",
            channel=17,
            pan_id="ABCD",
            key="0123456789ABCDEF0123456789ABCDEF",
            callback=lambda *_: None,
            auto_open=False,
        )

    def test_write_failure_keeps_message_and_requests_reconnect(self):
        self.stick._serial = FakeSerial(
            write_exc=SerialException("write failed: Broken pipe")
        )
        msg = _message()
        self.stick._msg_queue.append(msg)

        with patch("pywarema.stick.threading.Timer", TimerSpy):
            self.stick._process_queue()

        self.assertIsNone(self.stick._current_msg)
        self.assertEqual(self.stick._msg_queue, [msg])
        self.assertTrue(self.stick._reconnect_event.is_set())
        # The message's timeout timer is started before the write (so a fast
        # reply finds it); on a failed write it must not be left running.
        self.assertTrue(all(t.cancelled for t in TimerSpy.instances))
        self.assertIsNone(msg.timer)

    def test_queue_waits_while_reconnect_pending(self):
        self.stick._serial = FakeSerial()
        self.stick._msg_queue.append(_message())
        self.stick._reconnect_event.set()

        with patch("pywarema.stick.threading.Timer", TimerSpy):
            self.stick._process_queue()

        self.assertIsNone(self.stick._current_msg)
        self.assertEqual(len(self.stick._msg_queue), 1)
        self.assertEqual(self.stick._serial.written, [])

    def test_reader_reconnects_on_socket_disconnect(self):
        """Any read error (not only the USB text) must try to reconnect."""
        self.stick._serial = FakeSerial(read_exc=SerialException("socket disconnected"))
        attempts = []

        def fake_reconnect():
            attempts.append(1)
            self.stick._stop_event.set()
            return True

        with patch.object(self.stick, "_reconnect_serial", fake_reconnect):
            self.stick._reader_loop()

        self.assertEqual(attempts, [1])
        self.assertNotEqual(self.stick.status, "error")

    def test_reader_stops_when_reconnect_fails(self):
        self.stick._serial = FakeSerial(
            read_exc=SerialException("read failed: timed out")
        )

        with patch.object(self.stick, "_reconnect_serial", return_value=False):
            self.stick._reader_loop()  # must return instead of spinning

    def test_reader_handles_reconnect_request_from_writer(self):
        self.stick._serial = FakeSerial()
        self.stick._reconnect_event.set()
        attempts = []

        def fake_reconnect():
            attempts.append(1)
            self.stick._stop_event.set()
            return True

        with patch.object(self.stick, "_reconnect_serial", fake_reconnect):
            self.stick._reader_loop()

        self.assertEqual(attempts, [1])

    def test_reconnect_success_resumes_queue(self):
        self.stick._serial = FakeSerial()
        self.stick._reconnect_event.set()
        self.stick._recv_buffer = "{garbage"

        with patch("pywarema.stick.threading.Timer", TimerSpy), patch.object(
            self.stick, "_open_serial", return_value=FakeSerial()
        ), patch.object(self.stick._stop_event, "wait", return_value=False):
            self.assertTrue(self.stick._reconnect_serial())

        self.assertFalse(self.stick._reconnecting)
        self.assertFalse(self.stick._reconnect_event.is_set())
        self.assertEqual(self.stick._recv_buffer, "")
        self.assertEqual(len(TimerSpy.instances), 1)
        self.assertEqual(
            TimerSpy.instances[0].callback.__func__, self.stick._process_queue.__func__
        )

    def test_reconnect_keeps_trying_with_growing_delay(self):
        """A gateway that is down for minutes must not end the reader (#25)."""
        self.stick._serial = FakeSerial()
        delays = []
        outcomes = [SerialException("Could not open port")] * 8 + [FakeSerial()]

        def fake_wait(delay):
            delays.append(delay)
            return False

        with patch("pywarema.stick.threading.Timer", TimerSpy), patch.object(
            self.stick, "_open_serial", side_effect=outcomes
        ) as opener, patch.object(self.stick._stop_event, "wait", fake_wait):
            self.assertTrue(self.stick._reconnect_serial())

        self.assertEqual(opener.call_count, 9)
        self.assertEqual(delays, [1, 2, 5, 10, 30, 60, 60, 60, 60])
        self.assertFalse(self.stick._reconnecting)

    def test_status_is_error_while_the_port_stays_away(self):
        self.stick._serial = FakeSerial()
        statuses = []

        def fake_open():
            statuses.append(self.stick.status)
            if len(statuses) <= 6:
                raise SerialException("Connection refused")
            return FakeSerial()

        with patch("pywarema.stick.threading.Timer", TimerSpy), patch.object(
            self.stick, "_open_serial", side_effect=fake_open
        ), patch.object(self.stick._stop_event, "wait", return_value=False):
            self.assertTrue(self.stick._reconnect_serial())

        # Status flips to "error" after RECONNECT_REPORT_AFTER (5) failures.
        self.assertNotEqual(statuses[4], "error")
        self.assertEqual(statuses[5], "error")

    def test_reconnect_stops_when_the_stick_is_stopped(self):
        self.stick._serial = FakeSerial()
        calls = []

        def fake_wait(_delay):
            calls.append(1)
            return len(calls) >= 3  # disconnect() during the third wait

        with patch.object(
            self.stick, "_open_serial", side_effect=SerialException("refused")
        ) as opener, patch.object(self.stick._stop_event, "wait", fake_wait):
            self.assertFalse(self.stick._reconnect_serial())

        self.assertEqual(opener.call_count, 2)
        self.assertFalse(self.stick._reconnecting)

    def test_unexpected_error_is_logged_and_retried(self):
        self.stick._serial = FakeSerial()
        outcomes = [ValueError("bug"), FakeSerial()]

        with patch("pywarema.stick.threading.Timer", TimerSpy), patch.object(
            self.stick, "_open_serial", side_effect=outcomes
        ) as opener, patch.object(
            self.stick._stop_event, "wait", return_value=False
        ), self.assertLogs("pywarema.stick", level="ERROR") as logs:
            self.assertTrue(self.stick._reconnect_serial())

        self.assertEqual(opener.call_count, 2)
        self.assertIn("Unexpected error", logs.output[0])

    def test_reconnect_queues_the_init_sequence_first(self):
        """A re-plugged stick has lost key and channel: init runs before
        the commands that waited for the link."""
        self.stick._serial = FakeSerial()
        waiting = _message()
        self.stick._msg_queue.append(waiting)

        with patch("pywarema.stick.threading.Timer", TimerSpy), patch.object(
            self.stick, "_open_serial", return_value=FakeSerial()
        ), patch.object(self.stick._stop_event, "wait", return_value=False):
            self.assertTrue(self.stick._reconnect_serial())

        self.assertEqual(
            [m.cmd for m in self.stick._msg_queue],
            [
                "stickGetName",
                "stickGetVersion",
                "stickSetKey",
                "stickSwitchChannel",
                "blindGetPos",
            ],
        )
        self.assertIs(self.stick._msg_queue[-1], waiting)


if __name__ == "__main__":
    unittest.main()
