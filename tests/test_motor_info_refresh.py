"""Tests for the background read of motor parameters and device info.

Right after startup the radio is busy, so a device may not answer the first
read. It must be asked again in a later pass instead of leaving its
diagnostic sensors without a value until the next restart.
"""

import asyncio
import types
import unittest
from unittest import mock

from test_coordinator_merge import coordinator_mod


class _Hass:
    async def async_add_executor_job(self, func, *args):
        return func(*args)


class _Stick:
    """Answers each read from a scripted list, one entry per attempt."""

    def __init__(self, blinds, params, info):
        self._blinds = blinds
        self._params = params
        self._info = info
        self.param_reads = []
        self.info_reads = []

    def get_blinds(self):
        return self._blinds

    def read_motor_parameters(self, snr):
        self.param_reads.append(snr)
        return self._params[snr].pop(0)

    def read_block81_info(self, snr):
        self.info_reads.append(snr)
        return self._info[snr].pop(0)


def _blind(snr):
    return types.SimpleNamespace(snr=snr, snr_hex=f"{snr:06X}")


def _params():
    return types.SimpleNamespace(software_version=None, device_type_name=None)


def _coordinator(stick):
    coordinator = object.__new__(coordinator_mod.WaremaCoordinator)
    coordinator.hass = _Hass()
    coordinator.stick = stick
    coordinator.motor_params = {}
    coordinator.async_update_listeners = mock.Mock()
    return coordinator


def _run(coordinator):
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    with mock.patch.object(coordinator_mod.asyncio, "sleep", fake_sleep):
        asyncio.run(coordinator.async_refresh_motor_params())
    return sleeps


class TestMotorInfoRefresh(unittest.TestCase):
    def test_all_answer_first_time_no_second_pass(self):
        stick = _Stick(
            [_blind(1), _blind(2)],
            {1: [_params()], 2: [_params()]},
            {1: [("0593", "0x20")], 2: [("0593", "0x20")]},
        )
        coordinator = _coordinator(stick)
        sleeps = _run(coordinator)
        self.assertEqual(sleeps, [coordinator_mod.MOTOR_PARAM_REFRESH_DELAYS[1]])
        self.assertEqual(stick.param_reads, [1, 2])
        self.assertEqual(coordinator.motor_params[2].software_version, "0593")

    def test_silent_device_is_asked_again(self):
        stick = _Stick(
            [_blind(1), _blind(2)],
            {1: [_params()], 2: [None, _params()]},
            {1: [("0593", "0x20")], 2: [("0593", "0x21")]},
        )
        coordinator = _coordinator(stick)
        _run(coordinator)
        self.assertEqual(stick.param_reads, [1, 2, 2])
        self.assertEqual(coordinator.motor_params[2].device_type_name, "0x21")

    def test_missing_info_is_read_again_without_rereading_parameters(self):
        stick = _Stick(
            [_blind(1)],
            {1: [_params()]},
            {1: [(None, None), ("0593", "0x20")]},
        )
        coordinator = _coordinator(stick)
        _run(coordinator)
        self.assertEqual(stick.param_reads, [1])
        self.assertEqual(stick.info_reads, [1, 1])
        self.assertEqual(coordinator.motor_params[1].software_version, "0593")

    def test_gives_up_after_the_last_pass(self):
        passes = len(coordinator_mod.MOTOR_PARAM_REFRESH_DELAYS)
        stick = _Stick([_blind(1)], {1: [None] * passes}, {1: []})
        coordinator = _coordinator(stick)
        sleeps = _run(coordinator)
        self.assertEqual(len(stick.param_reads), passes)
        self.assertEqual(sleeps, list(coordinator_mod.MOTOR_PARAM_REFRESH_DELAYS[1:]))
        self.assertNotIn(1, coordinator.motor_params)

    def test_stops_when_the_stick_is_gone(self):
        stick = _Stick([_blind(1)], {1: [None]}, {1: []})
        coordinator = _coordinator(stick)

        async def drop_stick(_delay):
            coordinator.stick = None

        with mock.patch.object(coordinator_mod.asyncio, "sleep", drop_stick):
            asyncio.run(coordinator.async_refresh_motor_params())
        self.assertEqual(stick.param_reads, [1])


if __name__ == "__main__":
    unittest.main()
