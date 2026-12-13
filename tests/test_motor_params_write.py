"""Tests for the motor-parameter dialog and the reset write path (issue #35).

The form used to fill parameters the device has not set (0xFF) with
fallback values, so saving the dialog wrote them although the user never
touched them. ``diff_motor_parameters`` must leave empty fields alone in
every case, and reset a comfort/away field to "not set" only when it is
ticked in the reset list.
"""

import os
import sys
import types
import unittest
from unittest.mock import patch

sys.modules.setdefault("serial", types.SimpleNamespace(Serial=object))

sys.path.insert(
    0,
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "custom_components",
        "warema_wms",
    ),
)

from pywarema.protocol import (  # noqa: E402
    ADDR_ABSENT_POSITION,
    ADDR_COMFORT_POSITION,
    ADDR_COMFORT_SLAT_ANGLE,
    ADDR_RUN_TIME_DOWN,
    ADDR_RUN_TIME_UP,
    MOTOR_PARAM_FIELDS,
    MOTOR_PARAM_RESET_KEY,
    MotorParameters,
    diff_motor_parameters,
    suggested_motor_param_reset,
)
from pywarema.stick import BLOCK_38_SIZE, WmsStick  # noqa: E402

SCENES = frozenset(
    {"comfort_position", "comfort_angle", "absent_position", "absent_angle"}
)

SNR = 0xCA3B01


def _written(new: MotorParameters) -> dict:
    return {
        name: getattr(new, name)
        for name in MOTOR_PARAM_FIELDS
        if getattr(new, name) is not None
    }


class TestDiffMotorParameters(unittest.TestCase):
    """The form diff of issue #35."""

    def setUp(self):
        # The reporter's plug receiver: comfort and away scenes unset.
        self.cur = MotorParameters(
            run_time_up=60,
            run_time_down=60,
            calibration_up=3,
            calibration_down=1,
            comfort_auto_enabled=True,
            motor_rotation=False,
        )

    def submit(self, **changes):
        """What HA submits: every field the device has, plus the changes."""
        flat = {
            name: getattr(self.cur, name)
            for name in MOTOR_PARAM_FIELDS
            if getattr(self.cur, name) is not None
        }
        flat.update(changes)
        return {k: v for k, v in flat.items() if v is not None}

    def test_only_the_changed_run_times_are_written(self):
        new = diff_motor_parameters(
            self.cur, self.cur, self.submit(run_time_up=43, run_time_down=38)
        )
        self.assertEqual(_written(new), {"run_time_up": 43, "run_time_down": 38})
        self.assertEqual(new.clear, frozenset())

    def test_untouched_form_writes_nothing(self):
        new = diff_motor_parameters(self.cur, self.cur, self.submit())
        self.assertEqual(_written(new), {})
        self.assertEqual(new.clear, frozenset())

    def test_unset_boolean_shown_as_fallback_is_not_written(self):
        cur = MotorParameters(run_time_up=60)  # both booleans unset
        flat = {"run_time_up": 60, "comfort_auto_enabled": True, "motor_rotation": False}
        new = diff_motor_parameters(cur, cur, flat)
        self.assertEqual(_written(new), {})

    def test_unset_boolean_toggled_by_the_user_is_written(self):
        cur = MotorParameters(run_time_up=60)
        flat = {"run_time_up": 60, "comfort_auto_enabled": False, "motor_rotation": False}
        new = diff_motor_parameters(cur, cur, flat)
        self.assertEqual(_written(new), {"comfort_auto_enabled": False})

    def test_value_typed_into_an_unset_field_is_written(self):
        new = diff_motor_parameters(self.cur, self.cur, self.submit(comfort_position=40))
        self.assertEqual(_written(new), {"comfort_position": 40})

    def _hit_device(self):
        # A device already hit by #35: the four scene values were written.
        return MotorParameters(
            run_time_up=43,
            comfort_position=50,
            comfort_angle=0,
            absent_position=95,
            absent_angle=75,
        )

    def test_empty_fields_are_never_reset(self):
        # Even if the frontend drops the suggested values of a collapsed
        # section, saving must not touch the device.
        cur = self._hit_device()
        new = diff_motor_parameters(cur, cur, {"run_time_up": 43})
        self.assertEqual(_written(new), {})
        self.assertEqual(new.clear, frozenset())

    def test_ticked_scene_fields_are_reset(self):
        cur = self._hit_device()
        flat = {
            "run_time_up": 43,
            "comfort_position": 50,  # pre-filled value still in the field
            MOTOR_PARAM_RESET_KEY: sorted(SCENES),
        }
        new = diff_motor_parameters(cur, cur, flat)
        self.assertEqual(_written(new), {})
        self.assertEqual(new.clear, SCENES)

    def test_reset_of_an_unset_field_is_a_no_op(self):
        new = diff_motor_parameters(
            self.cur, self.cur, self.submit(**{MOTOR_PARAM_RESET_KEY: ["comfort_angle"]})
        )
        self.assertEqual(new.clear, frozenset())

    def test_reset_list_ignores_fields_that_are_not_clearable(self):
        new = diff_motor_parameters(
            self.cur, self.cur, self.submit(**{MOTOR_PARAM_RESET_KEY: ["run_time_up"]})
        )
        self.assertEqual(_written(new), {})
        self.assertEqual(new.clear, frozenset())

    def test_copy_writes_source_values_that_differ(self):
        source = MotorParameters(run_time_up=43, run_time_down=60, comfort_position=30)
        flat = {"run_time_up": 43, "run_time_down": 60, "comfort_position": 30,
                "comfort_auto_enabled": True, "motor_rotation": False}
        new = diff_motor_parameters(self.cur, source, flat)
        # comfort_auto_enabled: source unset -> fallback shown -> not written.
        self.assertEqual(_written(new), {"run_time_up": 43, "comfort_position": 30})

    def test_copy_does_not_reset_silently(self):
        # Source has the scenes unset, target has them: nothing is reset
        # unless the (pre-selected, visible) reset list comes back ticked.
        cur = self._hit_device()
        source = MotorParameters(run_time_up=43)
        new = diff_motor_parameters(cur, source, {"run_time_up": 43})
        self.assertEqual(new.clear, frozenset())


