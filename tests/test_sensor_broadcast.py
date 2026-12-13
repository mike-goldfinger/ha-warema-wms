"""Decoding tests for the 7080 sensor broadcast.

Stdlib only, no Home Assistant import.

Payload = 1 mode byte + 32 one-byte slots; 0xFF = absent.
"""

import os
import sys
import types
import unittest

# pywarema/__init__ imports the stick, which needs pyserial. Stub it here so the
# pure-Python protocol module can be imported without it.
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

from pywarema.protocol import decode_frame  # noqa: E402

SNR_HEX = "A1B2C3"
PAD = "FF" * 23  # slots 9..31 absent


def _frame(payload: str) -> str:
    """Build a 7080 frame.

    Payload is hex for bytes mode + slots 0..8 (9 bytes). The remaining 23 slots
    are padded with FF (absent).
    Byte layout: mode, wind, photo1, photo2, photo3, photo4, dusk,
    battery, precipitation, temp_outdoor, ...
    """
    return "{r" + SNR_HEX + "7080" + payload + PAD + "}"


class SensorBroadcastDecodeTest(unittest.TestCase):
    def test_sensor_no_temp_no_rain(self):
        # wind 0, photo1 0, dusk 0, battery 0xC0 = 96%, precipitation/temp absent.
        msg = decode_frame(_frame("000000FFFFFF00C0FFFF"))
        self.assertEqual(msg["msg_type"], "sensorBroadcast")
        p = msg["params"]
        self.assertEqual(p["mode"], 0x00)
        self.assertEqual(p["wind"], 0.0)
        self.assertEqual(p["photo1"], 0.0)
        self.assertIsNone(p["photo2"])
        self.assertIsNone(p["photo3"])
        self.assertIsNone(p["photo4"])
        self.assertEqual(p["dusk"], 0)
        self.assertEqual(p["battery"], 96.0)
        self.assertIsNone(p["precipitation"])
        self.assertIsNone(p["temp_outdoor"])
        self.assertIsNone(p["rain"])

    def test_wind_half_steps_and_full_battery(self):
        p = decode_frame(_frame("000100FFFFFF00C8FFFF"))["params"]
        self.assertEqual(p["wind"], 0.5)
        self.assertEqual(p["battery"], 100.0)
        self.assertIsNone(p["temp_outdoor"])

    def test_full_station_values(self):
        # wind 1.5 m/s, temp_outdoor raw 0x73 => 57.5 - 40 = 17.5 °C,
        # precipitation 0xC8 = 200 (present/raining).
        p = decode_frame(_frame("000300FFFFFF00C8C873"))["params"]
        self.assertEqual(p["wind"], 1.5)
        self.assertEqual(p["temp_outdoor"], 17.5)
        self.assertEqual(p["precipitation"], 200)
        self.assertIs(p["rain"], True)
        self.assertEqual(p["battery"], 100.0)

    def test_rain_flag_off(self):
        # precipitation 0x00 = present, no rain
        p = decode_frame(_frame("000000FFFFFF00C80050"))["params"]
        self.assertIs(p["rain"], False)
        self.assertEqual(p["precipitation"], 0)

    def test_wind_sensor_missing(self):
        p = decode_frame(_frame("00FF00FFFFFF00C8FFFF"))["params"]
        self.assertIsNone(p["wind"])

    def test_realistic_sensor_frames(self):
        # Two realistic frames from different devices; mode=00 but values present.
        p_a = decode_frame("{r1122337080000008FFFFFFFA3FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF}")["params"]
        self.assertEqual(p_a["mode"], 0)
        self.assertEqual(p_a["wind"], 0.0)
        self.assertEqual(p_a["photo1"], 4.0)   # 0x08 / 2
        self.assertEqual(p_a["dusk"], 500)      # 0xFA * 2
        self.assertEqual(p_a["battery"], 31.5) # 0x3F / 2
        self.assertIsNone(p_a["temp_outdoor"])
        self.assertIsNone(p_a["precipitation"])
        self.assertFalse(p_a["mode_bits"]["wind"])  # mode=00 does not mean absent

        p_b = decode_frame("{r445566708000000AFFFFFFFAC8FFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFF}")["params"]
        self.assertEqual(p_b["photo1"], 5.0)    # 0x0A / 2
        self.assertEqual(p_b["dusk"], 500)
        self.assertEqual(p_b["battery"], 100.0) # 0xC8 / 2

    def test_absent_temp_is_not_bogus_value(self):
        # 0xFF in temp slot must decode as None, not a bogus temperature.
        p = decode_frame(_frame("000000FFFFFF00C0FFFF"))["params"]
        self.assertIsNone(p["temp_outdoor"])
        self.assertIsNone(p["values"]["temp_outdoor"])
        self.assertFalse(p["present"]["temp_outdoor"])

    def test_air_pressure_is_raw(self):
        # Air pressure is transmitted raw, without scaling or offset.
        # Slot 14 = 0x64 -> 100, and 0x00 -> 0 (not 500).
        slots_at_100 = "FF" * 14 + "64" + "FF" * 17
        p = decode_frame(
            "{r" + SNR_HEX + "7080" + "00" + slots_at_100 + "}"
        )["params"]
        self.assertEqual(p["values"]["air_pressure"], 100)
        self.assertTrue(p["present"]["air_pressure"])

        slots_at_zero = "FF" * 14 + "00" + "FF" * 17
        p = decode_frame(
            "{r" + SNR_HEX + "7080" + "00" + slots_at_zero + "}"
        )["params"]
        self.assertEqual(p["values"]["air_pressure"], 0)


class SensorRegistryIdTest(unittest.TestCase):
    """The registry IDs must not change: history and automations hang on them."""

    def test_ids_of_existing_entities_are_unchanged(self):
        from pywarema.device_types import (
            SENSOR_ID_PREFIX,
            SENSOR_REMOVED_UNIQUE_ID_SUFFIXES,
            SENSOR_UNIQUE_ID_SUFFIX,
        )

        # As created by every release so far: warema_wms_weather_<snr>_<suffix>.
        self.assertEqual(SENSOR_ID_PREFIX, "weather")
        self.assertEqual(SENSOR_UNIQUE_ID_SUFFIX["temp_outdoor"], "temp")
        self.assertEqual(SENSOR_UNIQUE_ID_SUFFIX["wind"], "wind")
        self.assertEqual(SENSOR_UNIQUE_ID_SUFFIX["battery"], "battery")
        self.assertEqual(SENSOR_UNIQUE_ID_SUFFIX["rain"], "rain")
        # The old combined brightness is gone and must not be reused.
        self.assertIn("lumen", SENSOR_REMOVED_UNIQUE_ID_SUFFIXES)
        self.assertNotIn("lumen", SENSOR_UNIQUE_ID_SUFFIX.values())


if __name__ == "__main__":
    unittest.main()
