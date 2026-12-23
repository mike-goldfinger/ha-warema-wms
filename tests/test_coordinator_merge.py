"""Tests for merging device states in the coordinator, and cover direction.

The stick reports each device's state from its own thread. The coordinator
used to build the complete new data dict right there - a copy of
``coordinator.data`` plus the reporting device - and only *schedule* it for
the event loop. When two devices reported before the loop had applied the
first, the second copy still contained the first device's old state and
overwrote the new one. Because the stick reports changes only, a blind that
had just reported "standing" could be thrown back to "moving" and stay there
until its next command.

Home Assistant is not installed in the test environment; the few names the
integration imports are stubbed. What is tested is the integration's own
logic: which data ends up in the coordinator, and when a cover entity drops
its commanded direction.
"""

import importlib
import os
import sys
import types
import unittest
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class _StubCoordinator:
    """Just enough of DataUpdateCoordinator for WaremaCoordinator."""

    def __class_getitem__(cls, _item):
        return cls

    def __init__(self, hass, _logger, name=None, **_kwargs):
        self.hass = hass
        self.name = name
        self.data = None
        self.applied = []

    def async_set_updated_data(self, data):
        self.data = data
        self.applied.append(data)

    def async_update_listeners(self):
        return None


class _Subscriptable:
    def __class_getitem__(cls, _item):
        return cls

    def __init__(self, *_args, **_kwargs):
        pass


class _Names:
    """Enum stand-in: any attribute resolves to its own name."""

    def __getattr__(self, name):
        return name


def _stub_modules() -> dict:
    def module(name, **attrs):
        mod = types.ModuleType(name)
        mod.__dict__.update(attrs)
        return mod

    names = types.SimpleNamespace
    cover_feature = names(
        OPEN=1,
        CLOSE=2,
        STOP=8,
        SET_POSITION=4,
        OPEN_TILT=16,
        CLOSE_TILT=32,
        SET_TILT_POSITION=128,
    )
    return {
        "serial": names(Serial=object, SerialException=Exception),
        "homeassistant": module("homeassistant"),
        "homeassistant.config_entries": module(
            "homeassistant.config_entries", ConfigEntry=object
        ),
        "homeassistant.const": module("homeassistant.const", Platform=_Names()),
        "homeassistant.core": module(
            "homeassistant.core", HomeAssistant=object, callback=lambda func: func
        ),
        "homeassistant.exceptions": module(
            "homeassistant.exceptions", ConfigEntryNotReady=Exception
        ),
        "homeassistant.helpers": module("homeassistant.helpers"),
        "homeassistant.helpers.dispatcher": module(
            "homeassistant.helpers.dispatcher", async_dispatcher_send=lambda *_: None
        ),
        "homeassistant.helpers.update_coordinator": module(
            "homeassistant.helpers.update_coordinator",
            DataUpdateCoordinator=_StubCoordinator,
            CoordinatorEntity=_Subscriptable,
        ),
        "homeassistant.helpers.entity": module(
            "homeassistant.helpers.entity", DeviceInfo=dict
        ),
        "homeassistant.helpers.entity_platform": module(
            "homeassistant.helpers.entity_platform", AddEntitiesCallback=object
        ),
        "homeassistant.components": module("homeassistant.components"),
        "homeassistant.components.cover": module(
            "homeassistant.components.cover",
            ATTR_POSITION="position",
            ATTR_TILT_POSITION="tilt_position",
            CoverDeviceClass=_Names(),
            CoverEntity=object,
            CoverEntityFeature=cover_feature,
        ),
    }


def _import_integration():
    """Import coordinator and cover with Home Assistant stubbed out."""
    stubs = _stub_modules()
    with mock.patch.dict(sys.modules, stubs), mock.patch.object(
        sys, "path", [ROOT] + sys.path
    ):
        for name in [m for m in sys.modules if m.startswith("custom_components")]:
            del sys.modules[name]
        coordinator = importlib.import_module(
            "custom_components.warema_wms.coordinator"
        )
        cover = importlib.import_module("custom_components.warema_wms.cover")
        loaded = [m for m in sys.modules if m.startswith("custom_components")]
    for name in loaded:
        sys.modules.pop(name, None)
    return coordinator, cover


coordinator_mod, cover_mod = _import_integration()

TOPIC = "wms-vb-blind-position-update"


class _FakeLoop:
    """Event loop stand-in: collects scheduled calls until told to run them."""

    def __init__(self):
        self.pending = []

    def call_soon_threadsafe(self, func, *args):
        self.pending.append((func, args))

    def run_pending(self):
        pending, self.pending = self.pending, []
        for func, args in pending:
            func(*args)


