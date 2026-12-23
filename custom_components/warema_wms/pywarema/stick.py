"""
WmsStick - Python port of the WMS Stick controller.

Ported from JavaScript wms-vb-stick.js and wms-vb-stick-usb.js.

This module provides the WmsStick class which manages:
  - Serial port communication with the WMS USB Stick (FTDI FT232R)
  - Message queue with timeout/retry logic
  - Blind (cover) device management
  - Position polling
  - Scan for devices on the WMS network

Usage:
    stick = WmsStick(
        port="/dev/ttyUSB1",
        channel=17,
        pan_id="ABCD",
        key="1234567890ABCDEF0123456789ABCDEF",
        callback=my_callback,
    )
    await stick.connect()
"""

import asyncio
import logging
import socket
import threading
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Dict, List, Optional

import serial

from .protocol import (
    ADDR_ABSENT_POSITION,
    ADDR_ABSENT_SLAT_ANGLE,
    ADDR_CALIBRATION_DOWN,
    ADDR_CALIBRATION_UP,
    ADDR_COMFORT_AUTO_ENABLED,
    ADDR_COMFORT_POSITION,
    ADDR_COMFORT_SLAT_ANGLE,
    ADDR_COMMON_IS_ABSENT,
    ADDR_MANUAL_DWELL_TIME,
    ADDR_MANUAL_POSITION,
    ADDR_MANUAL_SLAT_ANGLE,
    ADDR_MAX_ANGLE,
    ADDR_MIN_ANGLE,
    ADDR_MOTOR_ROTATION,
    ADDR_RUN_TIME_DOWN,
    ADDR_RUN_TIME_UP,
    ADDR_SLAT_ROOF_MIN_ANGLE,
    ADDR_TILTING_STEPS,
    ADDR_TILTING_TIME,
    CLEARABLE_MOTOR_PARAMS,
    SLAT_MOTOR_PARAMS,
    SUPPORTED_DEVICE_TYPES,
    MOTOR_PARAM_BLOCK,
    PRODUCT_ADDR,
    PRODUCT_BLOCK,
    PRODUCT_TYPES_WITH_TILT,
    SW_INFO_ADDR,
    SW_INFO_BLOCK,
    SW_INFO_DEVICE_TYPE_OFFSET,
    SW_INFO_SIZE,
    default_angle_range,
    has_slat_params,
    has_slat_roof_param_layout,
    has_standard_param_layout,
    MotorParameters,
    angle_hex_to_percent,
    decode_frame,
    encode_cmd,
    manual_position_from_byte,
    manual_position_to_byte,
    pos_percent_to_hex,
    product_angle_from_byte,
    product_angle_to_byte,
    product_type_name,
    slat_angle_from_byte,
    slat_angle_to_byte,
    snr_hex_to_num,
    snr_num_to_hex,
    tilting_time_from_byte,
    tilting_time_to_byte,
)

_LOGGER = logging.getLogger(__name__)

# Delay between processing queued messages (ms → seconds)
DELAY_MSG_PROC = 0.005  # 5 ms

# Timeouts and retries (from JS wmsMsgNew switch)
CMD_SETTINGS = {
    "blindGetPos": {"timeout": 0.500, "delay_after": 0.100, "retry": 5},
    "blindMoveToPos": {"timeout": 0.500, "delay_after": 0.300, "retry": 3},
    "lightSetLevel": {"timeout": 0.500, "delay_after": 0.300, "retry": 3},
    "blindStopMove": {"timeout": 0.200, "delay_after": 0.005, "retry": 3},
    "waveRequest": {"timeout": 0.500, "delay_after": 0.300, "retry": -1},
    "scanRequest": {"timeout": 0.750, "delay_after": 0.000, "retry": -1},
    # Stick-side link measurement: short answer window, a few retries.
    "connectionQuality": {"timeout": 0.500, "delay_after": 0.100, "retry": 3},
}

# blindMoveToPos retries used for tilt-only motors (slat roofs), which have no
# position axis and, per issue #7's logs, stop listening for seconds at a
# time: the v1.9.0-beta.5 log of a Lamaxa L50 shows the motor deaf to every
# frame for about 3 s in the middle of each travel and for 13 s right after
# one, while two other devices on the same stick answered throughout. The
# default 4 attempts (retry=3) at 0.5 s cover ~2 s; 30 attempts cover ~15 s,
# enough to outlast the longest gap seen. Retries of a user command are sent
# back to back (they keep their priority, see _on_timeout), so the budget is
# a time window, not a count that stretches with the queue - see issue #7.
SLAT_ROOF_MOVE_RETRY = 29
# How many times to retry reading a slat-roof motor's tilt range after the
# one-shot read at startup failed. A retry is only attempted right after the
# motor answered a position poll (i.e. while it is awake), so the attempts
# are spread over minutes, not fired in a burst - see issue #7.
SLAT_ROOF_RANGE_READ_ATTEMPTS = 20
DEFAULT_TIMEOUT = 2.0
DEFAULT_RETRY = -1  # -1 = no retry
# A synchronous read or write waits for its answer only once its frame has
# been sent. Before that it may sit in the queue behind the position polls of
# every other device (at startup that takes several seconds); this caps how
# long it waits there. Until now the answer window started at enqueue, and a
# product info read timed out before it was even sent - see issue #35.
SYNC_QUEUE_WAIT = 30.0
SYNC_WAIT_SLICE = 0.05

# "{R<key mode><transmission mode>": key 0 = factory key, 1 = network key;
# transmission 1 = P2P, 6 = WideP2P.
DEFAULT_RADIO_MODE = "06"
PROBE_RADIO_MODES = ("11", "16", "01", DEFAULT_RADIO_MODE)
# Devices that never joined a network listen on the broadcast PAN with the factory key.
BROADCAST_PAN_ID = "FFFF"
BROADCAST_PAN_RADIO_MODES = ("01", DEFAULT_RADIO_MODE)
# Frames sent per radio mode when probing a device by serial number. Until
# now the probe sent a single frame per mode and waited 2 s. Issue #7's logs
# show that the slat-roof motor of the same installation typically ignores
# the first frame after an idle period and answers the second or third; a
# light from the same family will not behave better, so one frame per mode
# says very little. Six frames at 0.5 s make the probe about as persistent as
# a tilt command - see issue #8.
PROBE_FRAME_TIMEOUT = 0.5
PROBE_FRAME_RETRY = 5

# Retry count for background position polls (pos-upd / watch-moving). The full
# CMD_SETTINGS retry (5) is meant for one-shot user queries; a periodic 5 s poll
# repeats anyway, so a single retry is enough. This keeps an unreachable motor
# from burning ~3 s of serial airtime (6 attempts) every cycle.
POS_POLL_RETRY = 1

# A blind counts as travelling from the moment a move command is acknowledged
# until a position poll reports it standing. If the polls go unanswered that
# moment never comes, so "moving" needs an expiry of its own: after this many
# seconds without any reply from the device the flag is dropped. Longer than
# the longest silence seen on a motor that was in fact still answering (13 s
# on a slat roof, issue #7).
MOVING_REPLY_TIMEOUT = 20.0
# Consecutive position polls (each including its retry) without an answer
# after which a device is reported as not responding. With the 5 s poll
# interval that is about a minute.
POLL_FAILURES_NOT_RESPONDING = 12
# A device's state is reported to the callback when it changes. On top of
# that it is repeated at this interval even when nothing changed, so that a
# consumer that lost or misapplied one report converges again by itself.
STATE_REPORT_INTERVAL = 60.0

# Transfer block (issue #34): block 8 holds a staging copy of block 38,
# shifted by 7 bytes; its byte 0 is the take-over command/status.
TRANSFER_BLOCK = 8
TRANSFER_BLOCK_OFFSET = 7
TRANSFER_CHUNK_SIZE = 32
TRANSFER_TAKE_OVER_WAIT = 0.1  # s before the first status read
TRANSFER_VERIFY_TRIES = 6
TRANSFER_VERIFY_INTERVAL = 0.2  # s between status reads


class MotorWriteResult(str, Enum):
    """Outcome of ``WmsStick.write_motor_parameters``."""

    # Written, verified, and the device confirmed the take-over (or there
    # was nothing to write).
    APPLIED = "applied"
    # Written and verified, but the device did not confirm the take-over;
    # the values were stored directly and may only take effect after the
    # device has been without power.
    STORED_ONLY = "stored_only"
    # The requested bytes were written, but bytes outside the request changed
    # as well. They are logged with address, old and new value and left as
    # they are: a direct write-back would only be stored, so the read-back
    # would look clean while the device kept running on the changed values.
    SIDE_EFFECTS = "side_effects"
    # Not written, or the requested bytes did not verify.
    FAILED = "failed"

    def __bool__(self) -> bool:
        return self in (MotorWriteResult.APPLIED, MotorWriteResult.STORED_ONLY)


# Size of the persistent motor-parameter block (block 38, addrs 0..495).
BLOCK_38_SIZE = 496

# Reconnect back-off in seconds; the last value repeats until the port is back.
RECONNECT_DELAYS = (1, 2, 5, 10, 30, 60)
# Failed attempts after which the stick status becomes "error" (issue #25).
RECONNECT_REPORT_AFTER = 5

# TCP keepalive for socket:// ports (issue #25). Without it a gateway that
# vanishes without closing the connection (power or network loss) is never
# noticed: the read just times out forever. Idle 20 s, then 4 probes 10 s
# apart -> a dead peer is detected after about 60 s. TCP_USER_TIMEOUT covers
# the case where unacknowledged data is pending, where keepalive does not run.
TCP_KEEPALIVE_IDLE = 20
TCP_KEEPALIVE_INTERVAL = 10
TCP_KEEPALIVE_COUNT = 4
TCP_USER_TIMEOUT_MS = 60_000


def _enable_tcp_keepalive(port) -> None:
    """Turn on TCP keepalive on a pyserial ``socket://`` port.

    pyserial keeps the connection in the private ``_socket`` attribute; if it
    is missing or an option is not available on this platform, that option is
    skipped. A dead peer then makes the next read fail, which starts the
    normal reconnect.
    """
    sock = getattr(port, "_socket", None)
    if sock is None:
        _LOGGER.debug("WmsStick: no socket on %r, TCP keepalive not set", port)
        return
    options = [
        (socket.SOL_SOCKET, getattr(socket, "SO_KEEPALIVE", None), 1),
        (socket.IPPROTO_TCP, getattr(socket, "TCP_KEEPIDLE", None), TCP_KEEPALIVE_IDLE),
        (
            socket.IPPROTO_TCP,
            getattr(socket, "TCP_KEEPINTVL", None),
            TCP_KEEPALIVE_INTERVAL,
        ),
        (socket.IPPROTO_TCP, getattr(socket, "TCP_KEEPCNT", None), TCP_KEEPALIVE_COUNT),
        (
            socket.IPPROTO_TCP,
            getattr(socket, "TCP_USER_TIMEOUT", None),
            TCP_USER_TIMEOUT_MS,
        ),
    ]
    for level, option, value in options:
        if option is None:
            continue
        try:
            sock.setsockopt(level, option, value)
        except OSError as exc:
            _LOGGER.debug("WmsStick: setsockopt(%s) failed: %s", option, exc)


@dataclass
class BlindPosition:
    """Represents the position of a blind."""

    pos: int = 0  # 0-100 (0=open, 100=closed)
    ang: int = 0  # -100 to +100
    moving: bool = False
    # Raw valance position hex from the position frame ('00'-'C8', or 'FF' =
    # not present). Kept as the wire hex so the coordinator can apply the same
    # 0xFF-is-unset handling it uses for the main position.
    valance_1: str | None = None
    valance_2: str | None = None

    def equals(self, other: "BlindPosition") -> bool:
        """Check equality."""
        return (
            self.pos == other.pos
            and self.ang == other.ang
            and self.moving == other.moving
            and self.valance_1 == other.valance_1
            and self.valance_2 == other.valance_2
        )


@dataclass
class Blind:
    """Represents a WMS blind/cover device."""

    snr: int  # Integer serial number
    snr_hex: str  # 6-char hex (byte-reversed wire format)
    name: str
    pos_current: BlindPosition = field(
        default_factory=lambda: BlindPosition(-1, 0, False)
    )
    pos_requested: BlindPosition = field(
        default_factory=lambda: BlindPosition(0, 0, False)
    )
    device_type: str = "20"
    device_type_str: str = "Actuator UP"
    # Product info read from Block 37 (the motor's productParameters).
    # None means "not yet read" or "read failed" - callers should fall back to
    # device-type-based heuristics in that case.
    product_type: int | None = None
    product_type_str: str | None = None
    is_with_blinds: bool | None = None  # True if the motor has tilting slats
    # Two digits after "{R" in unicast frames: key mode + transmission mode.
    # Radio motors answer the factory key ("06"); some actuators (dimmers)
    # only answer the network key ("11").
    radio_mode: str = DEFAULT_RADIO_MODE
    # Real tilt-angle range in degrees, read from Block 38 (productSettings).
    # None means "not yet read" - callers fall back to the WMS_ANGLE default
    # (-75..+75, correct for venetian blinds). Slat-roof motors use a
    # different, sometimes asymmetric range (e.g. -45..+90). See issue #7.
    min_angle: int | None = None
    max_angle: int | None = None
    # Bookkeeping for the deferred tilt-range read on slat-roof motors: how
    # many retries were spent and whether one is currently in flight.
    angle_range_attempts: int = 0
    angle_range_pending: bool = False
    # Position of the last travel we commanded that has not been seen to end
    # yet. A tilt-only command names this position instead of the last polled
    # one: the frame always carries position and angle together, and a polled
    # position that lags behind (mid-travel, or a missed final poll) would
    # turn "only turn the slats" into a travel to wherever the blind was last
    # seen. Cleared when a poll sent after the acknowledgement reports the
    # blind standing, on stop, and when the command was never acknowledged.
    move_target: int | None = None
    # time.time() of the acknowledgement of that travel (comparable with
    # WmsMessage.com_ts); None until then.
    move_target_ack_ts: float | None = None
    # time.monotonic() of the last frame this device answered (0 = never).
    last_reply_ts: float = 0.0
    # Consecutive position polls that ended without an answer.
    poll_failures: int = 0
    # False once POLL_FAILURES_NOT_RESPONDING polls in a row went unanswered.
    responding: bool = True
    # Set while the "moving" expiry has fired and no reply has come in since,
    # so the warning is logged once per silence, not every watch interval.
    moving_expired: bool = False
    # True while the reported position is the target of our own travel,
    # assumed by the "moving" expiry, and no poll has confirmed it yet.
    position_assumed: bool = False
    # time.monotonic() of the last state report to the callback.
    last_report_ts: float = 0.0


