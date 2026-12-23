"""The connection-quality sensors keep their last measurement across a restart.

Without a restore every link value was "unknown" after Home Assistant
restarted, until someone pressed "Measure connection quality" again, so a
history of the values had gaps and a fresh start said nothing about weak
links.

Home Assistant is not installed in the test environment; the names the
sensor platform imports are stubbed. What is tested is the sensor's own
logic: which value and which ``measured_at`` it shows.
"""

import asyncio
import importlib
import os
import sys
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _Subscriptable:
    def __class_getitem__(cls, _item):
        return cls

    def __init__(self, *_args, **_kwargs):
        pass


class _StubCoordinatorEntity(_Subscriptable):
    def __init__(self, coordinator, context=None):
        super().__init__()
        self.coordinator = coordinator


class _StubRestoreSensor:
    """RestoreSensor stand-in; the test sets what was saved before."""

    last_sensor_data = None
    last_state = None

    async def async_added_to_hass(self):
        return None

    async def async_get_last_sensor_data(self):
        return self.last_sensor_data

    async def async_get_last_state(self):
        return self.last_state


class _StubSensorEntity:
    pass


class _StubRestoreEntity:
    pass


class _Names:
    def __getattr__(self, name):
        return name


def _stub_modules() -> dict:
    def module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        return mod

    return {
        "serial": types.SimpleNamespace(Serial=object, SerialException=Exception),
        "homeassistant": module("homeassistant"),
        "homeassistant.config_entries": module(
            "homeassistant.config_entries", ConfigEntry=object
        ),
        "homeassistant.const": module(
            "homeassistant.const",
            PERCENTAGE="%",
            STATE_UNAVAILABLE="unavailable",
            STATE_UNKNOWN="unknown",
            UnitOfSpeed=_Names(),
            UnitOfTemperature=_Names(),
            Platform=_Names(),
        ),
        "homeassistant.core": module(
            "homeassistant.core", HomeAssistant=object, callback=lambda func: func
        ),
        "homeassistant.exceptions": module(
            "homeassistant.exceptions", ConfigEntryNotReady=Exception
        ),
        "homeassistant.helpers": module(
            "homeassistant.helpers", entity_registry=module("er")
        ),
        "homeassistant.helpers.dispatcher": module(
            "homeassistant.helpers.dispatcher",
            async_dispatcher_connect=lambda *_: None,
            async_dispatcher_send=lambda *_: None,
        ),
        "homeassistant.helpers.entity": module(
            "homeassistant.helpers.entity",
            DeviceInfo=dict,
            EntityCategory=_Names(),
        ),
        "homeassistant.helpers.entity_platform": module(
            "homeassistant.helpers.entity_platform", AddEntitiesCallback=object
        ),
        "homeassistant.helpers.restore_state": module(
            "homeassistant.helpers.restore_state", RestoreEntity=_StubRestoreEntity
        ),
        "homeassistant.helpers.update_coordinator": module(
            "homeassistant.helpers.update_coordinator",
            DataUpdateCoordinator=_Subscriptable,
            CoordinatorEntity=_StubCoordinatorEntity,
        ),
        "homeassistant.components": module("homeassistant.components"),
        "homeassistant.components.sensor": module(
            "homeassistant.components.sensor",
            RestoreSensor=_StubRestoreSensor,
            SensorDeviceClass=_Names(),
            SensorEntity=_StubSensorEntity,
            SensorStateClass=_Names(),
        ),
    }


def _import_integration():
    stubs = _stub_modules()
    with mock.patch.dict(sys.modules, stubs), mock.patch.object(
        sys, "path", [ROOT] + sys.path
    ):
        for name in [m for m in sys.modules if m.startswith("custom_components")]:
            del sys.modules[name]
        coordinator = importlib.import_module(
            "custom_components.warema_wms.coordinator"
        )
        sensor = importlib.import_module("custom_components.warema_wms.sensor")
        loaded = [m for m in sys.modules if m.startswith("custom_components")]
    for name in loaded:
        sys.modules.pop(name, None)
    return coordinator, sensor


coordinator_mod, sensor_mod = _import_integration()

SNR = 918386


class ConnectionQualityRestoreTest(unittest.TestCase):
    def setUp(self):
        self.coordinator = types.SimpleNamespace(connection_quality={})

    def _sensor(self, saved_value=None, saved_measured_at=None):
        sensor = sensor_mod.WaremaConnectionQualitySensor(
            self.coordinator,
            SNR,
            "72030E",
            "Actuator UP",
            "rx_rssi",
            "signal_strength_from_device",
            "mdi:signal",
        )
        if saved_value is not None:
            sensor.last_sensor_data = types.SimpleNamespace(native_value=saved_value)
            attributes = {}
            if saved_measured_at is not None:
                attributes["measured_at"] = saved_measured_at
            sensor.last_state = types.SimpleNamespace(
                state=str(saved_value), attributes=attributes
            )
        asyncio.run(sensor.async_added_to_hass())
        return sensor

    def _measure(self, rx_rssi: int, measured_at: float) -> None:
        self.coordinator.connection_quality = {
            SNR: coordinator_mod.ConnectionQuality(
                snr=SNR,
                tx_lqi=231,
                tx_rssi=83,
                rx_lqi=216,
                rx_rssi=rx_rssi,
                measured_at=measured_at,
            )
        }

    def test_saved_value_is_shown_after_a_restart(self):
        sensor = self._sensor(saved_value=57, saved_measured_at=1797000000.0)

        self.assertEqual(sensor.native_value, 57)
        self.assertEqual(sensor.extra_state_attributes, {"measured_at": 1797000000.0})

    def test_new_measurement_replaces_the_saved_value(self):
        sensor = self._sensor(saved_value=57, saved_measured_at=1797000000.0)
        self._measure(rx_rssi=140, measured_at=1797100000.0)

        self.assertEqual(sensor.native_value, 140)
        self.assertEqual(sensor.extra_state_attributes, {"measured_at": 1797100000.0})

    def test_never_measured_stays_unknown(self):
        sensor = self._sensor()

        self.assertIsNone(sensor.native_value)
        self.assertEqual(sensor.extra_state_attributes, {})

    def test_unusable_saved_value_is_ignored(self):
        sensor = self._sensor(saved_value="unknown", saved_measured_at=1.0)

        self.assertIsNone(sensor.native_value)
        self.assertEqual(sensor.extra_state_attributes, {})


if __name__ == "__main__":
    unittest.main()