class TestSuggestedReset(unittest.TestCase):
    def test_copy_suggests_scenes_the_source_has_unset(self):
        cur = MotorParameters(comfort_position=50, absent_angle=75)
        source = MotorParameters(comfort_position=None, absent_angle=60)
        self.assertEqual(suggested_motor_param_reset(cur, source), ["comfort_position"])

    def test_no_suggestion_without_a_copy(self):
        cur = MotorParameters(comfort_position=50)
        self.assertEqual(suggested_motor_param_reset(cur, cur), [])
        self.assertEqual(suggested_motor_param_reset(None, cur), [])


class _FakeDevice:
    """Block 38 of one device, behind the MB8 helpers."""

    def __init__(self, block38: bytes):
        self.block38 = bytearray(block38)
        self.writes: list[tuple[int, int, bytes]] = []

    def read_full_block_38(self, _snr_hex, timeout=5.0):
        return bytes(self.block38)

    def mb8_write_sync(self, _snr_hex, block, addr, data, timeout=3.0):
        data = bytes(data)
        self.writes.append((block, addr, data))
        size, payload = data[0], data[1:]
        assert size == len(payload), "MB8 write must be length-prefixed"
        assert block == 38
        self.block38[addr : addr + size] = payload
        return True


class TestWriteMotorParameters(unittest.TestCase):
    """write_motor_parameters writes the ``clear`` fields as 0xFF (#35)."""

    def setUp(self):
        self.stick = WmsStick(
            port="/dev/null",
            channel=17,
            pan_id="ABCD",
            key="0123456789ABCDEF0123456789ABCDEF",
            callback=lambda *_: None,
            auto_open=False,
        )
        self.stick.blind_add(SNR, "Test plug receiver")
        block38 = bytearray(b"\xff" * BLOCK_38_SIZE)
        block38[ADDR_RUN_TIME_UP] = 0x3C
        block38[ADDR_RUN_TIME_DOWN] = 0x3C
        self.initial = bytes(block38)

    def run_write(self, device: _FakeDevice, params: MotorParameters) -> bool:
        with patch.object(
            self.stick, "_read_full_block_38", side_effect=device.read_full_block_38
        ), patch.object(
            self.stick, "_mb8_write_sync", side_effect=device.mb8_write_sync
        ), patch("pywarema.stick.time.sleep"):
            return self.stick.write_motor_parameters(SNR, params)

    def test_clear_resets_scene_fields_to_ff(self):
        block38 = bytearray(self.initial)
        block38[ADDR_COMFORT_POSITION] = 0x64
        block38[ADDR_COMFORT_SLAT_ANGLE] = 0x7F
        block38[ADDR_ABSENT_POSITION] = 0xBE
        device = _FakeDevice(bytes(block38))
        params = MotorParameters(
            clear=frozenset({"comfort_position", "comfort_angle", "absent_position"})
        )
        ok = self.run_write(device, params)

        self.assertTrue(ok)
        self.assertEqual(device.block38[ADDR_COMFORT_POSITION], 0xFF)
        self.assertEqual(device.block38[ADDR_COMFORT_SLAT_ANGLE], 0xFF)
        self.assertEqual(device.block38[ADDR_ABSENT_POSITION], 0xFF)

    def test_clear_ignores_fields_that_are_not_clearable(self):
        device = _FakeDevice(self.initial)
        ok = self.run_write(device, MotorParameters(clear=frozenset({"run_time_up"})))
        self.assertTrue(ok)
        self.assertEqual(device.writes, [])
        self.assertEqual(device.block38[ADDR_RUN_TIME_UP], 0x3C)


if __name__ == "__main__":
    unittest.main()
