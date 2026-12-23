"""Sensor platform for Warema WMS integration.

Exposes per-blind sensors:
  - WMS Position  (0 = open, 100 = closed) in %
  - WMS Angle     (decoded value, same range as get_position.py output)
  - Motor SNR     (serial number as text)
"""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    PERCENTAGE,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    UnitOfSpeed,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import DeviceInfo, EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import (
    COVER_DEVICE_TYPES,
    CONF_DEVICES,
    DOMAIN,
    SENSOR_REMOVED_UNIQUE_ID_SUFFIXES,
    SIGNAL_NEW_SENSOR,
    SUPPORTED_DEVICE_TYPES,
    sensor_device_identifier,
    sensor_unique_id,
)
from .coordinator import WaremaCoordinator

_LOGGER = logging.getLogger(__name__)

# (key, friendly_name, unit, icon)
_SENSOR_DEFS = [
    ("position", "WMS Position", "%", "mdi:window-shutter"),
    ("angle", "WMS Angle", None, "mdi:angle-acute"),
]

# (attr, translation_key, icon) for read-only motor info sensors (Block 81,
# diagnostic).
_MOTOR_INFO_SENSOR_DEFS = [
    ("software_version", "software_version", "mdi:chip"),
    ("device_type_name", "device_type", "mdi:cog"),
]

# (attr, translation_key, icon) for the on-demand link measurement, filled by
# the "Measure connection quality" button. Raw values as the stick reports
# them; tx = stick -> device, rx = device -> stick.
_CONNECTION_QUALITY_SENSOR_DEFS = [
    ("tx_lqi", "connection_tx_lqi", "mdi:signal-cellular-2"),
    ("tx_rssi", "connection_tx_rssi", "mdi:signal"),
    ("rx_lqi", "connection_rx_lqi", "mdi:signal-cellular-2"),
    ("rx_rssi", "connection_rx_rssi", "mdi:signal"),
]