class WmsMessage:
    """A queued WMS command message."""

    def __init__(self, cmd: str, snr, params: dict):
        """Initialize a WMS message.

        Args:
            cmd: Command name
            snr: Serial number (int or hex string)
            params: Command parameters
        """
        self.cmd = cmd
        if isinstance(snr, int):
            self.snr_num = snr
            self.snr = snr_num_to_hex(snr)
        else:
            self.snr = str(snr).upper().zfill(6)
            self.snr_num = snr_hex_to_num(self.snr)

        self.params = params
        self.stick_cmd = encode_cmd(cmd, self.snr, params)

        settings = CMD_SETTINGS.get(cmd, {})
        self.timeout = settings.get("timeout", DEFAULT_TIMEOUT)
        self.delay_after = settings.get("delay_after", 0.0)
        self.retry = settings.get("retry", DEFAULT_RETRY)
        self.on_end: Optional[Callable] = None
        self.queued_ts = time.time()
        self.com_ts: Optional[float] = None
        # Set by _enqueue(priority=True); a retry of this message after a
        # timeout keeps its place at the head of the queue instead of being
        # appended behind the background position polls - see issue #7.
        self.priority = False
        # Set when a newer command for the same device made this one moot
        # while it was in flight (sent, waiting for the reply or retrying).
        # A superseded message is not retried after a timeout and its late
        # reply must not update the device state - see issue #7.
        self.superseded = False
        # Timeout timer of the attempt that is currently in flight. It
        # belongs to the message, not to the stick: a timer that outlives its
        # message must not be able to abort whichever message is in flight
        # by the time it fires.
        self.timer: Optional[threading.Timer] = None

    def apply_radio_mode(self, radio_mode: str) -> None:
        """Re-address a default-mode unicast frame with another radio mode."""
        default_prefix = "{R" + DEFAULT_RADIO_MODE
        frame = self.stick_cmd["cmd"]
        if radio_mode != DEFAULT_RADIO_MODE and frame.startswith(default_prefix):
            self.stick_cmd["cmd"] = "{R" + radio_mode + frame[len(default_prefix) :]


