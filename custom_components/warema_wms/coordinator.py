"""
Warema WMS coordinator.

Manages the WmsStick connection and provides position updates
to Home Assistant entities via DataUpdateCoordinator pattern.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import time
from dataclasses import dataclass
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator

from .const import (
    CONF_CHANNEL,
    CONF_DEVICES,
    CONF_NETWORK_KEY,
    CONF_PAN_ID,
    CONF_SERIAL_PORT,
    SUPPORTED_DEVICE_TYPES,
    DOMAIN,
    POS_UPDATE_INTERVAL,
    SIGNAL_NEW_SENSOR,
    TOPIC_BLIND_POSITION_UPDATE,
    TOPIC_INIT_COMPLETION,
    TOPIC_SCANNED_DEVICES,
    TOPIC_SENSOR_BROADCAST,
    WATCH_MOVING_INTERVAL,
)
from .pywarema.protocol import pos_hex_to_percent

_LOGGER = logging.getLogger(__name__)

# Pauses (seconds) before each pass of the motor parameter refresh. Later
# passes only ask the devices whose answer is still missing.
MOTOR_PARAM_REFRESH_DELAYS = (0, 30, 120, 600)


@dataclass(frozen=True)
class BlindState:
    """Immutable state of a blind at a point in time."""

    snr: int
    snr_hex: str
    position: int  # 0-100 (0=open, 100=closed), or -1=unknown
    angle: int  # -100 to +100
    moving: bool
    valance_1: int | None = None  # 0-100%, or None if not present
    valance_2: int | None = None  # 0-100%, or None if not present
    # False once the device has left a run of position polls unanswered; the
    # other fields then show the last state it reported.
    responding: bool = True
    # True while position is the target of our own travel, assumed after the
    # device went silent mid-travel; cleared by its next answer.
    position_assumed: bool = False

    def __eq__(self, other: Any) -> bool:
        """Compare two BlindState objects for equality."""
        if not isinstance(other, BlindState):
            return NotImplemented
        return (
            self.snr == other.snr
            and self.snr_hex == other.snr_hex
            and self.position == other.position
            and self.angle == other.angle
            and self.moving == other.moving
            and self.valance_1 == other.valance_1
            and self.valance_2 == other.valance_2
            and self.responding == other.responding
            and self.position_assumed == other.position_assumed
        )


@dataclass(frozen=True)
class ConnectionQuality:
    """Result of one stick-side radio link measurement to a device.

    Raw unsigned values exactly as the stick reports them; ``tx`` is the
    stick -> device direction, ``rx`` is device -> stick.
    """

    snr: int
    tx_lqi: int
    tx_rssi: int
    rx_lqi: int
    rx_rssi: int
    measured_at: float  # time.time()


@dataclass(frozen=True)
class SensorState:
    """Immutable snapshot of a sensor broadcast."""

    snr: int
    snr_hex: str
    # None = the station has no such sensor (0xFF on the wire).
    temp_outdoor: float | int | None  # degrees Celsius
    wind: float | int | None  # m/s
    photo1: float | int | None  # brightness channel 1 (raw/2)
    dusk: int | None  # dusk channel (raw*2)
    rain: bool | None
    battery: float | int | None  # percent


class WaremaCoordinator(DataUpdateCoordinator[dict[int, BlindState]]):
    """Manages the WMS Stick and coordinates data with HA entities.

    Runs the pywarema WmsStick in a background thread and bridges
    callbacks to the HA event loop via dispatcher signals.
    """

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            # No update_interval: WMS stick is push-based (has its own polling threads)
        )
        self.entry = entry
        self.stick = None
        self._init_event = asyncio.Event()
        self._scan_event = asyncio.Event()
        self._scanned_devices: list[dict] = []
        # Serializes async_scan_devices() and async_probe_device_by_serial():
        # both add/remove entries in the stick's blind registry, and a
        # broadcast rescan replaces that registry wholesale, so the two must
        # not run concurrently.
        self._discovery_lock = asyncio.Lock()
        # Initialize empty data dict (filled by _wms_callback)
        self.data: dict[int, BlindState] = {}
        # Latest sensor broadcast per sensor SNR (filled by _wms_callback).
        # Weather stations are not in CONF_DEVICES; their entities are created
        # dynamically on the first broadcast via SIGNAL_NEW_SENSOR.
        self.sensor_data: dict[int, SensorState] = {}
        # Motor parameters read from block 38 + block 81 on startup.
        self.motor_params: dict[int, Any] = {}  # snr_int -> MotorParameters
        # Last on-demand link measurement per device (see the
        # "Measure connection quality" button).
        self.connection_quality: dict[int, ConnectionQuality] = {}

    async def async_connect(self) -> None:
        """Connect to the WMS stick and wait for initialization.

        Raises:
            Exception: If connection or initialization fails.
        """
        from .pywarema.stick import WmsStick

        port = self.entry.data[CONF_SERIAL_PORT]
        channel = self.entry.data[CONF_CHANNEL]
        pan_id = self.entry.data[CONF_PAN_ID]
        key = self.entry.data[CONF_NETWORK_KEY]

        _LOGGER.info(
            "WaremaCoordinator: Connecting to %s ch=%s pan=%s",
            port,
            channel,
            pan_id,
        )

        self.stick = WmsStick(
            port=port,
            channel=channel,
            pan_id=pan_id,
            key=key,
            callback=self._wms_callback,
        )

        # Connect in executor (blocking serial I/O)
        await self.hass.async_add_executor_job(self.stick.connect)

        # Register all configured blinds with the stick BEFORE waiting for
        # init completion.  The working standalone script (test_move.py) calls
        # stick.blind_add() right after connect() and before any commands.
        devices = self.entry.data.get(CONF_DEVICES, [])
        for device in devices:
            snr = device.get("snr")
            device_type = device.get("device_type", "20")
            if device_type in SUPPORTED_DEVICE_TYPES and snr is not None:
                snr_int = int(snr) if not isinstance(snr, int) else snr
                name = device.get("device_type_str", "Blind") + f" {snr_int}"
                _LOGGER.info(
                    "WaremaCoordinator: Registering blind SNR=%d (%s)",
                    snr_int,
                    name,
                )
                blind = await self.hass.async_add_executor_job(
                    self.stick.blind_add, snr_int, name
                )
                # Replay product info from the config entry onto the Blind so
                # cover entities can read it without an extra wire round-trip.
                # If absent (config from old version), it will be filled in
                # lazily after init via _enrich_product_info().
                if blind is not None:
                    blind.radio_mode = device.get("radio_mode", blind.radio_mode)
                    pt = device.get("product_type")
                    if pt is not None:
                        blind.product_type = pt
                        blind.is_with_blinds = device.get("is_with_blinds")
                        blind.product_type_str = device.get("product_type_str")

        # Wait for initialization to complete (up to 30 seconds)
        try:
            await asyncio.wait_for(self._init_event.wait(), timeout=30.0)
        except asyncio.TimeoutError as exc:
            raise Exception("WMS stick initialization timed out") from exc

        _LOGGER.info("WaremaCoordinator: WMS stick ready")

        # Set up position polling
        self.stick.set_pos_upd_interval(POS_UPDATE_INTERVAL)
        self.stick.set_watch_moving_interval(WATCH_MOVING_INTERVAL)

        # Request initial position for all registered blinds
        _LOGGER.info("WaremaCoordinator: Requesting initial positions for all blinds")
        devices = self.entry.data.get(CONF_DEVICES, [])
        for device in devices:
            snr = device.get("snr")
            device_type = device.get("device_type", "20")
            if device_type in SUPPORTED_DEVICE_TYPES and snr is not None:
                snr_int = int(snr) if not isinstance(snr, int) else snr
                _LOGGER.debug(
                    "WaremaCoordinator: Requesting initial position for SNR=%d",
                    snr_int,
                )
                await self.hass.async_add_executor_job(
                    self.stick.blind_get_position, snr_int
                )

        # Inline product-info enrichment for blinds added via an older config
        # entry (no product_type in stored data). Runs only for blinds that
        # still lack info, so steady-state startup cost is zero. The result is
        # persisted back to entry.data so the lookup never repeats.
        await self._enrich_product_info()

        # Motor parameter reads are diagnostics, not a prerequisite for cover
        # setup. Each motor requires several serial requests, so waiting here
        # can delay setup for tens of seconds when a receiver is unreachable.
        # Run the refresh independently and notify the diagnostic entities once
        # it has data.
        self.hass.async_create_background_task(
            self.async_refresh_motor_params(),
            f"{DOMAIN} motor parameter refresh",
        )

    async def _enrich_product_info(self) -> None:
        """Fill in missing product_type / is_with_blinds for blinds.

        Issues a Block 37 read for every Blind missing product info, then
        persists the result back to ``entry.data["devices"]`` so the next
        startup sees it without another wire round-trip. Failures are logged
        at INFO and left as None so the cover entity falls back to
        device-type heuristics.
        """
        if not self.stick:
            return
        devices = list(self.entry.data.get(CONF_DEVICES, []))
        by_snr = {int(d["snr"]): d for d in devices if "snr" in d}
        changed = False

        for blind in self.stick.get_blinds():
            if blind.product_type is not None:
                continue
            try:
                info = await self.hass.async_add_executor_job(
                    self.stick.read_product_info, blind.snr
                )
            except Exception:  # pylint: disable=broad-except
                _LOGGER.debug(
                    "WaremaCoordinator: product info read failed for %s",
                    blind.snr_hex,
                    exc_info=True,
                )
                continue
            if info is None:
                continue
            product_type, is_with_blinds = info
            stored = by_snr.get(blind.snr)
            if stored is not None:
                stored["product_type"] = product_type
                stored["is_with_blinds"] = is_with_blinds
                stored["product_type_str"] = blind.product_type_str
                changed = True

        if changed:
            self.hass.config_entries.async_update_entry(
                self.entry,
                data={**self.entry.data, CONF_DEVICES: devices},
            )
            _LOGGER.info(
                "WaremaCoordinator: persisted product info for %d device(s)",
                sum(1 for d in devices if d.get("product_type") is not None),
            )

        self._log_device_inventory()

    def _log_device_inventory(self) -> None:
        """Log one identifying line per device.

        Written at INFO so it is available without enabling debug logging: it
        is the quickest way to tell what a device actually reports (product
        type, tilt capability, which platform it ends up on) when diagnosing a
        device that does not behave as expected.
        """
        if not self.stick:
            return
        from .pywarema.device_types import platform_for_device_type
        from .pywarema.protocol import product_type_name

        by_snr = {
            int(d["snr"]): d
            for d in self.entry.data.get(CONF_DEVICES, [])
            if d.get("snr") is not None
        }
        for blind in self.stick.get_blinds():
            stored = by_snr.get(blind.snr, {})
            device_type = stored.get("device_type", "")
            _LOGGER.info(
                "WMS device %s: device_type=%s (%s) product_type=%s (%s) "
                "is_with_blinds=%s platform=%s",
                blind.snr_hex,
                device_type or "?",
                stored.get("device_type_str", "?"),
                blind.product_type,
                product_type_name(blind.product_type),
                blind.is_with_blinds,
                platform_for_device_type(device_type) or "?",
            )

    async def async_refresh_motor_params(self) -> None:
        """Read motor parameters (block 38 + block 81) for all blinds.

        Runs in the background after the stick is connected.  Results are
        stored in ``self.motor_params`` and listeners are notified so that
        diagnostic sensor entities can populate their state.

        A device that does not answer (the radio is busy right after startup)
        is asked again in a later pass instead of staying unavailable until
        the next restart.  Failures are logged but do not abort startup.
        """
        for delay in MOTOR_PARAM_REFRESH_DELAYS:
            if delay:
                await asyncio.sleep(delay)
            if not self.stick:
                return
            pending = [
                blind
                for blind in self.stick.get_blinds()
                if self._motor_info_incomplete(blind.snr)
            ]
            if not pending:
                return
            for blind in pending:
                await self._refresh_motor_params_for(blind)
            self.async_update_listeners()

    def _motor_info_incomplete(self, snr: int) -> bool:
        """True while block 38 or the block 81 info of a device is missing."""
        params = self.motor_params.get(snr)
        return params is None or params.software_version is None

    async def _refresh_motor_params_for(self, blind) -> None:
        """Read whatever is still missing for one device."""
        params = self.motor_params.get(blind.snr)
        if params is None:
            try:
                params = await self.hass.async_add_executor_job(
                    self.stick.read_motor_parameters, blind.snr
                )
            except Exception:  # pylint: disable=broad-except
                _LOGGER.debug(
                    "WaremaCoordinator: read_motor_parameters failed for %s",
                    blind.snr_hex,
                    exc_info=True,
                )
                return
            if params is None:
                return
        try:
            sw_ver, dev_type = await self.hass.async_add_executor_job(
                self.stick.read_block81_info, blind.snr
            )
            params.software_version = sw_ver
            params.device_type_name = dev_type
        except Exception:  # pylint: disable=broad-except
            _LOGGER.debug(
                "WaremaCoordinator: read_block81_info failed for %s",
                blind.snr_hex,
                exc_info=True,
            )
        self.motor_params[blind.snr] = params

    async def async_disconnect(self) -> None:
        """Disconnect from the WMS stick."""
        if self.stick:
            await self.hass.async_add_executor_job(self.stick.disconnect)
            self.stick = None
            _LOGGER.info("WaremaCoordinator: Disconnected")

    async def async_scan_devices(self, auto_assign: bool = True) -> list[dict]:
        """Scan for WMS devices and return the list.

        Args:
            auto_assign: If True, automatically add found blinds to the stick.

        Returns:
            List of discovered device dicts.
        """
        if not self.stick:
            return []

        async with self._discovery_lock:
            self._scan_event.clear()
            self._scanned_devices = []

            await self.hass.async_add_executor_job(self.stick.scan_devices, auto_assign)

            # Wait for scan to complete (up to 10 seconds)
            try:
                await asyncio.wait_for(self._scan_event.wait(), timeout=10.0)
            except asyncio.TimeoutError:
                _LOGGER.warning("WaremaCoordinator: Device scan timed out")

            return self._scanned_devices

    async def async_probe_device_by_serial(self, snr: int) -> dict | None:
        """Identify a device by serial number without a broadcast scan.

        Some actuators never answer ``scanRequest`` on their own (observed on
        Warema Lamaxa slat-roof lighting, see issue #8): they were only ever
        paired to a handheld Wandsender and don't join the WMS network
        independently. Such a device is still reachable directly once its
        serial number is known (e.g. from WMS Studio Pro or its label), via
        the same unicast reads used for product-type / firmware diagnostics.

        Returns a scan-result-shaped dict (``snr``, ``snr_hex``, ``device_type``,
        ``device_type_str``, ``product_type``, ``is_with_blinds``) on success,
        or ``None`` if the device does not answer either read.

        The probe registers a temporary blind on the stick to perform the
        reads and removes it again before returning - the caller decides
        whether to actually add the device via the normal select_devices flow.
        """
        if not self.stick:
            return None

        # Lazy import, like WmsStick itself (pyserial is only needed at runtime).
        from .pywarema.stick import PROBE_FRAME_RETRY

        async with self._discovery_lock:
            # blind_add() returns the existing Blind instead of duplicating it
            # if this SNR is already registered (e.g. a device added earlier
            # in this session). Only remove it again in that case if we are
            # the ones who created it - never tear down a blind that was
            # already there.
            already_registered = any(b.snr == snr for b in self.stick.get_blinds())
            probe_name = f"probe-{snr}"
            blind = await self.hass.async_add_executor_job(
                self.stick.blind_add, snr, probe_name
            )
            try:
                radio_mode, pan_id = await self.hass.async_add_executor_job(
                    self.stick.probe_radio_mode, snr
                )
                if radio_mode is None or pan_id != self.stick.pan_id:
                    return None
                # The device answered the probe, but one that duty-cycles its
                # receiver may miss the very next frame again - repeat these
                # two reads like the probe did (see PROBE_FRAME_RETRY).
                sw_ver, dev_type_hex = await self.hass.async_add_executor_job(
                    functools.partial(
                        self.stick.read_block81_info, snr, retry=PROBE_FRAME_RETRY
                    )
                )
                if dev_type_hex is None:
                    return None
                device_type = dev_type_hex.removeprefix("0x").upper().zfill(2)

                product_info = await self.hass.async_add_executor_job(
                    functools.partial(
                        self.stick.read_product_info, snr, retry=PROBE_FRAME_RETRY
                    )
                )
                product_type, is_with_blinds = (
                    product_info if product_info is not None else (None, None)
                )

                from .pywarema.device_types import device_type_name
                from .pywarema.protocol import product_type_name

                return {
                    "snr": snr,
                    "snr_hex": blind.snr_hex,
                    "device_type": device_type,
                    "device_type_str": device_type_name(device_type),
                    "product_type": product_type,
                    "product_type_str": product_type_name(product_type),
                    "is_with_blinds": is_with_blinds,
                    "software_version": sw_ver,
                    "radio_mode": radio_mode,
                }
            finally:
                if not already_registered:
                    await self.hass.async_add_executor_job(self.stick.blind_remove, snr)

    def add_blind(self, snr: int, name: str) -> None:
        """Add a blind to the stick."""
        if self.stick:
            self.stick.blind_add(snr, name)

    def get_blinds(self) -> list:
        """Return list of registered blinds."""
        if self.stick:
            return self.stick.get_blinds()
        return []

    def set_position(self, snr: int, position: int | None, angle: int = 0) -> None:
        """Move a blind to the specified position.

        Args:
            snr: Integer serial number of the blind.
            position: 0-100 (0=open, 100=closed), or None to leave the
                position unchanged (tilt-only actuators, e.g. slat roofs,
                have no position axis and reject a frame that names one).
            angle: -100 to +100 (slat angle).
        """
        if self.stick:
            self.stick.blind_set_position(snr, position, angle)

    def stop(self, snr: int) -> None:
        """Stop a blind.

        Args:
            snr: Integer serial number of the blind.
        """
        if self.stick:
            self.stick.blind_stop(snr)

    def open_cover(self, snr: int) -> None:
        """Open a blind (position=0, angle=-100).

        Args:
            snr: Integer serial number of the blind.
        """
        if self.stick:
            self.stick.blind_set_position(snr, 0, -100)

    def close_cover(self, snr: int) -> None:
        """Close a blind (position=100, angle=100).

        Args:
            snr: Integer serial number of the blind.
        """
        if self.stick:
            self.stick.blind_set_position(snr, 100, 100)

    def set_valance(
        self,
        snr: int,
        position: int | None,
        valance_1: int | None = None,
        valance_2: int | None = None,
    ) -> None:
        """Move a valance, carrying the cover position it belongs to.

        One frame is a single target state covering every axis, so a valance
        command always states where the cover should be as well. Pass None
        to move the valance alone: the stick then names the position the
        cover is at, or is travelling to. The slat angle is masked (left
        untouched).

        Args:
            snr: Integer serial number of the blind.
            position: 0-100 WMS cover position sent alongside the valance,
                or None to leave the cover where it is (or is heading).
            valance_1: 0-100 valance position, or None to leave it alone.
            valance_2: second valance channel, same convention.
        """
        if self.stick:
            self.stick.blind_set_position(
                snr,
                position,
                None,
                valance_1=valance_1,
                valance_2=valance_2,
            )

    def set_light_level(self, snr: int, level: int) -> None:
        """Set the brightness of a dimming actuator.

        Args:
            snr: Integer serial number of the device.
            level: 0-100 (0 = off, 100 = full brightness).
        """
        if self.stick:
            self.stick.light_set_level(snr, level)

    def get_position(self, snr: int) -> None:
        """Request current position of a blind.

        Args:
            snr: Integer serial number of the blind.
        """
        if self.stick:
            self.stick.blind_get_position(snr)

    async def async_measure_connection_quality(
        self, snr: int
    ) -> ConnectionQuality | None:
        """Measure the radio link to one device and publish the result.

        Runs the blocking stick call in the executor. On success the result
        is stored in ``self.connection_quality`` and listeners are notified;
        on no answer the previous result is kept and ``None`` is returned.
        """
        if not self.stick:
            return None
        params = await self.hass.async_add_executor_job(
            self.stick.measure_connection_quality, snr
        )
        if not params:
            return None
        result = ConnectionQuality(
            snr=snr,
            tx_lqi=int(params.get("tx_lqi", 0)),
            tx_rssi=int(params.get("tx_rssi", 0)),
            rx_lqi=int(params.get("rx_lqi", 0)),
            rx_rssi=int(params.get("rx_rssi", 0)),
            measured_at=time.time(),
        )
        self.connection_quality = {**self.connection_quality, snr: result}
        self.async_update_listeners()
        return result

    def wave(self, snr: int) -> None:
        """Send a wave (identify) request so the blind briefly moves.

        Args:
            snr: Integer serial number of the blind.
        """
        if self.stick:
            self.stick.blind_wave(snr)

    # -----------------------------------------------------------------------
    # WMS callback (called from background thread)
    # -----------------------------------------------------------------------

    def _wms_callback(self, error: str | None, msg: dict | None) -> None:
        """Handle callbacks from the WMS stick.

        This is called from the background reader thread.
        We schedule HA event loop calls via call_soon_threadsafe.
        """
        if error and error != "timeout":
            _LOGGER.error("WMS callback error: %s", error)

        if not msg:
            return

        topic = msg.get("topic", "")
        payload = msg.get("payload", {})

        _LOGGER.debug("WMS callback: topic=%s payload=%s", topic, payload)

        if topic == TOPIC_INIT_COMPLETION:
            # Signal init complete
            self.hass.loop.call_soon_threadsafe(self._init_event.set)

        elif topic == TOPIC_BLIND_POSITION_UPDATE:
            # Update coordinator data with new blind state (thread-safe)
            snr = payload.get("snr")
            snr_hex = payload.get("snr_hex", "")
            position = payload.get("position", -1)
            angle = payload.get("angle", 0)
            moving = payload.get("moving", False)
            # Valance hex → percent; 0xFF = unset (None)
            valance_1_hex = payload.get("valance_1")
            valance_2_hex = payload.get("valance_2")
            valance_1 = (
                pos_hex_to_percent(valance_1_hex)
                if valance_1_hex and valance_1_hex != "FF"
                else None
            )
            valance_2 = (
                pos_hex_to_percent(valance_2_hex)
                if valance_2_hex and valance_2_hex != "FF"
                else None
            )

            state = BlindState(
                snr=snr,
                snr_hex=snr_hex,
                position=position,
                angle=angle,
                moving=moving,
                valance_1=valance_1,
                valance_2=valance_2,
                responding=payload.get("responding", True),
                position_assumed=payload.get("position_assumed", False),
            )

            # Hand over only this device's new state; merging it into
            # self.data happens on the event loop (_async_apply_blind_state).
            # Building the merged dict here, in the stick's thread, loses
            # updates: when two devices report before the loop has applied
            # the first, the second copy still holds the first device's old
            # state and overwrites the new one. The stick only reports
            # changes, so the stale state then stayed until the next command.
            #
            # NOTE: the target is a synchronous @callback and must run in
            # the event-loop thread (it ends in async_write_ha_state()), hence
            # call_soon_threadsafe and not run_coroutine_threadsafe.
            self.hass.loop.call_soon_threadsafe(self._async_apply_blind_state, state)

        elif topic == TOPIC_SCANNED_DEVICES:
            # Scan results are consumed via self._scanned_devices + the
            # _scan_event in async_scan_devices(); no dispatcher needed.
            self._scanned_devices = payload.get("devices", [])
            self.hass.loop.call_soon_threadsafe(self._scan_event.set)

        elif topic == TOPIC_SENSOR_BROADCAST:
            sensor = payload.get("sensor", {})
            snr = sensor.get("snr")
            if not snr:
                return
            state = SensorState(
                snr=snr,
                snr_hex=sensor.get("snr_hex", ""),
                temp_outdoor=sensor.get("temp_outdoor"),
                wind=sensor.get("wind"),
                photo1=sensor.get("photo1"),
                dusk=sensor.get("dusk"),
                rain=sensor.get("rain"),
                battery=sensor.get("battery"),
            )
            is_new = snr not in self.sensor_data
            self.sensor_data = {**self.sensor_data, snr: state}

            if is_new:
                # Tell the sensor/binary_sensor platforms to create entities for
                # this newly seen station.
                self.hass.loop.call_soon_threadsafe(
                    async_dispatcher_send,
                    self.hass,
                    f"{SIGNAL_NEW_SENSOR}_{self.entry.entry_id}",
                    snr,
                )
            # Refresh existing sensor entities with the new reading.
            self.hass.loop.call_soon_threadsafe(self.async_update_listeners)

        elif topic == "wms-vb-rcv-scan-request":
            _LOGGER.debug("WMS scan request from SNR %s", payload.get("snr"))

        elif topic == "wms-vb-rcv-wave-request":
            _LOGGER.debug("WMS wave request from SNR %s", payload.get("snr"))

    @callback
    def _async_apply_blind_state(self, state: BlindState) -> None:
        """Merge one device's new state into the coordinator data.

        Runs on the event loop, so reading self.data and replacing it cannot
        interleave with another update.
        """
        self.async_set_updated_data({**(self.data or {}), state.snr: state})