# (attr, translation_key, unit, device_class, icon) for sensor readings.
_WEATHER_SENSOR_DEFS = [
    (
        "temp_outdoor",
        "sensor_temperature",
        UnitOfTemperature.CELSIUS,
        SensorDeviceClass.TEMPERATURE,
        "mdi:thermometer",
    ),
    (
        "wind",
        "sensor_wind_speed",
        UnitOfSpeed.METERS_PER_SECOND,
        SensorDeviceClass.WIND_SPEED,
        "mdi:weather-windy",
    ),
    (
        "photo1",
        "sensor_brightness",
        None,
        None,
        "mdi:white-balance-sunny",
    ),
    (
        "dusk",
        "sensor_dusk",
        None,
        None,
        "mdi:weather-sunset",
    ),
    (
        "battery",
        "sensor_battery",
        PERCENTAGE,
        SensorDeviceClass.BATTERY,
        None,  # let HA pick the level-dependent battery icon
    ),
]


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Warema WMS sensor entities from a config entry."""
    coordinator: WaremaCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list = []

    for device in entry.data.get(CONF_DEVICES, []):
        device_type = device.get("device_type", "20")
        if device_type not in SUPPORTED_DEVICE_TYPES:
            continue

        snr = device.get("snr")
        snr_hex = device.get("snr_hex", "")
        device_type_str = device.get("device_type_str", "Blind")
        snr_int = int(snr) if not isinstance(snr, int) else snr

        # Product type diagnostic - created for every supported device, since
        # it is the field we need to identify what a device actually is.
        entities.append(
            WaremaProductTypeSensor(
                snr=snr_int,
                snr_hex=snr_hex,
                device_type=device_type,
                device_type_str=device_type_str,
                product_type=device.get("product_type"),
                entry_id=entry.entry_id,
            )
        )

        # Link measurement results - for every device the stick can address.
        for attr, translation_key, icon in _CONNECTION_QUALITY_SENSOR_DEFS:
            entities.append(
                WaremaConnectionQualitySensor(
                    coordinator=coordinator,
                    snr=snr_int,
                    snr_hex=snr_hex,
                    device_type_str=device_type_str,
                    attr=attr,
                    translation_key=translation_key,
                    icon=icon,
                )
            )

        # The remaining sensors describe a cover (position, angle, valances).
        if device_type not in COVER_DEVICE_TYPES:
            continue

        # Position and angle sensors
        for key, name, unit, icon in _SENSOR_DEFS:
            entities.append(
                WaremaWmsSensor(
                    coordinator=coordinator,
                    snr=snr_int,
                    snr_hex=snr_hex,
                    device_type_str=device_type_str,
                    entry_id=entry.entry_id,
                    key=key,
                    name=name,
                    unit=unit,
                    icon=icon,
                )
            )

        # Motor SNR sensor (static text sensor showing the device ID)
        entities.append(
            WaremaSnrSensor(
                snr=snr_int,
                snr_hex=snr_hex,
                device_type_str=device_type_str,
                entry_id=entry.entry_id,
            )
        )

        # Diagnostic sensors for firmware / hardware info (Block 81)
        for attr, translation_key, icon in _MOTOR_INFO_SENSOR_DEFS:
            entities.append(
                WaremaMotorInfoSensor(
                    coordinator=coordinator,
                    snr=snr_int,
                    snr_hex=snr_hex,
                    device_type_str=device_type_str,
                    entry_id=entry.entry_id,
                    attr=attr,
                    translation_key=translation_key,
                    icon=icon,
                )
            )

        # Valance position sensors (read-only diagnostic)
        for valance_num in (1, 2):
            entities.append(
                WaremaValanceSensor(
                    coordinator=coordinator,
                    snr=snr_int,
                    snr_hex=snr_hex,
                    device_type_str=device_type_str,
                    entry_id=entry.entry_id,
                    valance_num=valance_num,
                )
            )

    if entities:
        async_add_entities(entities)
        _LOGGER.info("Added %d Warema WMS sensor entities", len(entities))

    # Sensors are not part of CONF_DEVICES: they broadcast
    # unsolicited. Create their sensors dynamically the first time a station is
    # seen, and cover any station that already broadcast before this platform
    # finished setting up.
    added_stations: set[int] = set()

    @callback
    def _add_sensor(snr: int) -> None:
        if snr in added_stations:
            return
        added_stations.add(snr)
        # The combined "lux" brightness of earlier versions no longer exists;
        # drop its entity instead of leaving it behind as unavailable.
        registry = er.async_get(hass)
        for suffix in SENSOR_REMOVED_UNIQUE_ID_SUFFIXES:
            stale = registry.async_get_entity_id(
                "sensor", DOMAIN, f"{DOMAIN}_weather_{snr}_{suffix}"
            )
            if stale:
                registry.async_remove(stale)
        async_add_entities(
            WaremaWeatherSensor(coordinator, snr, entry.entry_id, *defn)
            for defn in _WEATHER_SENSOR_DEFS
        )

    for snr in coordinator.sensor_data:
        _add_sensor(snr)

    entry.async_on_unload(
        async_dispatcher_connect(
            hass,
            f"{SIGNAL_NEW_SENSOR}_{entry.entry_id}",
            _add_sensor,
        )
    )


class WaremaWmsSensor(
    CoordinatorEntity[WaremaCoordinator], SensorEntity, RestoreEntity
):
    """A numeric sensor that mirrors one field from the WMS position payload."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: WaremaCoordinator,
        snr: int,
        snr_hex: str,
        device_type_str: str,
        entry_id: str,
        key: str,
        name: str,
        unit: str | None,
        icon: str,
    ) -> None:
        super().__init__(coordinator, context=snr)
        self._snr = snr
        self._snr_hex = snr_hex
        self._device_type_str = device_type_str
        self._entry_id = entry_id
        self._key = key
        self._cached_value: int | None = None

        self._attr_name = name
        self._attr_native_unit_of_measurement = unit
        self._attr_icon = icon
        self._attr_unique_id = f"{DOMAIN}_{snr_hex}_{key}"

    async def async_added_to_hass(self) -> None:
        """Restore last known value after HA restart."""
        await super().async_added_to_hass()
        if (last_state := await self.async_get_last_state()) is not None:
            if last_state.state not in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                try:
                    self._cached_value = int(float(last_state.state))
                except (ValueError, TypeError):
                    pass

    @callback
    def _handle_coordinator_update(self) -> None:
        """Update cached value whenever coordinator delivers a valid reading."""
        state = self._get_blind_state()
        if state and state.position >= 0:
            self._cached_value = (
                state.position if self._key == "position" else state.angle
            )
        super()._handle_coordinator_update()

    def _get_blind_state(self):
        """Get the current blind state from coordinator data."""
        if not self.coordinator.data:
            return None
        return self.coordinator.data.get(self._snr)

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._snr_hex)},
            name=f"{self._device_type_str} {self._snr}",
            manufacturer="Warema",
            model=self._device_type_str,
        )

    @property
    def native_value(self) -> int | None:
        """Return live coordinator value, or last cached value if unavailable."""
        state = self._get_blind_state()
        if state and state.position >= 0:
            return state.position if self._key == "position" else state.angle
        if (
            self._key == "position"
            and state is not None
            and state.responding
            and state.position < 0
        ):
            # The receiver answers and says it does not know its position
            # (FFFF, e.g. after taking over new run times). Show "unknown"
            # like the cover entity instead of the last known value - see
            # issue #34. The angle sensor keeps its cached value: tilt-only
            # actuators never report a position at all.
            return None
        return self._cached_value