class WmsStick:
    """Controls a Warema WMS USB Stick over serial port.

    Manages the message queue, serial communication, and blind state.
    Runs a background thread for serial I/O.

    Callback signature: callback(error: str|None, msg: dict|None)
    msg dict has keys: 'topic', 'payload'
    """

    def __init__(
        self,
        port: str,
        channel: int,
        pan_id: str,
        key: str,
        callback: Callable,
        auto_open: bool = True,
    ):
        """Initialize the WMS Stick.

        Args:
            port: Serial port path (e.g. '/dev/ttyUSB1' or 'socket://192.168.1.2:8638')
            channel: WMS network channel (e.g. 17)
            pan_id: WMS network PAN ID (4-char hex, e.g. 'ABCD')
            key: WMS network key (32-char hex)
            callback: Callback function(error, msg)
            auto_open: If True, open port immediately on connect()
        """
        self.port_path = port
        self.channel = channel
        self.pan_id = pan_id.upper()
        self.key = key.upper()
        self.callback = callback
        self.auto_open = auto_open

        self.status = "created"
        self._serial: Optional[serial.Serial] = None
        self._reader_thread: Optional[threading.Thread] = None
        self._queue_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        # Set by any thread that sees the serial link die (e.g. a failed
        # write); the reader thread owns the port and performs the reconnect.
        self._reconnect_event = threading.Event()
        self._reconnecting = False

        self._blinds: Dict[str, Blind] = {}  # keyed by snr_hex
        self._msg_queue: List[WmsMessage] = []
        # Guards the queue AND the in-flight slot (_current_msg). Checking
        # the slot, taking the next message and occupying the slot have to
        # be one step: _process_queue is kicked from many timer threads.
        # Re-entrant so helpers can be combined; on_end callbacks are always
        # called with the lock released.
        self._queue_lock = threading.RLock()
        self._current_msg: Optional[WmsMessage] = None

        self._scanned_devices: Dict[str, dict] = {}
        self._scan_in_progress = False

        self._sensor = {
            "snr": 0,
            "snr_hex": "000000",
            "temp_outdoor": None,
            "wind": None,
            "photo1": None,
            "photo2": None,
            "photo3": None,
            "photo4": None,
            "dusk": None,
            "precipitation": None,
            "rain": None,
            "battery": None,
        }

        # Position update polling
        self._pos_upd_interval: float = 0.0
        self._pos_upd_timer: Optional[threading.Timer] = None

        # Watch moving blinds interval
        self._watch_moving_interval: float = 0.0
        self._watch_moving_timer: Optional[threading.Timer] = None

        self._recv_buffer = ""

    # -----------------------------------------------------------------------
    # Public API
    # -----------------------------------------------------------------------

    def connect(self) -> None:
        """Open the serial port and initialize the WMS network.

        Starts background threads for reading and queue processing.
        Raises serial.SerialException on failure.
        """
        _LOGGER.info("WmsStick: Connecting to %s", self.port_path)
        self._serial = self._open_serial()
        self.status = "init"

        self._stop_event.clear()

        # Start reader thread
        self._reader_thread = threading.Thread(
            target=self._reader_loop, daemon=True, name="wms-reader"
        )
        self._reader_thread.start()

        # Start queue processor thread
        self._queue_thread = threading.Thread(
            target=self._queue_loop, daemon=True, name="wms-queue"
        )
        self._queue_thread.start()

        # Initialize WMS network
        self._init_wms_network()

    def disconnect(self) -> None:
        """Close the serial port and stop background threads."""
        _LOGGER.info("WmsStick: Disconnecting from %s", self.port_path)
        self._stop_event.set()

        # Cancel timers
        with self._queue_lock:
            current = self._current_msg
        if current is not None and current.timer is not None:
            current.timer.cancel()
        if self._pos_upd_timer:
            self._pos_upd_timer.cancel()
            self._pos_upd_timer = None
        if self._watch_moving_timer:
            self._watch_moving_timer.cancel()
            self._watch_moving_timer = None

        if self._serial and self._serial.is_open:
            self._serial.close()

        self.status = "created"

    def scan_devices(self, auto_assign_blinds: bool = False) -> None:
        """Scan the WMS network for devices.

        Results are delivered via callback with topic 'wms-vb-scanned-devices'.

        Args:
            auto_assign_blinds: If True, automatically add found blinds.
        """
        if self._scan_in_progress:
            _LOGGER.info("WmsStick: Scan already in progress")
            return

        self._scanned_devices = {}
        self._scan_in_progress = True

        def finish_scan(error, msg_sent, msg_rcv):
            """Called after the last scan request completes."""
            self._finish_scanned_devices(auto_assign_blinds)

        # Send 3 scan requests (some devices don't answer the first)
        self._enqueue(WmsMessage("scanRequest", 0, {"pan_id": self.pan_id}))
        self._enqueue(WmsMessage("scanRequest", 0, {"pan_id": self.pan_id}))
        msg = WmsMessage("scanRequest", 0, {"pan_id": self.pan_id})
        msg.on_end = finish_scan
        self._enqueue(msg)
        # A scan is normally started after the command queue has gone idle.
        # Wake it explicitly; otherwise the scan requests remain queued until
        # another command happens to restart queue processing.
        threading.Timer(DELAY_MSG_PROC, self._process_queue).start()

    def blind_add(self, snr, name: str) -> Blind:
        """Add a blind to the stick's device list.

        Args:
            snr: Serial number (int or hex string)
            name: Logical name for the blind

        Returns:
            The created Blind object.
        """
        if isinstance(snr, int):
            snr_num = snr
            snr_hex = snr_num_to_hex(snr)
        else:
            snr_hex = str(snr).upper().zfill(6)
            snr_num = snr_hex_to_num(snr_hex)

        if snr_hex in self._blinds:
            _LOGGER.warning("WmsStick: Blind %s already added", snr_hex)
            return self._blinds[snr_hex]

        blind = Blind(snr=snr_num, snr_hex=snr_hex, name=name)
        self._blinds[snr_hex] = blind
        _LOGGER.info("WmsStick: Added blind %s (%s)", name, snr_hex)
        return blind

    def blind_remove(self, blind_id) -> int:
        """Remove a blind from the device list.

        Args:
            blind_id: snr (int), snr_hex (str), or name (str)

        Returns:
            Number of blinds removed.
        """
        blind = self._get_blind(blind_id)
        if blind and blind.snr_hex in self._blinds:
            del self._blinds[blind.snr_hex]
            _LOGGER.info("WmsStick: Removed blind %s", blind.snr_hex)
            return 1
        return 0

    def blind_get_position(self, blind_id=None, retry: int | None = None) -> None:
        """Request the current position of a blind.

        Args:
            blind_id: snr, snr_hex, or name. If None, queries all blinds.
            retry: Optional override for the message retry count. Background
                polls pass a low value (POS_POLL_RETRY); explicit user queries
                leave it None to use the CMD_SETTINGS default.
        """
        if blind_id is None:
            for blind in list(self._blinds.values()):
                self.blind_get_position(blind.snr_hex, retry=retry)
            return

        blind = self._get_blind(blind_id)
        if not blind:
            _LOGGER.warning(
                "WmsStick: blind_get_position: Cannot find blind '%s'", blind_id
            )
            return

        def on_complete(error, msg_sent, msg_rcv):
            # error is "" (empty string) on success, "timeout" on timeout
            if error == "timeout":
                self._note_poll_failure(blind)
            if error != "timeout" and msg_rcv:
                self._note_reply(blind)
                p = msg_rcv.get("params", {})
                # Log the raw state bytes: byte 0 and byte 1 are product-
                # dependent, so their raw values (and the values they take at
                # the physical end positions) are what tells us how a given
                # device reports position and slat angle.
                _LOGGER.debug(
                    "WMS pos frame %s: byte0=0x%02X byte1=0x%02X moving=%s "
                    "-> pos=%s angle=%s product_type=%s",
                    blind.snr_hex,
                    p.get("position_raw", 0xFF),
                    p.get("angle_raw", 0xFF),
                    p.get("moving"),
                    p.get("position"),
                    p.get("angle"),
                    blind.product_type,
                )
                # decode_frame() scaled angle_raw with the default (venetian
                # blind) range. Re-scale it with this motor's real, possibly
                # asymmetric range when known (e.g. slat roofs: -45..+90
                # instead of the assumed -75..+75) - see issue #7.
                ang = self._rescale_angle(blind, p)
                # The position poll cannot read the slat angle back while the
                # blind is raised (angle == None). Keep the last known angle in
                # that case instead of discarding it.
                if ang is None:
                    ang = blind.pos_current.ang
                new_pos = BlindPosition(
                    pos=p.get("position", blind.pos_current.pos),
                    ang=ang,
                    moving=p.get("moving", False),
                    valance_1=p.get("valance_1", blind.pos_current.valance_1),
                    valance_2=p.get("valance_2", blind.pos_current.valance_2),
                )
                if not new_pos.moving:
                    self._clear_move_target(blind, poll_sent_ts=msg_sent.com_ts)
                # A real answer replaces an assumed position; report it even
                # when it matches, so the flag is cleared downstream too.
                was_assumed = blind.position_assumed
                blind.position_assumed = False
                self._update_blind_pos(blind, new_pos, force=was_assumed)
                # The motor just answered, so it is awake: a good moment to
                # fetch its real tilt range if the startup read missed it
                # (slat-roof motors sleep through most reads) - see issue #7.
                self._request_slat_roof_angle_range(blind)

        msg = WmsMessage("blindGetPos", blind.snr, {})
        if retry is not None:
            msg.retry = retry
        msg.on_end = on_complete
        self._enqueue(msg)
        # Trigger queue processing (matching JS behavior)
        threading.Timer(DELAY_MSG_PROC, self._process_queue).start()

    def blind_set_position(
        self,
        blind_id,
        position: Optional[int],
        angle: Optional[int],
        on_complete: Optional[Callable] = None,
        valance_1: Optional[int] = None,
        valance_2: Optional[int] = None,
    ) -> None:
        """Move a blind to the specified position and angle.

        Args:
            blind_id: snr, snr_hex, or name
            position: 0-100 (0=open, 100=closed), or None for "do not
                travel" (a tilt-only command). The frame still has to name a
                position; which one is resolved here - see
                _position_for_tilt_only.
            angle: -100 to +100 (slat angle), or None to leave the slats alone
            on_complete: Optional callback(error, msg_sent, msg_rcv) called when
                         the motor acknowledges the command.
            valance_1: 0-100 valance position, or None to leave it alone.
            valance_2: second valance channel, same convention.

        A valance is driven by this same command: the frame is one target
        state covering every axis, which is why the valance arguments extend
        this method rather than getting a command of their own.

        The motor orders the axes of a frame itself: asked to extend and
        lower the valance at once it extends first, pauses, then lowers, and
        it never drags a lowered valance while the cover travels - it raises
        the valance, moves, and lowers it again at the destination. A lowered
        valance is accepted at any cover position.
        """
        blind = self._get_blind(blind_id)
        if not blind:
            _LOGGER.warning(
                "WmsStick: blind_set_position: Cannot find blind '%s'", blind_id
            )
            return

        if position is None:
            position = self._position_for_tilt_only(blind)
        else:
            # A travel of our own: remember where it is heading until it is
            # seen to end, for tilt-only commands that arrive meanwhile.
            blind.move_target = position
            blind.move_target_ack_ts = None

        blind.pos_requested = BlindPosition(
            pos=blind.pos_current.pos if position is None else position,
            ang=blind.pos_current.ang if angle is None else angle,
            moving=True,
            valance_1=(
                blind.pos_current.valance_1
                if valance_1 is None
                else pos_percent_to_hex(valance_1)
            ),
            valance_2=(
                blind.pos_current.valance_2
                if valance_2 is None
                else pos_percent_to_hex(valance_2)
            ),
        )

        def _on_complete(error, msg_sent, msg_rcv):
            # error is "" (empty string) on success, "timeout" on timeout and
            # "superseded" when a newer command replaced this one in flight.
            # A late reply to a superseded command must not touch the state
            # either: the newer command's reply is the one that counts.
            if error == "timeout" and not msg_sent.superseded:
                # Never acknowledged: the motor most likely did not get the
                # command, so there is no travel whose target a later
                # tilt-only command could safely name.
                blind.move_target = None
                blind.move_target_ack_ts = None
            if not error and not msg_sent.superseded:
                self._note_reply(blind)
                if blind.move_target is not None:
                    blind.move_target_ack_ts = time.time()
                # Optimistically adopt the commanded angle. The position poll
                # cannot read the slat angle back (returns 0xFF while raised), so
                # without this the tilt state would never reflect what we just
                # commanded and the UI would appear "stuck".
                # The valance is adopted the same way: it is reported by the
                # position poll, but only once the motor has finished moving
                # it, so without this the slider would snap back mid-travel.
                new_pos = BlindPosition(
                    pos=blind.pos_current.pos,
                    ang=blind.pos_requested.ang,
                    moving=True,
                    valance_1=blind.pos_requested.valance_1,
                    valance_2=blind.pos_requested.valance_2,
                )
                self._update_blind_pos(blind, new_pos)
            if on_complete:
                on_complete(error, msg_sent, msg_rcv)

        # A product without slats has no angle axis. Its frame carries 0xFF
        # ("not used") in the angle byte, as the valance bytes do on a product
        # without a valance, instead of an angle the receiver has no use for.
        # Only when the device is known to have no slats: an unidentified
        # device keeps getting the angle.
        has_slats = blind.is_with_blinds or has_slat_params(
            blind.product_type, blind.is_with_blinds
        )
        msg_params = {
            "pos": position,
            "ang": angle if has_slats else None,
            "valance_1": valance_1,
            "valance_2": valance_2,
        }
        # Encode the angle with this motor's real range when known (e.g. a
        # slat roof's -45..+90), so outgoing commands land on the same
        # physical angle that incoming readings are decoded to - see issue #7.
        angle_range = self._angle_range(blind)
        if angle_range is not None:
            msg_params["min_angle"], msg_params["max_angle"] = angle_range
        msg = WmsMessage("blindMoveToPos", blind.snr, msg_params)
        msg.on_end = _on_complete
        if has_slat_roof_param_layout(blind.product_type):
            msg.retry = SLAT_ROOF_MOVE_RETRY
        # Drop any blindMoveToPos still queued/retrying for this blind before
        # adding the new target: without this, clicking the tilt slider again
        # while the motor hasn't answered the previous command yet (e.g. it
        # went back to sleep) piles up multiple, sometimes contradictory,
        # targets that then fire one after another - see issue #7.
        self._remove_queued_msgs(cmd="blindMoveToPos", snr_hex=blind.snr_hex)
        # The same for a blindMoveToPos that is already in flight: it must
        # not be retried behind the new target - see _supersede_current_msg.
        self._supersede_current_msg(cmd="blindMoveToPos", snr_hex=blind.snr_hex)
        self._enqueue(msg, priority=True)
        threading.Timer(DELAY_MSG_PROC, self._process_queue).start()

    def light_set_level(
        self,
        blind_id,
        level: int,
        on_complete: Optional[Callable] = None,
    ) -> None:
        """Set the brightness of a dimming actuator.

        A dimming actuator carries its brightness in the same state byte and
        with the same encoding a motor uses for its position (percent * 2), and
        it is driven by the same command. Setting brightness is therefore the
        position command applied to a dimmer, which is why the two share this
        code path.

        Args:
            blind_id: snr, snr_hex, or name
            level: 0-100 (0 = off, 100 = full brightness)
            on_complete: Optional callback(error, msg_sent, msg_rcv).
        """
        level = max(0, min(100, int(level)))
        device = self._get_blind(blind_id)
        if not device:
            _LOGGER.warning(
                "WmsStick: light_set_level: Cannot find device '%s'", blind_id
            )
            return

        device.pos_requested = BlindPosition(pos=level, ang=0, moving=True)

        def _on_complete(error, msg_sent, msg_rcv):
            if error != "timeout":
                # Adopt the commanded level right away so the light reports the
                # requested brightness before the next poll comes in.
                new_pos = BlindPosition(
                    pos=level,
                    ang=device.pos_current.ang,
                    moving=False,
                    valance_1=device.pos_current.valance_1,
                    valance_2=device.pos_current.valance_2,
                )
                self._update_blind_pos(device, new_pos)
            if on_complete:
                on_complete(error, msg_sent, msg_rcv)

        _LOGGER.debug("WmsStick: light_set_level %s -> %d%%", device.snr_hex, level)
        msg = WmsMessage("lightSetLevel", device.snr, {"level": level})
        msg.on_end = _on_complete
        self._enqueue(msg, priority=True)
        threading.Timer(DELAY_MSG_PROC, self._process_queue).start()

    def blind_stop(
        self,
        blind_id=None,
        get_pos_on_stop: bool = True,
        on_complete: Optional[Callable] = None,
    ) -> None:
        """Stop a blind's movement.

        Args:
            blind_id: snr, snr_hex, or name. If None, stops all blinds.
            get_pos_on_stop: If True, request position after stopping.
            on_complete: Optional callback(error, msg_sent, msg_rcv) called when
                         the motor acknowledges the stop command.
        """
        if blind_id is None:
            for blind in list(self._blinds.values()):
                self.blind_stop(blind.snr_hex, get_pos_on_stop=False)
            if get_pos_on_stop:
                for blind in list(self._blinds.values()):
                    self.blind_get_position(blind.snr_hex)
            return

        blind = self._get_blind(blind_id)
        if not blind:
            _LOGGER.warning("WmsStick: blind_stop: Cannot find blind '%s'", blind_id)
            return

        # Remove pending commands for this blind, and make sure a move that
        # is in flight (sent, unanswered, retrying) is not re-sent after the
        # stop - otherwise the motor stops and then sets off again towards
        # the old target. See _supersede_current_msg / issue #7.
        self._remove_queued_msgs(snr_hex=blind.snr_hex)
        self._supersede_current_msg(cmd="blindMoveToPos", snr_hex=blind.snr_hex)
        # The travel ends here, wherever the blind is by now.
        blind.move_target = None
        blind.move_target_ack_ts = None

        msg = WmsMessage("blindStopMove", blind.snr, {})
        if on_complete:
            msg.on_end = on_complete
        # A stop is the one command the user is waiting for right now; it
        # goes ahead of the background position polls.
        self._enqueue(msg, priority=True)
        # Kick the queue processor in case it is idle (e.g. after a delay_after period)
        threading.Timer(DELAY_MSG_PROC, self._process_queue).start()

        if get_pos_on_stop:
            self.blind_get_position(blind.snr_hex)

    # ---- Motor firmware parameter R/W ------------------------------------
    #
    # The methods below read and write the persistent firmware parameters
    # that are programmed into the motor itself (manualOperation,
    # comfortPosition, isAbsent). These survive power cycles and apply when
    # the handheld remote operates the motor.

    def mb8_read(
        self,
        blind_id,
        block: int,
        addr: int,
        size: int,
        on_complete: Optional[Callable] = None,
        retry: Optional[int] = None,
        timeout: Optional[float] = None,
    ) -> Optional["WmsMessage"]:
        """Read raw bytes from a parameter block on a device.

        Sends a generic MB8 read request (opcode 0x8010) and delivers the
        response to ``on_complete``. The response's ``params['data']`` is the
        raw ``bytes`` returned by the device.

        Args:
            blind_id: Device identifier (snr int, snr_hex str, or name).
            block: Block number (0-255), e.g. 38 for the parameter block.
            addr: Block address (0-65535).
            size: Number of bytes to read (1-255).
            on_complete: Optional callback(error, msg_sent, msg_rcv).
            retry: Optional override of the per-message retry count (the
                default for mb8Read is no retry).
            timeout: Optional override of the per-frame answer window.

        Returns:
            The queued message (None if the device is unknown), so a
            synchronous caller can tell when its frame was sent.
        """
        blind = self._get_blind(blind_id)
        if not blind:
            _LOGGER.warning("WmsStick: mb8_read: Cannot find blind '%s'", blind_id)
            if on_complete:
                on_complete("blind-not-found", None, None)
            return None

        msg = WmsMessage(
            "mb8Read", blind.snr, {"block": block, "addr": addr, "size": size}
        )
        if retry is not None:
            msg.retry = retry
        if timeout is not None:
            msg.timeout = timeout
        if on_complete:
            msg.on_end = on_complete
        self._enqueue(msg)
        threading.Timer(DELAY_MSG_PROC, self._process_queue).start()
        return msg

    def mb8_write(
        self,
        blind_id,
        block: int,
        addr: int,
        data,
        on_complete: Optional[Callable] = None,
    ) -> Optional["WmsMessage"]:
        """Write raw bytes to a parameter block on a device.

        Sends a generic MB8 write request (opcode 0x8020). The device echoes
        the write back via opcode 0x8021 - the echo is delivered through
        ``on_complete``.

        Args:
            blind_id: Device identifier.
            block: Block number.
            addr: Block address.
            data: Bytes to write - accepts bytes, list[int], int (single byte),
                  or hex string.
            on_complete: Optional callback(error, msg_sent, msg_rcv).
        """
        blind = self._get_blind(blind_id)
        if not blind:
            _LOGGER.warning("WmsStick: mb8_write: Cannot find blind '%s'", blind_id)
            if on_complete:
                on_complete("blind-not-found", None, None)
            return None

        msg = WmsMessage(
            "mb8Write", blind.snr, {"block": block, "addr": addr, "data": data}
        )
        if on_complete:
            msg.on_end = on_complete
        self._enqueue(msg)
        threading.Timer(DELAY_MSG_PROC, self._process_queue).start()
        return msg

    def read_motor_parameters(
        self, blind_id, timeout: float = 8.0
    ) -> Optional[MotorParameters]:
        """Read the persistent firmware parameters of an actuator (block 38).

        Issues seven parallel MB8 reads covering:
          - manualOperation.settingDown (addrs 301..305)
          - scene.comfort / Komfortposition (addrs 435..436)
          - common.isAbsent (addr 1)
          - common.isComfortAutoEnabled (addr 2)
          - scene.absent (addrs 439..440)
          - productSettings (addrs 463..475, 13 bytes)

        Returns:
            A populated ``MotorParameters`` on success, or ``None`` if any
            read timed out / failed. Individual fields can still be ``None``
            when the device returned the 0xFF "unset" sentinel.
        """
        blind = self._get_blind(blind_id)
        if not blind:
            _LOGGER.warning(
                "WmsStick: read_motor_parameters: Cannot find blind '%s'", blind_id
            )
            return None

        if has_slat_roof_param_layout(blind.product_type):
            return self._read_slat_roof_angle_range(blind, timeout)

        if not has_standard_param_layout(blind.product_type):
            _LOGGER.debug(
                "WmsStick: read_motor_parameters: skipping %s, product type %s "
                "lays out block 38 differently",
                blind.snr_hex,
                blind.product_type,
            )
            return None

        params = MotorParameters()
        done = threading.Event()
        msgs: list = []
        remaining = [6]
        failed = [False]

        def make_cb(setter):
            def cb(error, msg_sent, msg_rcv):
                if error == "timeout" or msg_rcv is None:
                    failed[0] = True
                else:
                    try:
                        setter(msg_rcv["params"].get("data", b""))
                    except Exception as exc:  # pylint: disable=broad-except
                        _LOGGER.exception(
                            "read_motor_parameters: decode error: %s", exc
                        )
                        failed[0] = True
                remaining[0] -= 1
                if remaining[0] <= 0:
                    done.set()

            return cb

        def set_manual(data: bytes) -> None:
            if len(data) >= 5:
                params.manual_position = manual_position_from_byte(data[0])
                params.manual_angle = slat_angle_from_byte(data[1])
                # data[2] = dummy (always 0xFF), data[3] reserved
                params.manual_dwell_time = None if data[4] == 0xFF else int(data[4])

        def set_comfort(data: bytes) -> None:
            if len(data) >= 2:
                params.comfort_position = manual_position_from_byte(data[0])
                params.comfort_angle = slat_angle_from_byte(data[1])

        def set_is_absent(data: bytes) -> None:
            if len(data) >= 1:
                params.is_absent = None if data[0] == 0xFF else bool(data[0])

        def set_comfort_auto(data: bytes) -> None:
            if len(data) >= 1:
                params.comfort_auto_enabled = None if data[0] == 0xFF else bool(data[0])

        def set_absent_scene(data: bytes) -> None:
            if len(data) >= 2:
                params.absent_position = manual_position_from_byte(data[0])
                params.absent_angle = slat_angle_from_byte(data[1])

        def set_product_settings(data: bytes) -> None:
            # 13 bytes starting at ADDR_RUN_TIME_UP (463):
            # [0] runTimeUp, [1] runTimeDown, [2-5] padding/unknown,
            # [6] calibrationUp, [7] calibrationDown, [8] tiltingTime,
            # [9] minAngle, [10] maxAngle, [11] tiltingSteps, [12] motorRotation
            #
            # This layout applies to the actuators driving blinds, shutters and
            # awnings. Slat-roof motors lay out block 38 differently, so the
            # raw bytes are logged to make the difference visible.
            _LOGGER.debug(
                "WMS block38[%d..%d] for %s: %s (product_type=%s)",
                ADDR_RUN_TIME_UP,
                ADDR_RUN_TIME_UP + len(data) - 1,
                blind.snr_hex,
                data.hex(),
                blind.product_type,
            )
            if len(data) >= 13:
                params.run_time_up = None if data[0] == 0xFF else int(data[0])
                params.run_time_down = None if data[1] == 0xFF else int(data[1])
                params.calibration_up = None if data[6] == 0xFF else int(data[6])
                params.calibration_down = None if data[7] == 0xFF else int(data[7])
                params.tilting_time = tilting_time_from_byte(data[8])
                params.min_angle = product_angle_from_byte(data[9])
                params.max_angle = product_angle_from_byte(data[10])
                params.tilting_steps = None if data[11] == 0xFF else int(data[11])
                params.motor_rotation = None if data[12] == 0xFF else bool(data[12])

        msgs.append(
            self.mb8_read(
                blind.snr_hex,
                block=MOTOR_PARAM_BLOCK,
                addr=ADDR_MANUAL_POSITION,
                size=5,
                on_complete=make_cb(set_manual),
            )
        )
        msgs.append(
            self.mb8_read(
                blind.snr_hex,
                block=MOTOR_PARAM_BLOCK,
                addr=ADDR_COMFORT_POSITION,
                size=2,
                on_complete=make_cb(set_comfort),
            )
        )
        msgs.append(
            self.mb8_read(
                blind.snr_hex,
                block=MOTOR_PARAM_BLOCK,
                addr=ADDR_COMMON_IS_ABSENT,
                size=1,
                on_complete=make_cb(set_is_absent),
            )
        )
        msgs.append(
            self.mb8_read(
                blind.snr_hex,
                block=MOTOR_PARAM_BLOCK,
                addr=ADDR_COMFORT_AUTO_ENABLED,
                size=1,
                on_complete=make_cb(set_comfort_auto),
            )
        )
        msgs.append(
            self.mb8_read(
                blind.snr_hex,
                block=MOTOR_PARAM_BLOCK,
                addr=ADDR_ABSENT_POSITION,
                size=2,
                on_complete=make_cb(set_absent_scene),
            )
        )
        msgs.append(
            self.mb8_read(
                blind.snr_hex,
                block=MOTOR_PARAM_BLOCK,
                addr=ADDR_RUN_TIME_UP,
                size=13,
                on_complete=make_cb(set_product_settings),
            )
        )

        if not self._wait_sent_msgs(msgs, done, timeout):
            _LOGGER.warning(
                "WmsStick: read_motor_parameters: timeout for %s", blind.snr_hex
            )
            return None
        if failed[0]:
            _LOGGER.warning(
                "WmsStick: read_motor_parameters: one or more reads failed for %s",
                blind.snr_hex,
            )
            return None
        _LOGGER.debug(
            "read_motor_parameters %s: run_up=%s run_dn=%s tilt_t=%s min_ang=%s "
            "max_ang=%s steps=%s motor_rot=%s cal_up=%s cal_dn=%s "
            "absent_pos=%s absent_ang=%s comfort_auto=%s",
            blind.snr_hex,
            params.run_time_up,
            params.run_time_down,
            params.tilting_time,
            params.min_angle,
            params.max_angle,
            params.tilting_steps,
            params.motor_rotation,
            params.calibration_up,
            params.calibration_down,
            params.absent_position,
            params.absent_angle,
            params.comfort_auto_enabled,
        )
        return params

    def _read_slat_roof_angle_range(
        self, blind: "Blind", timeout: float
    ) -> Optional[MotorParameters]:
        """Read the tilt-angle range (productSettings.minAngle/maxAngle) for a
        slat-roof motor (Lamellendach).

        Slat-roof motors lay out block 38 differently from the standard
        actuator layout: there is no position axis, so productSettings is
        much shorter and minAngle/maxAngle sit at addresses 463/464 instead
        of 472/473 - the device's own parameter layout, checked against real
        hardware logs (issue #7). The other fields (run/calibration times,
        tilting steps, motor rotation) either don't exist for this product
        or aren't needed for tilt scaling, so only the two angle bytes are
        read.

        Also updates ``blind.min_angle``/``blind.max_angle`` directly so the
        live position-poll callback can scale ``angle_raw`` correctly without
        a second round trip.
        """
        params = MotorParameters()
        done = threading.Event()
        result: dict = {"failed": False}

        def on_complete(error, msg_sent, msg_rcv):
            if error == "timeout" or msg_rcv is None:
                result["failed"] = True
            else:
                data = msg_rcv["params"].get("data", b"")
                if len(data) >= 2:
                    params.min_angle = product_angle_from_byte(data[0])
                    params.max_angle = product_angle_from_byte(data[1])
            done.set()

        msg = self.mb8_read(
            blind.snr_hex,
            block=MOTOR_PARAM_BLOCK,
            addr=ADDR_SLAT_ROOF_MIN_ANGLE,
            size=2,
            on_complete=on_complete,
        )

        if not self._wait_sent_msgs([msg], done, timeout) or result["failed"]:
            _LOGGER.warning(
                "WmsStick: _read_slat_roof_angle_range: read failed for %s "
                "(motor asleep?) - will retry after its next position reply",
                blind.snr_hex,
            )
            return None

        self._adopt_slat_roof_angle_range(blind, params.min_angle, params.max_angle)
        return params

    def _adopt_slat_roof_angle_range(
        self, blind: "Blind", min_angle: Optional[int], max_angle: Optional[int]
    ) -> bool:
        """Store a freshly read tilt range on ``blind`` if it is plausible.

        A degenerate range (equal or reversed bounds) would make every angle
        scaling divide by zero / go backwards. Leave blind.min_angle/max_angle
        at None (product fallback, see ``_angle_range``) rather than adopting
        a bad read - a misread device should fall back, not break tilt
        scaling. Returns True when the range was adopted.
        """
        if min_angle is not None and max_angle is not None and min_angle < max_angle:
            blind.min_angle = min_angle
            blind.max_angle = max_angle
            _LOGGER.info(
                "WmsStick: slat-roof angle range for %s: min=%s max=%s",
                blind.snr_hex,
                min_angle,
                max_angle,
            )
            return True
        _LOGGER.warning(
            "WmsStick: _read_slat_roof_angle_range: implausible range for "
            "%s (min=%s max=%s), keeping default",
            blind.snr_hex,
            min_angle,
            max_angle,
        )
        return False

    def _request_slat_roof_angle_range(self, blind: "Blind") -> bool:
        """Queue a non-blocking read of a slat-roof motor's tilt range.

        The one-shot read at startup (``read_motor_parameters``) often finds
        the motor asleep and times out, leaving the range unknown for the
        whole session - every tilt command is then scaled with a guessed
        range. This is called right after the motor answered a position poll,
        i.e. while it is awake, and retries up to SLAT_ROOF_RANGE_READ_ATTEMPTS
        times. It is a no-op for other products, once the range is known, while
        a read is in flight, and after the retry budget is spent. Returns True
        when a read was queued. See issue #7.
        """
        if not has_slat_roof_param_layout(blind.product_type):
            return False
        if blind.min_angle is not None and blind.max_angle is not None:
            return False
        if blind.angle_range_pending:
            return False
        if blind.angle_range_attempts >= SLAT_ROOF_RANGE_READ_ATTEMPTS:
            return False
        blind.angle_range_attempts += 1
        blind.angle_range_pending = True
        attempt = blind.angle_range_attempts

        def on_complete(error, msg_sent, msg_rcv):
            blind.angle_range_pending = False
            data = b""
            if error != "timeout" and msg_rcv is not None:
                data = msg_rcv.get("params", {}).get("data", b"")
            if len(data) < 2:
                if attempt >= SLAT_ROOF_RANGE_READ_ATTEMPTS:
                    _LOGGER.warning(
                        "WmsStick: tilt range of %s still unreadable after %d "
                        "attempts, keeping the %s..%s fallback",
                        blind.snr_hex,
                        attempt,
                        *(self._angle_range(blind) or (None, None)),
                    )
                else:
                    _LOGGER.debug(
                        "WmsStick: tilt range read %d/%d for %s got no answer",
                        attempt,
                        SLAT_ROOF_RANGE_READ_ATTEMPTS,
                        blind.snr_hex,
                    )
                return
            self._adopt_slat_roof_angle_range(
                blind,
                product_angle_from_byte(data[0]),
                product_angle_from_byte(data[1]),
            )

        _LOGGER.debug(
            "WmsStick: reading tilt range of %s (attempt %d/%d)",
            blind.snr_hex,
            attempt,
            SLAT_ROOF_RANGE_READ_ATTEMPTS,
        )
        self.mb8_read(
            blind.snr_hex,
            block=MOTOR_PARAM_BLOCK,
            addr=ADDR_SLAT_ROOF_MIN_ANGLE,
            size=2,
            on_complete=on_complete,
        )
        return True

    @staticmethod
    def _angle_range(blind: "Blind") -> Optional[tuple[int, int]]:
        """Return the tilt range to scale this blind's angles with.

        The motor's own range once read, else the product's fallback (slat
        roofs: -45..+90), else ``None`` for the generic -75..+75 default.
        """
        if blind.min_angle is not None and blind.max_angle is not None:
            return (blind.min_angle, blind.max_angle)
        return default_angle_range(blind.product_type)

    def read_block81_info(
        self, blind_id, timeout: float = 3.0, retry: Optional[int] = None
    ) -> tuple:
        """Read firmware version and device type from Block 81 (read-only).

        Returns a ``(software_version, device_type_name)`` tuple.  Both values
        may be ``None`` if the read fails or the device does not support Block 81.

        Layout checked against real hardware logs: starting at ``SW_INFO_ADDR``
        (24), the software version is an 11-char Latin-1 string at offset 0
        and the device-type byte is at ``SW_INFO_DEVICE_TYPE_OFFSET`` (19).
        """
        blind = self._get_blind(blind_id)
        if not blind:
            return None, None

        data = self._mb8_read_sync(
            blind.snr_hex,
            block=SW_INFO_BLOCK,
            addr=SW_INFO_ADDR,
            size=SW_INFO_SIZE,
            timeout=timeout,
            retry=retry,
            frame_timeout=PROBE_FRAME_TIMEOUT if retry else None,
        )
        if not data:
            _LOGGER.info(
                "read_block81_info: no data for %s (block 81 may not be supported)",
                blind.snr_hex,
            )
            return None, None

        _LOGGER.info("Block81 raw for %s: %s", blind.snr_hex, data.hex())

        sw_ver: Optional[str] = None
        dev_type: Optional[str] = None
        try:
            raw = data[0:11]
            # WMS-compliant Latin-1 string: 0xFF/0x00 padding after the text.
            end = next((i for i, b in enumerate(raw) if b in (0x00, 0xFF)), len(raw))
            sw_ver = raw[:end].decode("latin-1").strip() or None
        except Exception:  # pylint: disable=broad-except
            sw_ver = data[0:11].hex() if len(data) >= 11 else None

        try:
            if len(data) > SW_INFO_DEVICE_TYPE_OFFSET:
                dev_type = f"0x{data[SW_INFO_DEVICE_TYPE_OFFSET]:02X}"
        except Exception:  # pylint: disable=broad-except
            pass

        _LOGGER.info(
            "read_block81_info %s: sw_ver=%s dev_type=%s",
            blind.snr_hex,
            sw_ver,
            dev_type,
        )
        return sw_ver, dev_type

    def probe_radio_mode(self, blind_id) -> tuple[Optional[str], Optional[str]]:
        """Find the key/transmission mode a device answers a block 81 read on.

        Returns ``(radio_mode, pan_id)``; ``(None, None)`` if nothing answered.
        On success the mode is stored on the blind. A hit on the broadcast PAN
        is reported but not usable for control: the stick is switched back to
        its own PAN before returning.
        """
        blind = self._get_blind(blind_id)
        if not blind:
            return None, None

        def answers(radio_mode: str) -> bool:
            blind.radio_mode = radio_mode
            # Several frames per mode: a device that duty-cycles its receiver
            # (issue #7's slat-roof motor misses most first frames) would
            # otherwise look silent on the one mode it does listen to.
            data = self._mb8_read_sync(
                blind.snr_hex,
                block=SW_INFO_BLOCK,
                addr=SW_INFO_ADDR,
                size=SW_INFO_SIZE,
                retry=PROBE_FRAME_RETRY,
                frame_timeout=PROBE_FRAME_TIMEOUT,
            )
            _LOGGER.info(
                "probe_radio_mode %s: R%s -> %s (%d frames, %.1f s each)",
                blind.snr_hex,
                radio_mode,
                "answer" if data else "no answer",
                PROBE_FRAME_RETRY + 1,
                PROBE_FRAME_TIMEOUT,
            )
            return bool(data)

        for radio_mode in PROBE_RADIO_MODES:
            if answers(radio_mode):
                return radio_mode, self.pan_id

        found = None
        self._switch_pan_sync(BROADCAST_PAN_ID)
        try:
            for radio_mode in BROADCAST_PAN_RADIO_MODES:
                if answers(radio_mode):
                    found = radio_mode
                    break
        finally:
            self._switch_pan_sync(self.pan_id)

        blind.radio_mode = DEFAULT_RADIO_MODE
        if found:
            _LOGGER.warning(
                "probe_radio_mode %s: answers only on broadcast PAN %s (R%s) - "
                "device has not joined network %s",
                blind.snr_hex,
                BROADCAST_PAN_ID,
                found,
                self.pan_id,
            )
            return found, BROADCAST_PAN_ID
        return None, None

    def _switch_pan_sync(self, pan_id: str, timeout: float = 3.0) -> None:
        """Point the stick at another PAN on the current channel; wait for ack."""
        done = threading.Event()
        msg = WmsMessage(
            "stickSwitchChannel", 0, {"channel": self.channel, "pan_id": pan_id}
        )
        msg.on_end = lambda *_: done.set()
        self._enqueue(msg)
        threading.Timer(DELAY_MSG_PROC, self._process_queue).start()
        if not self._wait_sent_msgs([msg], done, timeout):
            _LOGGER.warning("WmsStick: no ack for PAN switch to %s", pan_id)

    def _wait_sent_msgs(
        self, msgs: list, done: threading.Event, timeout: float
    ) -> bool:
        """Wait for ``done``; ``timeout`` counts from the first frame sent.

        A synchronous caller queues its frames behind whatever is waiting
        already - at startup a position poll for every device. Its answer
        window therefore only starts once the first of ``msgs`` has gone out;
        until then it waits up to ``SYNC_QUEUE_WAIT``. Frames still queued
        when the caller gives up are taken out of the queue, so they are not
        sent for nobody. Until now the window started at enqueue: a product
        info read waited 3.6 s for its turn, timed out 0.6 s before it was
        sent and dropped the answer that came 95 ms later - see issue #35.

        Returns True if ``done`` was set in time.
        """
        live = [m for m in msgs if m is not None]
        if not live:
            # Device unknown (callback already ran) or a stubbed sender.
            return done.wait(timeout)
        queue_deadline = time.monotonic() + SYNC_QUEUE_WAIT
        answer_deadline: Optional[float] = None
        while not done.wait(SYNC_WAIT_SLICE):
            now = time.monotonic()
            if answer_deadline is None and any(m.com_ts is not None for m in live):
                answer_deadline = now + timeout
            deadline = (
                answer_deadline if answer_deadline is not None else queue_deadline
            )
            if now >= deadline:
                with self._queue_lock:
                    self._msg_queue[:] = [
                        q for q in self._msg_queue if not any(q is m for m in live)
                    ]
                return done.is_set()
        return True

    def _mb8_read_sync(
        self,
        snr_hex,
        block: int,
        addr: int,
        size: int,
        timeout: float = 3.0,
        retry: Optional[int] = None,
        frame_timeout: Optional[float] = None,
    ) -> Optional[bytes]:
        """Synchronous MB8 block read - returns ``bytes`` on success, None on timeout.

        ``timeout`` counts from when the frame is sent, not from when it is
        queued (see ``_wait_sent_msgs``). ``retry``/``frame_timeout`` repeat
        the frame like a user command does (see ``mb8_read``); ``timeout`` is
        then stretched to cover every attempt, so a caller only has to size
        the per-frame window.
        """
        done = threading.Event()
        holder: dict = {"data": None, "error": None}

        def cb(error, msg_sent, msg_rcv):
            if error == "timeout" or msg_rcv is None:
                holder["error"] = error or "no-response"
            else:
                holder["data"] = msg_rcv["params"].get("data", b"")
            done.set()

        if retry is not None and retry > 0:
            per_frame = frame_timeout if frame_timeout is not None else DEFAULT_TIMEOUT
            timeout = max(timeout, (retry + 1) * (per_frame + DELAY_MSG_PROC) + 1.0)

        msg = self.mb8_read(
            snr_hex,
            block=block,
            addr=addr,
            size=size,
            on_complete=cb,
            retry=retry,
            timeout=frame_timeout,
        )
        if not self._wait_sent_msgs([msg], done, timeout):
            _LOGGER.warning(
                "mb8_read_sync: timeout block=%d addr=%d size=%d", block, addr, size
            )
            return None
        return holder["data"]

    def _mb8_write_sync(
        self, snr_hex, block: int, addr: int, data: bytes, timeout: float = 3.0
    ) -> bool:
        """Synchronous MB8 write - returns True on ack, False on timeout."""
        done = threading.Event()
        holder: dict = {"ack": False, "echo": None}

        def cb(error, msg_sent, msg_rcv):
            if error != "timeout" and msg_rcv is not None:
                holder["ack"] = True
                holder["echo"] = msg_rcv["params"].get("data")
            done.set()

        msg = self.mb8_write(snr_hex, block=block, addr=addr, data=data, on_complete=cb)
        if not self._wait_sent_msgs([msg], done, timeout):
            _LOGGER.warning(
                "mb8_write_sync: timeout block=%d addr=%d len=%d",
                block,
                addr,
                len(data),
            )
            return False
        return holder["ack"]

    def _read_full_block_38(self, snr_hex, timeout: float = 5.0) -> Optional[bytes]:
        """Read all 496 bytes of block 38 via a sequence of MB8 reads.

        Uses 32-byte read chunks (`0x20`) - the largest read size that works
        reliably. Larger reads in our earlier attempts failed on the user's
        device firmware, so we stay conservative.

        Each read is retried up to 3 times on timeout. The full 496-byte read
        therefore takes ~5s under good conditions, up to ~30s if many retries.

        Returns the concatenated buffer or None if any read failed permanently.
        """
        full = self._read_block(
            snr_hex, MOTOR_PARAM_BLOCK, 0, BLOCK_38_SIZE, timeout=timeout
        )
        if full is None:
            return None
        _LOGGER.info(
            "_read_full_block_38: read %d bytes from %s (first 16: %s)",
            len(full),
            snr_hex,
            full[:16].hex(),
        )
        return full

    def _read_block(
        self, snr_hex, block: int, start: int, size: int, timeout: float = 5.0
    ) -> Optional[bytes]:
        """Read ``size`` bytes of ``block`` from ``start`` in 32-byte chunks.

        Each chunk is tried up to 3 times. Returns None if any chunk fails.
        """
        chunk_size = 32
        max_retries_per_chunk = 3
        parts: list[bytes] = []
        for offset in range(0, size, chunk_size):
            n = min(chunk_size, size - offset)
            data = None
            for attempt in range(max_retries_per_chunk):
                data = self._mb8_read_sync(
                    snr_hex,
                    block=block,
                    addr=start + offset,
                    size=n,
                    timeout=timeout,
                )
                if data is not None and len(data) >= n:
                    break
                _LOGGER.info(
                    "_read_block: block %d retry %d/%d at addr %d (got %s bytes)",
                    block,
                    attempt + 1,
                    max_retries_per_chunk,
                    start + offset,
                    None if data is None else len(data),
                )
            if data is None or len(data) < n:
                _LOGGER.warning(
                    "_read_block: GIVING UP on block %d at addr %d after %d attempts",
                    block,
                    start + offset,
                    max_retries_per_chunk,
                )
                return None
            parts.append(data[:n])
        return b"".join(parts)

    def write_motor_parameters(
        self,
        blind_id,
        params: MotorParameters,
        timeout: float = 30.0,
    ) -> MotorWriteResult:
        """Write changed firmware parameters and ask the device to apply them.

        The flow is:

          1. Read the full block-38 snapshot (496 bytes) from the device - used
             only to log the old values, skip no-op writes, and confirm the motor
             is reachable. The snapshot is NOT written back.
          2. Build the list of (addr, byte) changes for the user-requested fields
             (plus 0xFF for the fields in ``params.clear``).
          3. Stage the complete new block 38 (the snapshot with the changes
             applied) in the transfer block (block 8, shifted by 7), read the
             staged copy back and compare it, then ask the device to take
             over the range from the first to the last changed byte (see
             ``_take_over_via_transfer``). Because the whole block is staged,
             even a firmware that took the command as "take over everything"
             would only copy the current values plus the changes. If staging
             or take-over is not confirmed, each changed byte is written
             directly to block 38 instead: stored, but possibly only applied
             after the device has been without power (``STORED_ONLY``).
          4. Read back block 38 and compare ALL 496 bytes with the expected
             image. A requested byte that did not stick is a failure; any
             other byte that changed is logged with address and old/new value
             and reported (``SIDE_EFFECTS``). It is not written back: a direct
             write is only stored, so it would hide a change the device may
             still be running on - and the byte may have changed legitimately
             (e.g. the away status, set from a handheld in the meantime).

        Only fields where the corresponding attribute is not ``None`` (or that
        are listed in ``clear``) are changed.

        History: in May a version that staged a full snapshot and committed it
        corrupted unrelated bytes on a user's device - notably
        ``motorRotation`` (addr 475), which inverted a blind's direction - and
        it went unnoticed because the verify step only checked the requested
        addresses. The cause was never pinned down; most likely the commit
        ran on an incompletely staged block. Hence the staging read-back and
        the full-block comparison here. Until the take-over is confirmed on
        real hardware, treat it as expected rather than proven to apply the
        values without a power cycle.

        Returns a ``MotorWriteResult``; it is truthy for APPLIED and
        STORED_ONLY.
        """
        blind = self._get_blind(blind_id)
        if not blind:
            _LOGGER.warning(
                "WmsStick: write_motor_parameters: Cannot find blind '%s'", blind_id
            )
            return MotorWriteResult.FAILED

        if not has_standard_param_layout(blind.product_type):
            # Refuse rather than write: on these products the addresses below
            # belong to unrelated parameters, so a write would silently change
            # the wrong settings.
            _LOGGER.warning(
                "WmsStick: write_motor_parameters: refusing to write to %s, "
                "product type %s lays out block 38 differently",
                blind.snr_hex,
                blind.product_type,
            )
            return MotorWriteResult.FAILED

        # 1. Read current block-38 snapshot.
        _LOGGER.info(
            "write_motor_parameters: reading current block 38 from %s", blind.snr_hex
        )
        current = self._read_full_block_38(blind.snr_hex, timeout=timeout)
        if current is None:
            _LOGGER.warning(
                "write_motor_parameters: could not read block 38 from %s (motor asleep?)",
                blind.snr_hex,
            )
            return MotorWriteResult.FAILED

        # 2. Build the list of requested changes.
        patches: list[tuple[str, int, int]] = []
        if params.manual_position is not None:
            patches.append(
                (
                    "manual_position",
                    ADDR_MANUAL_POSITION,
                    manual_position_to_byte(params.manual_position),
                )
            )
        if params.manual_angle is not None:
            patches.append(
                (
                    "manual_angle",
                    ADDR_MANUAL_SLAT_ANGLE,
                    slat_angle_to_byte(params.manual_angle),
                )
            )
        if params.manual_dwell_time is not None:
            patches.append(
                (
                    "manual_dwell_time",
                    ADDR_MANUAL_DWELL_TIME,
                    int(params.manual_dwell_time) & 0xFF,
                )
            )
        if params.comfort_position is not None:
            patches.append(
                (
                    "comfort_position",
                    ADDR_COMFORT_POSITION,
                    manual_position_to_byte(params.comfort_position),
                )
            )
        if params.comfort_angle is not None:
            patches.append(
                (
                    "comfort_angle",
                    ADDR_COMFORT_SLAT_ANGLE,
                    slat_angle_to_byte(params.comfort_angle),
                )
            )
        if params.is_absent is not None:
            patches.append(
                ("is_absent", ADDR_COMMON_IS_ABSENT, 1 if params.is_absent else 0)
            )
        if params.comfort_auto_enabled is not None:
            patches.append(
                (
                    "comfort_auto_enabled",
                    ADDR_COMFORT_AUTO_ENABLED,
                    1 if params.comfort_auto_enabled else 0,
                )
            )
        if params.absent_position is not None:
            patches.append(
                (
                    "absent_position",
                    ADDR_ABSENT_POSITION,
                    manual_position_to_byte(params.absent_position),
                )
            )
        if params.absent_angle is not None:
            patches.append(
                (
                    "absent_angle",
                    ADDR_ABSENT_SLAT_ANGLE,
                    slat_angle_to_byte(params.absent_angle),
                )
            )
        if params.run_time_up is not None:
            patches.append(
                ("run_time_up", ADDR_RUN_TIME_UP, max(0, min(254, params.run_time_up)))
            )
        if params.run_time_down is not None:
            patches.append(
                (
                    "run_time_down",
                    ADDR_RUN_TIME_DOWN,
                    max(0, min(254, params.run_time_down)),
                )
            )
        if params.calibration_up is not None:
            patches.append(
                (
                    "calibration_up",
                    ADDR_CALIBRATION_UP,
                    max(0, min(254, params.calibration_up)),
                )
            )
        if params.calibration_down is not None:
            patches.append(
                (
                    "calibration_down",
                    ADDR_CALIBRATION_DOWN,
                    max(0, min(254, params.calibration_down)),
                )
            )
        if params.tilting_time is not None:
            patches.append(
                (
                    "tilting_time",
                    ADDR_TILTING_TIME,
                    tilting_time_to_byte(params.tilting_time),
                )
            )
        if params.min_angle is not None:
            patches.append(
                ("min_angle", ADDR_MIN_ANGLE, product_angle_to_byte(params.min_angle))
            )
        if params.max_angle is not None:
            patches.append(
                ("max_angle", ADDR_MAX_ANGLE, product_angle_to_byte(params.max_angle))
            )
        if params.tilting_steps is not None:
            patches.append(
                (
                    "tilting_steps",
                    ADDR_TILTING_STEPS,
                    max(0, min(254, params.tilting_steps)),
                )
            )
        if params.motor_rotation is not None:
            patches.append(
                (
                    "motor_rotation",
                    ADDR_MOTOR_ROTATION,
                    1 if params.motor_rotation else 0,
                )
            )
        # Fields reset to the device's "not set" state (issue #35).
        clear_addr = {
            "comfort_position": ADDR_COMFORT_POSITION,
            "comfort_angle": ADDR_COMFORT_SLAT_ANGLE,
            "absent_position": ADDR_ABSENT_POSITION,
            "absent_angle": ADDR_ABSENT_SLAT_ANGLE,
        }
        for label in sorted(params.clear & CLEARABLE_MOTOR_PARAMS):
            if getattr(params, label) is None:
                patches.append((label, clear_addr[label], 0xFF))
        # software_version and device_type_name are read-only – never patched.

        if not has_slat_params(blind.product_type, blind.is_with_blinds):
            # Placeholder bytes on a product without slats (issue #35).
            dropped = [p for p in patches if p[0] in SLAT_MOTOR_PARAMS]
            if dropped:
                _LOGGER.warning(
                    "write_motor_parameters: %s has no slats, not writing %s",
                    blind.snr_hex,
                    ", ".join(p[0] for p in dropped),
                )
                patches = [p for p in patches if p[0] not in SLAT_MOTOR_PARAMS]

        if not patches:
            _LOGGER.info(
                "write_motor_parameters: nothing requested for %s", blind.snr_hex
            )
            return MotorWriteResult.APPLIED

        # 3. Expected image of block 38 after the write.
        changed: dict[int, str] = {}
        expected = bytearray(current)
        for label, addr, new_byte in patches:
            old_byte = current[addr]
            if old_byte == new_byte:
                _LOGGER.info(
                    "  skip %s @addr=%d: already 0x%02X", label, addr, new_byte
                )
                continue
            _LOGGER.info(
                "  write %s @addr=%d: 0x%02X -> 0x%02X",
                label,
                addr,
                old_byte,
                new_byte,
            )
            expected[addr] = new_byte
            changed[addr] = label
        if not changed:
            _LOGGER.info(
                "write_motor_parameters: %s already has all requested values",
                blind.snr_hex,
            )
            return MotorWriteResult.APPLIED
        expected = bytes(expected)

        result = MotorWriteResult.APPLIED
        if not self._take_over_via_transfer(
            blind.snr_hex, expected, min(changed), max(changed)
        ):
            result = MotorWriteResult.STORED_ONLY
            _LOGGER.warning(
                "write_motor_parameters: %s did not take over block 38 [%d..%d] "
                "from the transfer block; writing the changed bytes directly "
                "instead (they may only take effect after the device has been "
                "without power)",
                blind.snr_hex,
                min(changed),
                max(changed),
            )
            for addr, label in sorted(changed.items()):
                if not self._write_block38_direct(blind.snr_hex, addr, expected[addr]):
                    _LOGGER.warning(
                        "write_motor_parameters: write of %s @addr=%d failed for %s",
                        label,
                        addr,
                        blind.snr_hex,
                    )
                    return MotorWriteResult.FAILED

        # 4. Verify: compare the whole block, not just the requested bytes.
        verify = self._read_full_block_38(blind.snr_hex, timeout=timeout)
        if verify is None:
            _LOGGER.warning(
                "write_motor_parameters: post-write read-back failed - cannot verify"
            )
            return MotorWriteResult.FAILED
        missing = [a for a in sorted(changed) if verify[a] != expected[a]]
        foreign = [
            a
            for a in range(BLOCK_38_SIZE)
            if a not in changed and verify[a] != current[a]
        ]
        if foreign:
            _LOGGER.error(
                "write_motor_parameters: %d byte(s) of block 38 on %s changed "
                "that were not part of the write (address: old -> new): %s. "
                "Nothing was written back; check the motor parameters (e.g. "
                "direction of rotation) and correct them in the dialog.",
                len(foreign),
                blind.snr_hex,
                ", ".join(
                    f"@{a}: 0x{current[a]:02X} -> 0x{verify[a]:02X}" for a in foreign
                ),
            )
        if missing:
            _LOGGER.warning(
                "write_motor_parameters: verify FAILED for %s: %s",
                blind.snr_hex,
                ", ".join(
                    f"{changed[a]}@{a}: expected 0x{expected[a]:02X} got 0x{verify[a]:02X}"
                    for a in missing
                ),
            )
            return MotorWriteResult.FAILED
        if foreign:
            return MotorWriteResult.SIDE_EFFECTS

        _LOGGER.info(
            "write_motor_parameters: verified OK for %s (%d byte(s), %s)",
            blind.snr_hex,
            len(changed),
            "taken over" if result is MotorWriteResult.APPLIED else "stored only",
        )
        return result

    def _write_block38_direct(self, snr_hex, addr: int, value: int) -> bool:
        """Write one byte straight into block 38 (stored, maybe not applied)."""
        for attempt in range(3):
            if self._mb8_write_sync(
                snr_hex,
                block=MOTOR_PARAM_BLOCK,
                addr=addr,
                data=bytes([0x01, value]),
                timeout=3.0,
            ):
                return True
            _LOGGER.info("  direct write @addr=%d: retry %d/3", addr, attempt + 1)
        return False

    def _take_over_via_transfer(
        self, snr_hex, image: bytes, start: int, end: int
    ) -> bool:
        """Stage ``image`` (all of block 38) in block 8, then take over [start..end].

        Block 8 mirrors block 38 shifted by TRANSFER_BLOCK_OFFSET; its address
        0 is the take-over command/status byte. The staged copy is read back
        and compared before anything is committed; on any difference no
        take-over is sent. Writing ``01 01 04 <start LE16> <end LE16>`` to
        address 0 asks the device to copy that block-38 range over; the
        status byte reads 0 once it has. Returns True only when staging
        verified and the take-over was confirmed.
        """
        for offset in range(0, len(image), TRANSFER_CHUNK_SIZE):
            chunk = image[offset : offset + TRANSFER_CHUNK_SIZE]
            if not self._mb8_write_retry(
                snr_hex,
                TRANSFER_BLOCK,
                offset + TRANSFER_BLOCK_OFFSET,
                bytes([len(chunk)]) + chunk,
            ):
                _LOGGER.info(
                    "  transfer: staging block 8 @%d failed",
                    offset + TRANSFER_BLOCK_OFFSET,
                )
                return False

        staged = self._read_block(
            snr_hex, TRANSFER_BLOCK, TRANSFER_BLOCK_OFFSET, len(image)
        )
        if staged != image:
            if staged is None:
                _LOGGER.info("  transfer: read-back of the staged block failed")
            else:
                diff = [a for a in range(len(image)) if staged[a] != image[a]]
                _LOGGER.warning(
                    "  transfer: staged copy differs at %d byte(s) (first: @%d "
                    "0x%02X instead of 0x%02X); not taking it over",
                    len(diff),
                    diff[0],
                    staged[diff[0]],
                    image[diff[0]],
                )
            return False

        command = bytes([0x01, 0x01, 0x04]) + start.to_bytes(2, "little")
        command += end.to_bytes(2, "little")
        if not self._mb8_write_retry(
            snr_hex, TRANSFER_BLOCK, 0, bytes([len(command)]) + command
        ):
            _LOGGER.info(
                "  transfer: take-over command for [%d..%d] failed", start, end
            )
            return False

        time.sleep(TRANSFER_TAKE_OVER_WAIT)
        for attempt in range(TRANSFER_VERIFY_TRIES):
            status = self._mb8_read_sync(
                snr_hex, block=TRANSFER_BLOCK, addr=0, size=1, timeout=3.0
            )
            if status is not None and len(status) >= 1 and status[0] == 0:
                _LOGGER.info(
                    "  transfer: block 38 [%d..%d] taken over by %s",
                    start,
                    end,
                    snr_hex,
                )
                return True
            _LOGGER.info(
                "  transfer: take-over of [%d..%d] not confirmed yet (status %s), "
                "check %d/%d",
                start,
                end,
                status.hex() if status else None,
                attempt + 1,
                TRANSFER_VERIFY_TRIES,
            )
            time.sleep(TRANSFER_VERIFY_INTERVAL)
        return False

    def _mb8_write_retry(self, snr_hex, block: int, addr: int, data: bytes) -> bool:
        """``_mb8_write_sync`` with up to three attempts."""
        for _ in range(3):
            if self._mb8_write_sync(
                snr_hex, block=block, addr=addr, data=data, timeout=3.0
            ):
                return True
        return False

    def read_product_info(
        self, blind_id, timeout: float = 3.0, retry: Optional[int] = None
    ) -> Optional[tuple[int, bool]]:
        """Read the motor's product type from Block 37 (productParameters).

        Reads 4 bytes from block 37 addr 12: productType, controlType,
        isWithBlinds, isWithRuntime. Returns ``(product_type, is_with_blinds)``
        on success, or ``None`` if the read times out / fails.

        On success the result is also stored on the matching ``Blind`` so
        downstream callers can read ``blind.product_type`` / ``blind.is_with_blinds``
        without another wire round-trip.

        The productType enum is in ``protocol.PRODUCT_TYPE_NAMES``.
        """
        blind = self._get_blind(blind_id)
        if not blind:
            _LOGGER.warning(
                "WmsStick: read_product_info: Cannot find blind '%s'", blind_id
            )
            return None

        data = self._mb8_read_sync(
            blind.snr_hex,
            block=PRODUCT_BLOCK,
            addr=PRODUCT_ADDR,
            size=4,
            timeout=timeout,
            retry=retry,
            frame_timeout=PROBE_FRAME_TIMEOUT if retry else None,
        )
        if data is None or len(data) < 3:
            _LOGGER.info(
                "WmsStick: read_product_info: no response from %s (motor asleep?)",
                blind.snr_hex,
            )
            return None

        product_type = data[0]
        # is_with_blinds: 0/1, 0xFF = unset
        with_blinds_byte = data[2]
        if with_blinds_byte == 0xFF:
            # Unset on this firmware: fall back to product-type-based default.
            is_with_blinds = product_type in PRODUCT_TYPES_WITH_TILT
        else:
            is_with_blinds = bool(with_blinds_byte)

        blind.product_type = product_type
        blind.product_type_str = product_type_name(product_type)
        blind.is_with_blinds = is_with_blinds
        _LOGGER.info(
            "WmsStick: read_product_info %s: type=%d (%s) tilt=%s",
            blind.snr_hex,
            product_type,
            blind.product_type_str,
            is_with_blinds,
        )
        return product_type, is_with_blinds

    def blind_wave(self, blind_id) -> None:
        """Send a wave (identify) request to a blind.

        Args:
            blind_id: snr, snr_hex, or name
        """
        blind = self._get_blind(blind_id)
        if not blind:
            _LOGGER.warning("WmsStick: blind_wave: Cannot find blind '%s'", blind_id)
            return

        msg = WmsMessage("waveRequest", blind.snr, {})
        self._enqueue(msg)

    def measure_connection_quality(
        self, blind_id, timeout: float = 4.0
    ) -> Optional[dict]:
        """Ask the stick to measure the radio link to one device (blocking).

        Sends ``{Q<snr>}``; the stick probes the device and answers with
        LQI/RSSI for both directions. Returns a dict with ``tx_lqi``,
        ``tx_rssi``, ``rx_lqi`` and ``rx_rssi`` (raw unsigned bytes as the
        stick reports them), or ``None`` when the device did not answer.

        Args:
            blind_id: snr, snr_hex, or name
            timeout: Overall wait including the command's own retries.
        """
        blind = self._get_blind(blind_id)
        if not blind:
            _LOGGER.warning(
                "WmsStick: measure_connection_quality: Cannot find blind '%s'",
                blind_id,
            )
            return None

        done = threading.Event()
        holder: dict = {"params": None}

        def cb(error, msg_sent, msg_rcv):
            if not error and msg_rcv is not None:
                holder["params"] = dict(msg_rcv["params"])
            done.set()

        msg = WmsMessage("connectionQuality", blind.snr, {})
        msg.on_end = cb
        self._enqueue(msg, priority=True)
        threading.Timer(DELAY_MSG_PROC, self._process_queue).start()
        if not done.wait(timeout):
            _LOGGER.warning(
                "WmsStick: connection quality for %s timed out", blind.snr_hex
            )
            return None
        _LOGGER.info(
            "WmsStick: connection quality %s: %s", blind.snr_hex, holder["params"]
        )
        return holder["params"]

    def set_pos_upd_interval(self, interval_sec: float) -> None:
        """Set the interval for automatic position polling.

        Args:
            interval_sec: Polling interval in seconds. Set to 0 to disable.
                          Minimum effective value is 5 seconds.
        """
        if self._pos_upd_timer:
            self._pos_upd_timer.cancel()
            self._pos_upd_timer = None
        self._pos_upd_interval = interval_sec

        if interval_sec >= 5.0:
            _LOGGER.info("WmsStick: Position update interval: %.0f s", interval_sec)
            self._schedule_pos_upd()
        else:
            _LOGGER.info("WmsStick: Position update interval: disabled")

    def set_watch_moving_interval(self, interval_sec: float) -> None:
        """Set the interval for watching moving blinds.

        Args:
            interval_sec: Interval in seconds. Set to 0 to disable.
                          Minimum effective value is 0.1 seconds.
        """
        if self._watch_moving_timer:
            self._watch_moving_timer.cancel()
            self._watch_moving_timer = None
        self._watch_moving_interval = interval_sec

        if interval_sec >= 0.1:
            _LOGGER.info("WmsStick: Watch moving interval: %.1f s", interval_sec)
            self._schedule_watch_moving()

    def get_blinds(self) -> List[Blind]:
        """Return list of all registered blinds."""
        return list(self._blinds.values())

    def get_blind(self, blind_id) -> Optional[Blind]:
        """Get a blind by snr, snr_hex, or name."""
        return self._get_blind(blind_id)

    def get_sensor(self) -> dict:
        """Return the last received sensor broadcast."""
        return dict(self._sensor)

    # -----------------------------------------------------------------------
    # Internal helpers
    # -----------------------------------------------------------------------

    @staticmethod
    def _rescale_angle(blind: Blind, params: dict) -> Optional[int]:
        """Re-scale a decoded position frame's angle to this motor's real range.

        ``decode_frame()`` has no knowledge of the motor's product type, so it
        scales ``angle_raw`` with the default (venetian-blind) -75..+75 range.
        Once the motor's real range is known (``blind.min_angle``/``max_angle``,
        read via ``_read_slat_roof_angle_range`` for slat roofs), re-derive the
        percentage from the raw byte with that range instead - see issue #7.

        Returns ``None`` unchanged (angle not available, e.g. blind raised).
        """
        angle = params.get("angle")
        if angle is None:
            return None
        angle_range = WmsStick._angle_range(blind)
        if angle_range is None:
            return angle
        angle_raw = params.get("angle_raw")
        if angle_raw is None:
            return angle
        min_angle, max_angle = angle_range
        return angle_hex_to_percent(
            format(angle_raw, "02X"),
            min_angle=min_angle,
            max_angle=max_angle,
        )

    def _get_blind(self, blind_id) -> Optional[Blind]:
        """Find a blind by snr (int), snr_hex (str), or name (str)."""
        if blind_id is None:
            return None
        for blind in self._blinds.values():
            if blind.snr == blind_id:
                return blind
            if blind.snr_hex == str(blind_id).upper().zfill(6):
                return blind
            if blind.name == blind_id:
                return blind
        return None

    def _position_for_tilt_only(self, blind: Blind) -> Optional[int]:
        """Resolve the position a tilt-only command has to name.

        A blindMoveToPos frame is one target state: position and angle
        together. "Turn the slats, stay where you are" therefore needs a
        position, and the choice matters:

        - No position axis (slat roof): none (0xFF on the wire). Such a
          motor rejects a frame that names a position - see issue #7.
        - A travel of our own is still under way: its target. The blind
          then finishes the travel and ends up with the new angle. Naming
          the last *polled* position instead would stop it there, and after
          a missed final poll it would even drive a blind that has arrived
          back to the position it was last seen at.
        - Otherwise: the last polled position.

        Known limit: if someone interrupts our travel with a wall switch or
        remote, the old target stays valid until the next poll reports the
        blind standing (a few seconds at most).
        """
        if has_slat_roof_param_layout(blind.product_type):
            return None
        if blind.move_target is not None:
            return blind.move_target
        if blind.pos_current.pos >= 0:
            return blind.pos_current.pos
        _LOGGER.warning(
            "WmsStick: tilt command for %s: position unknown, sending the "
            "angle alone and requesting a position update",
            blind.snr_hex,
        )
        self.blind_get_position(blind.snr_hex)
        return None

    @staticmethod
    def _clear_move_target(blind: Blind, poll_sent_ts: Optional[float]) -> None:
        """Forget the travel target once a poll shows the travel has ended.

        Only a poll that was *sent* after the travel was acknowledged
        counts: a poll that was already in flight when the command went out
        reports the blind standing because it had not set off yet.
        """
        if blind.move_target is None or blind.move_target_ack_ts is None:
            return
        if poll_sent_ts is not None and poll_sent_ts > blind.move_target_ack_ts:
            blind.move_target = None
            blind.move_target_ack_ts = None

    def _note_reply(self, blind: Blind) -> None:
        """Record that the device just answered a frame."""
        blind.last_reply_ts = time.monotonic()
        blind.poll_failures = 0
        blind.moving_expired = False
        if not blind.responding:
            blind.responding = True
            _LOGGER.warning("WmsStick: %s is answering again", blind.snr_hex)
            self._update_blind_pos(blind, blind.pos_current, force=True)

    def _note_poll_failure(self, blind: Blind) -> None:
        """Record a position poll that ended without an answer."""
        blind.poll_failures += 1
        if blind.responding and blind.poll_failures >= POLL_FAILURES_NOT_RESPONDING:
            blind.responding = False
            _LOGGER.warning(
                "WmsStick: %s has not answered %d position polls in a row",
                blind.snr_hex,
                blind.poll_failures,
            )
            self._update_blind_pos(blind, blind.pos_current, force=True)

    def _expire_moving(self, blind: Blind) -> bool:
        """Drop "moving" when the device has been silent for too long.

        "moving" is set when a move command is acknowledged and cleared by a
        position poll that reports the blind standing. If those polls go
        unanswered - radio silence, or a queue that is not being worked -
        nothing would ever clear it, and anything waiting for the blind to
        stop would wait forever. The check is purely time-based so that it
        also catches the second case. The travel target is deliberately
        kept: the blind may well still be travelling, we just cannot tell.

        If the travel is one of ours and was acknowledged, its target is
        reported as the position (``position_assumed``): the receiver drives
        the motor on its own once it has the command, so the target is a far
        better guess than the last position heard mid-travel ("open 32 %"
        for a blind that closed). The next answered poll replaces it. A
        travel started elsewhere (wall switch, remote) has no known target
        and keeps the last reported position.

        Returns True when the flag was dropped.
        """
        if not blind.pos_current.moving or blind.moving_expired:
            return False
        silent_for = time.monotonic() - blind.last_reply_ts
        if silent_for < MOVING_REPLY_TIMEOUT:
            return False
        blind.moving_expired = True
        with self._queue_lock:
            queue_len = len(self._msg_queue)
            current = self._current_msg
        in_flight = "none"
        if current is not None:
            age = time.time() - current.com_ts if current.com_ts else 0.0
            in_flight = f"{current.cmd} snr={current.snr} for {age:.1f} s"
        current_pos = blind.pos_current
        target = blind.move_target if blind.move_target_ack_ts is not None else None
        if target is not None:
            outcome = f"assuming it reached its target {target}"
        else:
            outcome = f"keeping its last reported position {current_pos.pos}"
        _LOGGER.warning(
            "WmsStick: %s still counted as moving but silent for %.0f s "
            "(%d unanswered polls, %d queued, in flight: %s) - no longer "
            "reporting it as moving, %s",
            blind.snr_hex,
            silent_for,
            blind.poll_failures,
            queue_len,
            in_flight,
            outcome,
        )
        blind.position_assumed = target is not None
        self._update_blind_pos(
            blind,
            BlindPosition(
                pos=current_pos.pos if target is None else target,
                ang=current_pos.ang,
                moving=False,
                valance_1=current_pos.valance_1,
                valance_2=current_pos.valance_2,
            ),
        )
        return True

    def _update_blind_pos(
        self, blind: Blind, new_pos: BlindPosition, force: bool = False
    ) -> None:
        """Update blind position and fire callback if changed (or forced).

        Args:
            blind: The blind to update.
            new_pos: The new position.
            force: If True, fire callback even if position is unchanged.
                   Used for the initial position read (pos_current starts at -1).

        An unchanged state is also reported once per STATE_REPORT_INTERVAL.
        """
        now = time.monotonic()
        if (
            force
            or not new_pos.equals(blind.pos_current)
            or now - blind.last_report_ts >= STATE_REPORT_INTERVAL
        ):
            blind.pos_current = new_pos
            blind.last_report_ts = now
            self.callback(
                None,
                {
                    "topic": "wms-vb-blind-position-update",
                    "payload": {
                        "snr": blind.snr,
                        "snr_hex": blind.snr_hex,
                        "name": blind.name,
                        "position": blind.pos_current.pos,
                        "angle": blind.pos_current.ang,
                        "moving": blind.pos_current.moving,
                        "valance_1": blind.pos_current.valance_1,
                        "valance_2": blind.pos_current.valance_2,
                        "responding": blind.responding,
                        "position_assumed": blind.position_assumed,
                    },
                },
            )

    def _enqueue(self, msg: WmsMessage, priority: bool = False) -> None:
        """Add a message to the command queue."""
        blind = self._blinds.get(msg.snr)
        if blind is not None:
            msg.apply_radio_mode(blind.radio_mode)
        if priority:
            msg.priority = True
        with self._queue_lock:
            if priority:
                self._msg_queue.insert(0, msg)
            else:
                self._msg_queue.append(msg)
        _LOGGER.debug("WmsStick: Enqueued %s snr=%s", msg.cmd, msg.snr)

    def _remove_queued_msgs(self, cmd: str = None, snr_hex: str = None) -> int:
        """Remove messages from the queue matching cmd and/or snr_hex."""
        removed = 0
        with self._queue_lock:
            i = 0
            while i < len(self._msg_queue):
                m = self._msg_queue[i]
                cmd_match = (cmd is None) or (m.cmd == cmd)
                snr_match = (
                    (snr_hex is None) or (m.snr == snr_hex) or (snr_hex == "000000")
                )
                if cmd_match and snr_match:
                    self._msg_queue.pop(i)
                    removed += 1
                else:
                    i += 1
        return removed

    def _supersede_current_msg(self, cmd: str, snr_hex: str) -> bool:
        """Mark the in-flight message as superseded if it matches cmd/snr.

        ``_remove_queued_msgs`` only reaches messages still waiting in the
        queue. A command that has already been sent and is waiting for its
        reply (or retrying after a timeout) lives in ``_current_msg`` instead,
        and until now a newer command for the same device could not touch it:
        it kept retrying and, worse, each retry was appended to the *end* of
        the queue, i.e. behind the newer command. The motor then received the
        old target after the new one - the "executes the stuff later" and
        "intermediate stop before continuing" of issue #7. Returns True when
        a message was marked.
        """
        with self._queue_lock:
            msg = self._current_msg
            if msg is None or msg.superseded or msg.cmd != cmd or msg.snr != snr_hex:
                return False
            msg.superseded = True
        _LOGGER.debug(
            "WmsStick: in-flight %s snr=%s superseded by a newer command",
            msg.cmd,
            msg.snr,
        )
        return True

    def _has_queued_msg(self, cmd: str, snr_hex: str = None) -> bool:
        """Check if a message with the given cmd and optional snr_hex is pending.

        Pending means waiting in the queue or in flight (sent, reply or
        timeout outstanding). Counting only the queue let the pollers add a
        second poll for a device while the first was still on the air.

        Args:
            cmd: Command type to check (e.g., "blindGetPos")
            snr_hex: Optional SNR hex to match. If None, matches any SNR.

        Returns:
            True if a matching message is queued or in flight.
        """
        with self._queue_lock:
            pending = list(self._msg_queue)
            if self._current_msg is not None:
                pending.append(self._current_msg)
            for msg in pending:
                if msg.cmd == cmd:
                    if snr_hex is None or msg.snr == snr_hex:
                        return True
        return False

    def _init_wms_network(self, priority: bool = False) -> None:
        """Send initialization sequence to the WMS stick.

        ``priority`` puts the sequence at the front of the queue (in order),
        for a reconnect where other commands are already waiting.
        """
        _LOGGER.info("WmsStick: Initializing WMS network on %s", self.port_path)

        def on_init_complete(error, msg_sent, msg_rcv):
            if not error or error == "timeout":
                self.status = "ready"
                _LOGGER.info("WmsStick: Ready on %s", self.port_path)
                self.callback(
                    error if error else None,
                    {
                        "topic": "wms-vb-init-completion",
                        "payload": {"status": self.status},
                    },
                )
            else:
                _LOGGER.error("WmsStick: Init failed: %s", error)
                self.status = "error"

        init = [
            WmsMessage("stickGetName", 0, {}),
            WmsMessage("stickGetVersion", 0, {}),
            WmsMessage("stickSetKey", 0, {"key": self.key}),
            WmsMessage(
                "stickSwitchChannel",
                0,
                {"channel": self.channel, "pan_id": self.pan_id},
            ),
        ]
        init[-1].on_end = on_init_complete
        # priority inserts at the front, so go backwards to keep the order.
        for msg in reversed(init) if priority else init:
            self._enqueue(msg, priority=priority)

    def _finish_scanned_devices(self, auto_assign_blinds: bool) -> None:
        """Process scan results and fire callback."""
        devices = sorted(
            self._scanned_devices.values(),
            key=lambda d: d.get("device_type", "") + str(d.get("snr", 0)).zfill(10),
        )

        if auto_assign_blinds:
            self._blinds = {}
            for dev in devices:
                if dev.get("device_type", "") in SUPPORTED_DEVICE_TYPES:
                    self.blind_add(
                        dev["snr"],
                        f"{dev['device_type_str']} {dev['snr']} ({dev['snr_hex']})",
                    )
                    _LOGGER.info(
                        "WmsStick: Auto-added blind %s (%s)",
                        dev["snr"],
                        dev["snr_hex"],
                    )

        self._scan_in_progress = False
        self.callback(
            None,
            {"topic": "wms-vb-scanned-devices", "payload": {"devices": devices}},
        )

    def _schedule_pos_upd(self) -> None:
        """Schedule the next position update poll."""
        if self._stop_event.is_set():
            return
        if self._pos_upd_interval >= 5.0:
            # Execute immediately (matching JS behavior: doPosUpdInterval())
            for blind in list(self._blinds.values()):
                # Dedup guard: skip blinds whose blindGetPos is still pending.
                # Without this, a slow/unreachable motor (whose query takes up to
                # retries * timeout) lets the queue grow without bound, because a
                # new poll is enqueued every interval regardless of backlog. This
                # mirrors _schedule_watch_moving / the JS doWatchMovingBlinds guard.
                if not self._has_queued_msg("blindGetPos", blind.snr_hex):
                    self.blind_get_position(blind.snr_hex, retry=POS_POLL_RETRY)
            # Then schedule the next execution
            self._pos_upd_timer = threading.Timer(
                self._pos_upd_interval, self._schedule_pos_upd
            )
            self._pos_upd_timer.daemon = True
            self._pos_upd_timer.start()

    def _schedule_watch_moving(self) -> None:
        """Schedule the next watch-moving check."""
        if self._stop_event.is_set():
            return
        if self._watch_moving_interval >= 0.1:
            # Execute immediately (matching JS behavior: doWatchMovingBlinds())
            for blind in list(self._blinds.values()):
                if self._expire_moving(blind):
                    continue
                # Only query if moving AND not already queued (avoid duplicates)
                if blind.pos_current.moving and not self._has_queued_msg(
                    "blindGetPos", blind.snr_hex
                ):
                    self.blind_get_position(blind.snr_hex, retry=POS_POLL_RETRY)
            # Then schedule the next execution
            self._watch_moving_timer = threading.Timer(
                self._watch_moving_interval, self._schedule_watch_moving
            )
            self._watch_moving_timer.daemon = True
            self._watch_moving_timer.start()

    # -----------------------------------------------------------------------
    # Serial I/O
    # -----------------------------------------------------------------------

    def _open_serial(self) -> serial.Serial:
        """Open the configured port and return the serial object.

        ``port_path`` is either a device path (``/dev/ttyUSB0``, ``COM5``) or a
        pyserial URL such as ``socket://host:port`` for a stick exposed over
        the network via ser2net.  The write timeout keeps a stalled network
        peer from blocking the queue thread forever.

        Raises serial.SerialException on failure.
        """
        port = serial.serial_for_url(
            self.port_path,
            baudrate=125000,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.1,
            write_timeout=1.0,
        )
        if str(self.port_path).startswith("socket://"):
            _enable_tcp_keepalive(port)
        return port

    def _send_frame(self, frame: str) -> bool:
        """Write a frame string to the serial port.

        Returns True when the frame was handed to the port.  A failed write
        (dropped ser2net link, stick unplugged) asks the reader thread to
        reconnect and returns False so the caller can keep the message.
        """
        if not (self._serial and self._serial.is_open):
            _LOGGER.error("WmsStick: Cannot send, port not open")
            return False
        _LOGGER.debug("WMS-SND: %s", frame)
        try:
            self._serial.write(frame.encode("ascii"))
        except serial.SerialException as exc:
            _LOGGER.warning(
                "WmsStick: Serial write failed, requesting reconnection: %s", exc
            )
            self._request_reconnect()
            return False
        return True

    def _request_reconnect(self) -> None:
        """Ask the reader thread to reopen the port (no-op while it already is)."""
        if not self._reconnecting and not self._stop_event.is_set():
            self._reconnect_event.set()

    def _reconnect_serial(self) -> bool:
        """Reopen the serial port, retrying until it works or the stick stops.

        Runs on the reader thread only. The delay between attempts grows from
        1 s to RECONNECT_DELAYS[-1] and stays there: a ser2net gateway that is
        restarted, or a stick that is re-plugged, can be gone for minutes, and
        giving up after a few seconds left the integration dead until it was
        reloaded (issue #25). After RECONNECT_REPORT_AFTER failed attempts the
        status becomes "error" and further failures are logged at debug level
        only.

        A re-plugged stick (or one behind a restarted gateway) has lost its
        network setup, so the init sequence is queued again, ahead of
        everything else, before the held-back commands resume.

        Returns True once reconnected, False only when the stick is stopped.
        """
        self._reconnecting = True
        self._reconnect_event.clear()
        attempt = 0
        try:
            while not self._stop_event.is_set():
                attempt += 1
                delay = RECONNECT_DELAYS[min(attempt, len(RECONNECT_DELAYS)) - 1]
                if attempt <= RECONNECT_REPORT_AFTER:
                    _LOGGER.info(
                        "WmsStick: Reconnection attempt %d for %s in %d s",
                        attempt,
                        self.port_path,
                        delay,
                    )

                if self._serial and self._serial.is_open:
                    try:
                        self._serial.close()
                    except Exception as exc:  # pylint: disable=broad-except
                        _LOGGER.debug(
                            "WmsStick: Error closing port during reconnect: %s", exc
                        )

                # Give the device / ser2net a moment; returns early on stop.
                if self._stop_event.wait(delay):
                    return False

                try:
                    self._serial = self._open_serial()
                except (serial.SerialException, OSError) as exc:
                    if attempt < RECONNECT_REPORT_AFTER:
                        _LOGGER.warning(
                            "WmsStick: Reconnection attempt %d failed: %s",
                            attempt,
                            exc,
                        )
                    elif attempt == RECONNECT_REPORT_AFTER:
                        _LOGGER.error(
                            "WmsStick: %s still unreachable after %d attempts "
                            "(%s); retrying every %d s",
                            self.port_path,
                            attempt,
                            exc,
                            RECONNECT_DELAYS[-1],
                        )
                        self.status = "error"
                    else:
                        _LOGGER.debug(
                            "WmsStick: Reconnection attempt %d failed: %s",
                            attempt,
                            exc,
                        )
                    continue
                except Exception:  # pylint: disable=broad-except
                    # Not a link problem but a bug: always log it in full,
                    # then keep trying like for any other failure.
                    _LOGGER.exception(
                        "WmsStick: Unexpected error on reconnection attempt %d",
                        attempt,
                    )
                    continue

                self._recv_buffer = ""
                # WARNING like the read error that started the reconnect, so
                # both ends of an outage show up at Home Assistant's default
                # log level.
                _LOGGER.warning(
                    "WmsStick: Reconnected to %s on attempt %d",
                    self.port_path,
                    attempt,
                )
                self._init_wms_network(priority=True)
                # Resume commands that were held back while the link was down
                threading.Timer(DELAY_MSG_PROC, self._process_queue).start()
                return True
            return False
        finally:
            self._reconnecting = False

    def _reader_loop(self) -> None:
        """Background thread: read from serial port and dispatch frames."""
        _LOGGER.debug("WmsStick: Reader thread started")
        while not self._stop_event.is_set():
            try:
                if self._reconnect_event.is_set():
                    # Another thread (a failed write) found the link dead
                    if not self._reconnect_serial():
                        break
                    continue
                if self._serial and self._serial.is_open:
                    data = self._serial.read(256)
                    if data:
                        text = data.decode("ascii", errors="replace")
                        self._recv_buffer += text
                        # Split on '}' delimiter
                        while "}" in self._recv_buffer:
                            idx = self._recv_buffer.index("}")
                            frame = self._recv_buffer[: idx + 1]
                            self._recv_buffer = self._recv_buffer[idx + 1 :]
                            if frame.startswith("{"):
                                self._on_frame_received(frame)
            except serial.SerialException as exc:
                if not self._stop_event.is_set():
                    # USB: "device reports readiness to read but returned no
                    # data"; socket://: "socket disconnected" / "read failed".
                    # Every read error means the link is gone, so try to
                    # reopen the port in all cases.
                    _LOGGER.warning(
                        "WmsStick: Serial read error, attempting reconnection: %s",
                        exc,
                    )
                    if not self._reconnect_serial():
                        break
            except Exception as exc:  # pylint: disable=broad-except
                if not self._stop_event.is_set():
                    _LOGGER.exception("WmsStick: Unexpected reader error: %s", exc)
        _LOGGER.debug("WmsStick: Reader thread stopped")

    def _on_frame_received(self, frame: str) -> None:
        """Process a received frame."""
        _LOGGER.debug("WMS-RCV: %s", frame)
        msg = decode_frame(frame)
        self._handle_received_msg(msg)

    def _handle_received_msg(self, msg: dict) -> None:
        """Handle a decoded received message."""
        msg_type = msg["msg_type"]
        snr = msg["snr"]
        params = msg["params"]

        # Check if this is the expected response for the current command.
        # Matching and taking the message out of the slot is one step under
        # the lock, so a timeout firing at the same moment cannot also claim
        # it; the timer and on_end are dealt with afterwards, lock released.
        with self._queue_lock:
            current = self._current_msg
            expect = current.stick_cmd.get("expect") if current is not None else None
            answered = bool(
                expect
                and expect["msg_type"] == msg_type
                and (expect["snr"] is None or expect["snr"] == snr)
            )
            if answered:
                self._current_msg = None
        if answered:
            _LOGGER.debug("WmsStick: Received expected response: %s", msg_type)
            if current.timer is not None:
                current.timer.cancel()
                current.timer = None

            if current.on_end:
                try:
                    current.on_end("", current, msg)
                except Exception as exc:  # pylint: disable=broad-except
                    _LOGGER.exception("WmsStick: on_end callback error: %s", exc)

            threading.Timer(
                current.delay_after + DELAY_MSG_PROC, self._process_queue
            ).start()
            return

        # Unsolicited messages
        if msg_type == "sensorBroadcast":
            self._sensor.update(
                {
                    "snr": msg["snr_num"],
                    "snr_hex": snr,
                    "temp_outdoor": params.get("temp_outdoor"),
                    "wind": params.get("wind"),
                    "photo1": params.get("photo1"),
                    "photo2": params.get("photo2"),
                    "photo3": params.get("photo3"),
                    "photo4": params.get("photo4"),
                    "dusk": params.get("dusk"),
                    "rain": params.get("rain"),
                    "precipitation": params.get("precipitation"),
                    "battery": params.get("battery"),
                }
            )
            _LOGGER.debug("WmsStick: Sensor: %s", self._sensor)
            self.callback(
                None,
                {
                    "topic": "wms-vb-rcv-sensor-broadcast",
                    "payload": {"sensor": dict(self._sensor)},
                },
            )

        elif msg_type == "scanResponse":
            dev_type = params.get("device_type", "00").upper()
            if snr not in self._scanned_devices:
                self._scanned_devices[snr] = {
                    "snr": msg["snr_num"],
                    "snr_hex": snr,
                    "device_type": dev_type,
                    "device_type_str": params.get("device_type_str", "<unknown>"),
                }
            _LOGGER.info(
                "WmsStick: Scanned device: %s Type %s %s",
                snr,
                dev_type,
                params.get("device_type_str", ""),
            )

        elif msg_type == "scanRequest":
            self.callback(
                None,
                {
                    "topic": "wms-vb-rcv-scan-request",
                    "payload": {"snr": msg["snr_num"]},
                },
            )
            resp = WmsMessage("scanResponse", snr, {"pan_id": self.pan_id})
            self._enqueue(resp)
            threading.Timer(DELAY_MSG_PROC, self._process_queue).start()

        elif msg_type == "switchChannelRequest":
            _LOGGER.debug("WmsStick: switchChannelRequest: %s", params)
            sw = WmsMessage(
                "stickSwitchChannel",
                snr,
                {
                    "channel": params.get("channel", self.channel),
                    "pan_id": params.get("pan_id", self.pan_id),
                },
            )
            self._enqueue(sw)
            threading.Timer(DELAY_MSG_PROC, self._process_queue).start()

        elif msg_type == "joinNetworkRequest":
            _LOGGER.info("WmsStick: joinNetworkRequest: %s", params)
            self.callback(
                None,
                {
                    "topic": "wms-vb-network-params",
                    "payload": {
                        "pan_id": params.get("pan_id"),
                        "network_key": params.get("network_key"),
                        "channel": params.get("channel"),
                    },
                },
            )
            ack = WmsMessage("ack", "000000", {})
            self._enqueue(ack)
            threading.Timer(DELAY_MSG_PROC, self._process_queue).start()

        elif msg_type == "waveRequest":
            self.callback(
                None,
                {
                    "topic": "wms-vb-rcv-wave-request",
                    "payload": {"snr": msg["snr_num"]},
                },
            )
            ack = WmsMessage("ack", "000000", {})
            self._enqueue(ack)
            threading.Timer(DELAY_MSG_PROC, self._process_queue).start()

        elif msg_type not in ("ack", "fwd"):
            _LOGGER.debug(
                "WmsStick: Unexpected message: %s snr=%s (waiting for: %s)",
                msg_type,
                snr,
                expect["msg_type"] if expect else "none",
            )

    # -----------------------------------------------------------------------
    # Queue processing
    # -----------------------------------------------------------------------

    def _queue_loop(self) -> None:
        """Background thread: kick off queue processing."""
        _LOGGER.debug("WmsStick: Queue thread started")
        # Wait for serial port to be ready
        time.sleep(0.1)
        self._process_queue()
        # The queue is driven by callbacks and timers after this point
        # Keep thread alive to handle any edge cases
        while not self._stop_event.is_set():
            time.sleep(1.0)
        _LOGGER.debug("WmsStick: Queue thread stopped")

    def _process_queue(self) -> None:
        """Process the next message in the queue if not busy."""
        if self._stop_event.is_set():
            return

        if self._reconnecting or self._reconnect_event.is_set():
            # Port is being reopened; _reconnect_serial resumes the queue.
            return

        with self._queue_lock:
            if self._current_msg is not None:
                _LOGGER.debug(
                    "WmsStick: Queue busy, waiting for: %s",
                    self._current_msg.stick_cmd.get("expect", {}).get("msg_type", "?"),
                )
                return
            if not self._msg_queue:
                return
            msg = self._msg_queue.pop(0)
            self._current_msg = msg
            msg.com_ts = time.time()
            # The timer belongs to this message and is passed the message:
            # should it fire after the message has left the slot, it finds
            # that out and does nothing (see _on_timeout).
            timer = threading.Timer(msg.timeout, lambda: self._on_timeout(msg))
            timer.daemon = True
            msg.timer = timer

        frame = msg.stick_cmd.get("cmd", "")
        _LOGGER.debug(
            "WmsStick: Sending %s snr=%s frame=%s",
            msg.cmd,
            msg.snr,
            frame,
        )
        # Started before the frame goes out: a reply can arrive within
        # microseconds of the write, and it has to find a timer it can cancel.
        timer.start()

        if not self._send_frame(frame) and (
            self._reconnecting or self._reconnect_event.is_set()
        ):
            # Link is down but a reconnect is under way: keep the message at
            # the head of the queue; the reconnect restarts queue processing
            # once the port is back.  Without a reconnect (port gone for
            # good) the message runs into the normal timeout/retry path.
            timer.cancel()
            with self._queue_lock:
                if self._current_msg is msg:
                    self._current_msg = None
                    msg.timer = None
                    self._msg_queue.insert(0, msg)

    def _on_timeout(self, msg: Optional[WmsMessage] = None) -> None:
        """Handle the timeout of the message in flight.

        Args:
            msg: The message whose timer fired. A timer whose message is no
                longer in flight (it was answered in the meantime) is
                ignored. ``None`` means "whatever is in flight".
        """
        with self._queue_lock:
            current = self._current_msg
            if current is None or (msg is not None and current is not msg):
                return
            msg = current
            self._current_msg = None
            msg.timer = None
            retry_left = msg.retry
            retrying = not msg.superseded and msg.retry > 0
            if retrying:
                # Retry: decrement counter and re-enqueue. A priority message
                # (user command) keeps its place at the head of the queue; a
                # retry appended behind the background polls would only be
                # re-sent after every other device had been polled - see
                # issue #7.
                msg.retry -= 1
                self._enqueue(msg, priority=msg.priority)

        _LOGGER.info(
            "WmsStick: Timeout for %s snr=%s (retry=%d)",
            msg.cmd,
            msg.snr,
            retry_left,
        )

        if not retrying:
            # Out of retries, or superseded: a newer command for this device
            # is already queued, and retrying this one would deliver the
            # stale target after the new one.
            reason = "superseded" if msg.superseded else "timeout"
            if msg.superseded:
                _LOGGER.debug(
                    "WmsStick: dropping superseded %s snr=%s after timeout",
                    msg.cmd,
                    msg.snr,
                )
            if msg.on_end:
                try:
                    msg.on_end(reason, msg, None)
                except Exception as exc:  # pylint: disable=broad-except
                    _LOGGER.exception(
                        "WmsStick: on_end %s callback error: %s", reason, exc
                    )

        threading.Timer(DELAY_MSG_PROC, self._process_queue).start()
