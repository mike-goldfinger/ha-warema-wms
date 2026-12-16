"""Tests for writing motor parameters (issues #35 and #34).

#34: a direct write to block 38 is stored but, as far as the report goes,
not applied. The new block is staged in the transfer block (block 8,
shifted by 7), read back, and the changed range is taken over; the whole
block is then compared, so a change to any other byte is caught.

#35:
the form used to fill parameters the device has not set (0xFF) with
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
    ADDR_ABSENT_SLAT_ANGLE,
    ADDR_COMFORT_POSITION,
    ADDR_COMFORT_SLAT_ANGLE,
    ADDR_RUN_TIME_DOWN,
    ADDR_RUN_TIME_UP,
    MOTOR_PARAM_FIELDS,
    SLAT_MOTOR_PARAMS,
    MOTOR_PARAM_RESET_KEY,
    MotorParameters,
    diff_motor_parameters,
    suggested_motor_param_reset,
)
from pywarema.stick import (  # noqa: E402
    BLOCK_38_SIZE,
    TRANSFER_BLOCK,
    TRANSFER_BLOCK_OFFSET,
    MotorWriteResult,
    WmsStick,
)

ADDR_MOTOR_ROTATION = 475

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
    """Block 38 and the transfer block of one device, behind the MB8 helpers.

    ``take_over``: "range" copies the requested range, "all" copies the whole
    staged block (a firmware that ignores the range), None never confirms.
    ``corrupt_staging``: addr in block 8 that does not keep what is written.
    ``flip_on_take_over``: block-38 addr that the device changes on its own.
    """

    def __init__(
        self,
        block38: bytes,
        take_over="range",
        corrupt_staging=None,
        flip_on_take_over=None,
    ):
        self.block38 = bytearray(block38)
        self.block8 = bytearray(b"\x00" * (BLOCK_38_SIZE + TRANSFER_BLOCK_OFFSET))
        self.block8[0] = 0x01
        self.take_over = take_over
        self.corrupt_staging = corrupt_staging
        self.flip_on_take_over = flip_on_take_over
        self.writes: list[tuple[int, int, bytes]] = []

    def read_full_block_38(self, _snr_hex, timeout=5.0):
        return bytes(self.block38)

    def mb8_write_sync(self, _snr_hex, block, addr, data, timeout=3.0):
        data = bytes(data)
        self.writes.append((block, addr, data))
        size, payload = data[0], data[1:]
        assert size == len(payload), "MB8 write must be length-prefixed"
        if block == 38:
            self.block38[addr : addr + size] = payload
            return True
        assert block == TRANSFER_BLOCK
        if addr == 0:
            self._command(payload)
            return True
        self.block8[addr : addr + size] = payload
        if self.corrupt_staging is not None and addr <= self.corrupt_staging < addr + size:
            self.block8[self.corrupt_staging] ^= 0x01
        return True

    def _command(self, payload):
        assert payload[:3] == b"\x01\x01\x04"
        if self.take_over is None:
            return
        off = TRANSFER_BLOCK_OFFSET
        if self.take_over == "all":
            start, end = 0, BLOCK_38_SIZE - 1
        else:
            start = int.from_bytes(payload[3:5], "little")
            end = int.from_bytes(payload[5:7], "little")
        self.block38[start : end + 1] = self.block8[start + off : end + off + 1]
        if self.flip_on_take_over is not None:
            self.block38[self.flip_on_take_over] ^= 0x01
        self.block8[0] = 0

    def mb8_read_sync(self, _snr_hex, block, addr, size, timeout=3.0, **_kw):
        if block == TRANSFER_BLOCK:
            return bytes(self.block8[addr : addr + size])
        return bytes(self.block38[addr : addr + size])

    def commands(self):
        return [w for w in self.writes if w[0] == TRANSFER_BLOCK and w[1] == 0]

    def direct(self):
        return [w for w in self.writes if w[0] == 38]


class TestWriteMotorParameters(unittest.TestCase):
    """write_motor_parameters: transfer block (#34), clear fields (#35)."""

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
        block38[ADDR_MOTOR_ROTATION] = 0x00
        self.initial = bytes(block38)

    def run_write(self, device: _FakeDevice, params: MotorParameters) -> bool:
        with patch.object(
            self.stick, "_read_full_block_38", side_effect=device.read_full_block_38
        ), patch.object(
            self.stick, "_mb8_write_sync", side_effect=device.mb8_write_sync
        ), patch.object(
            self.stick, "_mb8_read_sync", side_effect=device.mb8_read_sync
        ), patch("pywarema.stick.time.sleep"):
            return self.stick.write_motor_parameters(SNR, params)

    def changed_bytes(self, device):
        return [i for i in range(BLOCK_38_SIZE) if device.block38[i] != self.initial[i]]

    RUN_TIMES = MotorParameters(run_time_up=43, run_time_down=38)

    def test_run_times_go_through_the_transfer_block(self):
        device = _FakeDevice(self.initial)
        result = self.run_write(device, self.RUN_TIMES)

        self.assertIs(result, MotorWriteResult.APPLIED)
        # Take over exactly 463..464: 01 01 04 <CF 01> <D0 01>.
        self.assertEqual(
            device.commands(), [(TRANSFER_BLOCK, 0, bytes.fromhex("07010104cf01d001"))]
        )
        self.assertEqual(device.direct(), [])
        self.assertEqual(self.changed_bytes(device), [ADDR_RUN_TIME_UP, ADDR_RUN_TIME_DOWN])
        self.assertEqual(device.block38[ADDR_RUN_TIME_UP], 0x2B)
        self.assertEqual(device.block38[ADDR_RUN_TIME_DOWN], 0x26)

    def test_whole_block_is_staged(self):
        device = _FakeDevice(self.initial)
        self.run_write(device, self.RUN_TIMES)
        staged = device.block8[TRANSFER_BLOCK_OFFSET:]
        expected = bytearray(self.initial)
        expected[ADDR_RUN_TIME_UP] = 0x2B
        expected[ADDR_RUN_TIME_DOWN] = 0x26
        self.assertEqual(bytes(staged), bytes(expected))

    def test_firmware_taking_over_everything_is_harmless(self):
        device = _FakeDevice(self.initial, take_over="all")
        result = self.run_write(device, self.RUN_TIMES)
        self.assertIs(result, MotorWriteResult.APPLIED)
        self.assertEqual(self.changed_bytes(device), [ADDR_RUN_TIME_UP, ADDR_RUN_TIME_DOWN])

    def test_one_take_over_spans_separate_changes(self):
        device = _FakeDevice(self.initial)
        result = self.run_write(
            device, MotorParameters(run_time_up=43, comfort_position=50)
        )
        self.assertIs(result, MotorWriteResult.APPLIED)
        lo, hi = sorted((ADDR_RUN_TIME_UP, ADDR_COMFORT_POSITION))
        self.assertEqual(
            device.commands(),
            [
                (
                    TRANSFER_BLOCK,
                    0,
                    b"\x07\x01\x01\x04" + lo.to_bytes(2, "little") + hi.to_bytes(2, "little"),
                )
            ],
        )
        self.assertEqual(
            self.changed_bytes(device), sorted([ADDR_RUN_TIME_UP, ADDR_COMFORT_POSITION])
        )

    def test_no_take_over_when_staging_does_not_read_back(self):
        device = _FakeDevice(
            self.initial, corrupt_staging=ADDR_MOTOR_ROTATION + TRANSFER_BLOCK_OFFSET
        )
        result = self.run_write(device, self.RUN_TIMES)

        self.assertIs(result, MotorWriteResult.STORED_ONLY)
        self.assertEqual(device.commands(), [])
        self.assertEqual(
            device.direct(),
            [(38, ADDR_RUN_TIME_UP, b"\x01\x2b"), (38, ADDR_RUN_TIME_DOWN, b"\x01\x26")],
        )
        self.assertEqual(device.block38[ADDR_MOTOR_ROTATION], 0x00)

    def test_unconfirmed_take_over_is_reported_as_stored_only(self):
        device = _FakeDevice(self.initial, take_over=None)
        result = self.run_write(device, self.RUN_TIMES)

        self.assertIs(result, MotorWriteResult.STORED_ONLY)
        self.assertTrue(result)  # still a successful write
        self.assertEqual(
            device.direct(),
            [(38, ADDR_RUN_TIME_UP, b"\x01\x2b"), (38, ADDR_RUN_TIME_DOWN, b"\x01\x26")],
        )

    def test_change_outside_the_request_is_reported_not_written_back(self):
        device = _FakeDevice(self.initial, flip_on_take_over=ADDR_MOTOR_ROTATION)
        with self.assertLogs("pywarema.stick", level="ERROR") as logs:
            result = self.run_write(device, self.RUN_TIMES)

        self.assertIs(result, MotorWriteResult.SIDE_EFFECTS)
        self.assertFalse(result)
        self.assertIn("@475: 0x00 -> 0x01", logs.output[0])
        # Reported only: a direct write-back would be stored without being
        # applied and make the next read look clean.
        self.assertEqual(device.direct(), [])
        self.assertEqual(device.block38[ADDR_MOTOR_ROTATION], 0x01)
        # The requested change itself went through.
        self.assertEqual(device.block38[ADDR_RUN_TIME_UP], 0x2B)

    def test_nothing_to_write_sends_nothing(self):
        device = _FakeDevice(self.initial)
        result = self.run_write(device, MotorParameters(run_time_up=60))
        self.assertIs(result, MotorWriteResult.APPLIED)
        self.assertEqual(device.writes, [])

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

    # Comfort scene and products without slats ---------------------------
    SCENE0_POSITION = 307  # first numbered scene, not the comfort scene
    SCENE0_SECOND_BYTE = 308

    def test_comfort_goes_to_the_comfort_scene(self):
        self.assertEqual((ADDR_COMFORT_POSITION, ADDR_COMFORT_SLAT_ANGLE), (435, 436))
        device = _FakeDevice(self.initial)
        result = self.run_write(
            device, MotorParameters(comfort_position=50, comfort_angle=30)
        )
        self.assertIs(result, MotorWriteResult.APPLIED)
        self.assertEqual(
            self.changed_bytes(device), [ADDR_COMFORT_POSITION, ADDR_COMFORT_SLAT_ANGLE]
        )
        self.assertEqual(device.block38[self.SCENE0_POSITION], 0xFF)
        self.assertEqual(device.block38[self.SCENE0_SECOND_BYTE], 0xFF)

    def _roller_shutter(self):
        blind = self.stick._get_blind(SNR)
        blind.product_type = 2  # RollerShutter
        blind.is_with_blinds = False

    def test_slat_params_are_not_written_without_slats(self):
        self._roller_shutter()
        device = _FakeDevice(self.initial)
        params = MotorParameters(
            run_time_up=43,
            comfort_position=50,
            comfort_angle=30,
            manual_angle=10,
            absent_angle=20,
            tilting_time=1.2,
            min_angle=-10,
            max_angle=70,
            tilting_steps=4,
        )
        result = self.run_write(device, params)
        self.assertIs(result, MotorWriteResult.APPLIED)
        self.assertEqual(
            self.changed_bytes(device), [ADDR_COMFORT_POSITION, ADDR_RUN_TIME_UP]
        )

    def test_slat_angles_are_not_cleared_without_slats(self):
        self._roller_shutter()
        block38 = bytearray(self.initial)
        block38[ADDR_COMFORT_POSITION] = 0x64
        block38[ADDR_COMFORT_SLAT_ANGLE] = 0x7F
        block38[ADDR_ABSENT_SLAT_ANGLE] = 0xCA
        device = _FakeDevice(bytes(block38))
        params = MotorParameters(
            clear=frozenset({"comfort_position", "comfort_angle", "absent_angle"})
        )
        self.run_write(device, params)
        self.assertEqual(device.block38[ADDR_COMFORT_POSITION], 0xFF)
        self.assertEqual(device.block38[ADDR_COMFORT_SLAT_ANGLE], 0x7F)
        self.assertEqual(device.block38[ADDR_ABSENT_SLAT_ANGLE], 0xCA)


class TestHasSlatParams(unittest.TestCase):
    def test_product_type_decides(self):
        from pywarema.protocol import has_slat_params

        self.assertTrue(has_slat_params(0, None))  # ExternalVenetianBlind
        self.assertTrue(has_slat_params(14, False))  # VerticalLouvreBlind
        self.assertFalse(has_slat_params(2, None))  # RollerShutter
        self.assertFalse(has_slat_params(2, True))

    def test_flag_only_when_product_unknown(self):
        from pywarema.protocol import has_slat_params

        self.assertFalse(has_slat_params(None, False))
        self.assertTrue(has_slat_params(None, True))
        self.assertTrue(has_slat_params(None, None))

    def test_slat_fields_exist(self):
        self.assertLessEqual(SLAT_MOTOR_PARAMS, set(MOTOR_PARAM_FIELDS))


if __name__ == "__main__":
    unittest.main()