class WaremaSnrSensor(SensorEntity):
    """Text sensor that displays the motor SNR (serial number)."""

    _attr_has_entity_name = True

    def __init__(
        self,
        snr: int,
        snr_hex: str,
        device_type_str: str,
        entry_id: str,
    ) -> None:
        self._snr = snr
        self._snr_hex = snr_hex
        self._device_type_str = device_type_str
        self._entry_id = entry_id

        self._attr_name = "Motor SNR"
        self._attr_unique_id = f"{DOMAIN}_{snr_hex}_snr"
        self._attr_icon = "mdi:identifier"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._snr_hex)},
            name=f"{self._device_type_str} {self._snr}",
            manufacturer="Warema",
            model=self._device_type_str,
        )

    @property
    def native_value(self) -> str:
        """Return the SNR as a formatted string (dec and hex)."""
        return f"{self._snr} (hex: {self._snr_hex})"


class WaremaWeatherSensor(CoordinatorEntity[WaremaCoordinator], SensorEntity):
    """A numeric sensor mirroring one field of a WMS sensor broadcast."""

    _attr_has_entity_name = True
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: WaremaCoordinator,
        snr: int,
        entry_id: str,
        attr: str,
        translation_key: str,
        unit: str,
        device_class: SensorDeviceClass,
        icon: str | None,
    ) -> None:
        super().__init__(coordinator, context=snr)
        self._snr = snr
        self._entry_id = entry_id
        self._field = attr

        self._attr_translation_key = translation_key
        self._attr_native_unit_of_measurement = unit
        self._attr_device_class = device_class
        self._attr_icon = icon
        self._attr_unique_id = sensor_unique_id(snr, attr)
        if device_class is SensorDeviceClass.BATTERY:
            self._attr_entity_category = EntityCategory.DIAGNOSTIC

    def _get_state(self):
        return self.coordinator.sensor_data.get(self._snr)

    @property
    def device_info(self) -> DeviceInfo:
        state = self._get_state()
        snr_hex = state.snr_hex if state else ""
        return DeviceInfo(
            identifiers={sensor_device_identifier(self._snr)},
            name=f"Weather station {self._snr}",
            manufacturer="Warema",
            model="Weather station",
            serial_number=snr_hex or None,
        )

    @property
    def available(self) -> bool:
        # A field that decodes to None means the station has no such sensor
        # (0xFF on the wire). Show the entity as unavailable instead of a
        # bogus reading such as 92.5 °C (issue #17).
        state = self._get_state()
        return state is not None and getattr(state, self._field) is not None

    @property
    def native_value(self) -> float | int | None:
        state = self._get_state()
        if state is None:
            return None
        return getattr(state, self._field)