def _report(snr: int, position: int, moving: bool, **extra) -> dict:
    payload = {
        "snr": snr,
        "snr_hex": f"{snr:06X}",
        "position": position,
        "angle": 0,
        "moving": moving,
        "valance_1": None,
        "valance_2": None,
    }
    payload.update(extra)
    return {"topic": TOPIC, "payload": payload}


class CoordinatorMergeTest(unittest.TestCase):
    def setUp(self):
        self.loop = _FakeLoop()
        hass = types.SimpleNamespace(loop=self.loop)
        self.coordinator = coordinator_mod.WaremaCoordinator(hass, entry=object())

    def test_two_reports_before_the_loop_runs_are_both_kept(self):
        kitchen, bedroom = 1, 2
        self.coordinator._wms_callback(None, _report(kitchen, 100, moving=True))
        self.coordinator._wms_callback(None, _report(bedroom, 0, moving=False))
        self.loop.run_pending()

        # The kitchen blind reports "standing"; before the loop gets to it,
        # the bedroom blind reports a new position.
        self.coordinator._wms_callback(None, _report(kitchen, 100, moving=False))
        self.coordinator._wms_callback(None, _report(bedroom, 7, moving=True))
        self.loop.run_pending()

        data = self.coordinator.data
        self.assertFalse(data[kitchen].moving)
        self.assertEqual(data[bedroom].position, 7)
        self.assertTrue(data[bedroom].moving)

    def test_assumed_position_flag_reaches_the_state(self):
        self.coordinator._wms_callback(
            None, _report(1, 100, moving=False, position_assumed=True)
        )
        self.loop.run_pending()
        self.assertTrue(self.coordinator.data[1].position_assumed)

        self.coordinator._wms_callback(None, _report(1, 100, moving=False))
        self.loop.run_pending()
        self.assertFalse(self.coordinator.data[1].position_assumed)

    def test_nothing_is_merged_outside_the_event_loop(self):
        self.coordinator._wms_callback(None, _report(1, 50, moving=False))

        self.assertEqual(self.coordinator.data, {})
        self.assertEqual(len(self.loop.pending), 1)

    def test_each_report_is_applied_as_a_new_dict(self):
        self.coordinator._wms_callback(None, _report(1, 50, moving=False))
        self.coordinator._wms_callback(None, _report(2, 60, moving=False))
        self.loop.run_pending()

        first, second = self.coordinator.applied
        self.assertIsNot(first, second)
        self.assertEqual(set(first), {1})
        self.assertEqual(set(second), {1, 2})

    def test_responding_flag_reaches_the_state(self):
        self.coordinator._wms_callback(
            None, _report(1, 50, moving=False, responding=False)
        )
        self.coordinator._wms_callback(None, _report(2, 50, moving=False))
        self.loop.run_pending()

        self.assertFalse(self.coordinator.data[1].responding)
        self.assertTrue(self.coordinator.data[2].responding)

    def test_states_differing_only_in_responding_are_not_equal(self):
        state = coordinator_mod.BlindState
        answering = state(snr=1, snr_hex="000001", position=5, angle=0, moving=False)
        silent = state(
            snr=1,
            snr_hex="000001",
            position=5,
            angle=0,
            moving=False,
            responding=False,
        )
        self.assertNotEqual(answering, silent)


class DirectionTrackerTest(unittest.TestCase):
    """When does a cover drop its commanded direction (opening/closing)?"""

    def setUp(self):
        self.tracker = cover_mod._DirectionTracker()
        self.clock = mock.patch.object(cover_mod.time, "monotonic", self._now)
        self.now = 1000.0
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def _now(self):
        return self.now

    @staticmethod
    def _state(moving: bool):
        return types.SimpleNamespace(moving=moving)

    def test_update_before_the_motor_started_keeps_the_direction(self):
        # Another device reports between our command and its acknowledgement:
        # our own state still says "standing".
        self.tracker.commanded()
        self.now += 0.05
        self.assertFalse(self.tracker.travel_ended(self._state(moving=False)))

    def test_direction_ends_when_the_own_travel_ends(self):
        self.tracker.commanded()
        self.assertFalse(self.tracker.travel_ended(self._state(moving=True)))
        self.assertFalse(self.tracker.travel_ended(self._state(moving=True)))
        self.assertTrue(self.tracker.travel_ended(self._state(moving=False)))

    def test_direction_ends_if_the_motor_never_starts(self):
        self.tracker.commanded()
        self.now += cover_mod._DIRECTION_GRACE_SECONDS + 0.1
        self.assertTrue(self.tracker.travel_ended(self._state(moving=False)))

    def test_no_command_and_standing_means_nothing_to_keep(self):
        self.assertTrue(self.tracker.travel_ended(self._state(moving=False)))

    def test_unknown_state_changes_nothing(self):
        self.tracker.commanded()
        self.assertFalse(self.tracker.travel_ended(None))


if __name__ == "__main__":
    unittest.main()