class WaremaMotorInfoSensor(CoordinatorEntity[WaremaCoordinator], SensorEntity):
    """Diagnostic sensor exposing a read-only firmware/hardware field (Block 81)."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: WaremaCoordinator,
        snr: int,
        snr_hex: str,
        device_type_str: str,
        entry_id: str,
        attr: str,
        translation_key: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator, context=snr)
        self._snr = snr
        self._snr_hex = snr_hex
        self._device_type_str = device_type_str
        self._entry_id = entry_id
        self._attr_key = attr

        self._attr_translation_key = translation_key
        self._attr_icon = icon
        self._attr_unique_id = f"{DOMAIN}_{snr_hex}_{attr}"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._snr_hex)},
            name=self._device_type_str,
            manufacturer="Warema",
        )

    @property
    def available(self) -> bool:
        return self._snr in self.coordinator.motor_params

    @property
    def native_value(self) -> str | None:
        params = self.coordinator.motor_params.get(self._snr)
        if params is None:
            return None
        return getattr(params, self._attr_key, None)


class WaremaConnectionQualitySensor(
    CoordinatorEntity[WaremaCoordinator], RestoreSensor
):
    """Diagnostic sensor for one value of the last link measurement.

    Unknown until the device's "Measure connection quality" button has been
    pressed once; keeps the last result afterwards, also across a restart of
    Home Assistant (the value and its ``measured_at`` are restored until the
    next measurement replaces them).
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: WaremaCoordinator,
        snr: int,
        snr_hex: str,
        device_type_str: str,
        attr: str,
        translation_key: str,
        icon: str,
    ) -> None:
        super().__init__(coordinator, context=snr)
        self._snr = snr
        self._snr_hex = snr_hex
        self._device_type_str = device_type_str
        self._field = attr
        self._attr_translation_key = translation_key
        self._attr_icon = icon
        self._attr_unique_id = f"{DOMAIN}_{snr_hex}_connection_{attr}"
        self._restored_value: int | None = None
        self._restored_measured_at: float | None = None

    async def async_added_to_hass(self) -> None:
        """Restore the last measurement after a restart."""
        await super().async_added_to_hass()
        last_data = await self.async_get_last_sensor_data()
        if last_data is not None and last_data.native_value is not None:
            try:
                self._restored_value = int(float(last_data.native_value))
            except (TypeError, ValueError):
                self._restored_value = None
        last_state = await self.async_get_last_state()
        if self._restored_value is not None and last_state is not None:
            measured_at = last_state.attributes.get("measured_at")
            if isinstance(measured_at, (int, float)):
                self._restored_measured_at = float(measured_at)

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._snr_hex)},
            name=self._device_type_str,
            manufacturer="Warema",
        )

    @property
    def native_value(self) -> int | None:
        result = self.coordinator.connection_quality.get(self._snr)
        if result is None:
            return self._restored_value
        return getattr(result, self._field)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        result = self.coordinator.connection_quality.get(self._snr)
        if result is not None:
            return {"measured_at": result.measured_at}
        if self._restored_measured_at is not None:
            return {"measured_at": self._restored_measured_at}
        return {}


class WaremaProductTypeSensor(SensorEntity):
    """Diagnostic sensor showing the product type reported by the device.

    The product type (Block 37) decides how the device is driven: whether it
    has a position axis, whether its louvres tilt, and which slat angle range
    applies. Exposing it makes that visible without reading the debug log.
    """

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "product_type"
    _attr_icon = "mdi:information-outline"
    _attr_should_poll = False

    def __init__(
        self,
        snr: int,
        snr_hex: str,
        device_type: str,
        device_type_str: str,
        product_type: int | None,
        entry_id: str,
    ) -> None:
        self._snr = snr
        self._snr_hex = snr_hex
        self._device_type = device_type
        self._device_type_str = device_type_str
        self._product_type = product_type
        self._entry_id = entry_id
        self._attr_unique_id = f"{DOMAIN}_{snr_hex}_product_type"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._snr_hex)},
            name=self._device_type_str,
            manufacturer="Warema",
        )

    @property
    def native_value(self) -> str:
        """Return e.g. '28 SlatRoofL70', or 'unknown' when not read yet."""
        from .pywarema.protocol import product_type_name

        if self._product_type is None:
            return "unknown"
        return f"{self._product_type} {product_type_name(self._product_type)}"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose the raw identifying fields for support requests."""
        return {
            "device_type": self._device_type,
            "device_type_str": self._device_type_str,
            "product_type": self._product_type,
            "snr": self._snr,
            "snr_hex": self._snr_hex,
        }


class WaremaValanceSensor(CoordinatorEntity[WaremaCoordinator], SensorEntity):
    """Diagnostic sensor exposing valance position (read-only, 0-100 %)."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: WaremaCoordinator,
        snr: int,
        snr_hex: str,
        device_type_str: str,
        entry_id: str,
        valance_num: int,
    ) -> None:
        super().__init__(coordinator, context=snr)
        self._snr = snr
        self._snr_hex = snr_hex
        self._device_type_str = device_type_str
        self._entry_id = entry_id
        self._valance_num = valance_num

        self._attr_name = f"Valance {valance_num}"
        self._attr_icon = "mdi:window-shade"
        self._attr_unique_id = f"{DOMAIN}_{snr_hex}_valance_{valance_num}"

    @property
    def device_info(self) -> DeviceInfo:
        return DeviceInfo(
            identifiers={(DOMAIN, self._snr_hex)},
            name=self._device_type_str,
            manufacturer="Warema",
        )

    @property
    def available(self) -> bool:
        # A product without this valance reports "not present" (0xFF on the
        # wire). Show the entity as unavailable instead of a permanent
        # "unknown".
        return super().available and self.native_value is not None

    @property
    def native_value(self) -> int | None:
        """Return valance position (0-100 %) or None if not present/available."""
        if not self.coordinator.data:
            return None
        state = self.coordinator.data.get(self._snr)
        if state is None:
            return None
        if self._valance_num == 1:
            return state.valance_1
        elif self._valance_num == 2:
            return state.valance_2
        return None
