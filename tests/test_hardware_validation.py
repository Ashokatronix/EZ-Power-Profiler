"""Tests for voltage range validation, DUT safety limits, mock controller, disconnect, and emergency shutdown."""

from __future__ import annotations

import pytest

from hardware.base import (
    HardwareDisconnectedError,
    HardwareError,
    HardwareNotConnectedError,
    VoltageLimits,
    VoltageValidationError,
)
from hardware.mock_controller import MockPPK2Controller


def test_voltage_limits_accepts_ppk2_bounds():
    limits = VoltageLimits(dut_min_mv=800, dut_max_mv=5000)
    assert limits.validate(800) == 800
    assert limits.validate(3000) == 3000
    assert limits.validate(5000) == 5000


@pytest.mark.parametrize("bad_mv", [799, 0, -100, 5001, 6000])
def test_voltage_limits_rejects_out_of_ppk2_range(bad_mv: int):
    limits = VoltageLimits(dut_min_mv=800, dut_max_mv=5000)
    with pytest.raises(VoltageValidationError):
        limits.validate(bad_mv)


@pytest.mark.parametrize("bad_mv", [1799, 3601, 1000, 4200])
def test_voltage_limits_rejects_out_of_dut_range(bad_mv: int):
    limits = VoltageLimits(dut_min_mv=1800, dut_max_mv=3600)
    with pytest.raises(VoltageValidationError):
        limits.validate(bad_mv)


def test_voltage_limits_rejects_non_integer_and_bool():
    limits = VoltageLimits()
    with pytest.raises(VoltageValidationError):
        limits.validate(True)  # type: ignore[arg-type]
    with pytest.raises(VoltageValidationError):
        limits.validate(3000.5)  # type: ignore[arg-type]


def test_mock_connect_never_auto_enables_dut_power():
    ctrl = MockPPK2Controller(seed=42)
    ctrl.connect(MockPPK2Controller.MOCK_PORT, VoltageLimits(1800, 3600))
    status = ctrl.get_status()
    assert status.connected is True
    assert status.dut_power_on is False
    assert status.is_mock is True


def test_mock_rejects_dut_power_before_voltage_set():
    ctrl = MockPPK2Controller(seed=42)
    ctrl.connect(MockPPK2Controller.MOCK_PORT)
    with pytest.raises(HardwareError):
        ctrl.set_dut_power(True)


def test_mock_voltage_command_and_measurements_are_marked_simulated():
    import time

    ctrl = MockPPK2Controller(seed=7)
    ctrl.connect(MockPPK2Controller.MOCK_PORT, VoltageLimits(1800, 3600))
    ctrl.use_source_meter()
    assert ctrl.set_source_voltage(3000) == 3000
    ctrl.set_dut_power(True)
    ctrl.start_measuring()
    time.sleep(0.05)
    batch = ctrl.read_measurements()
    assert batch is not None
    assert batch.is_simulated is True
    assert batch.sample_count > 0
    assert batch.mean_current_ua >= 0.0
    ctrl.disconnect()


def test_mock_emergency_power_off():
    ctrl = MockPPK2Controller(seed=1)
    ctrl.connect(MockPPK2Controller.MOCK_PORT)
    ctrl.set_source_voltage(2900)
    ctrl.set_dut_power(True)
    ctrl.start_measuring()
    ctrl.emergency_power_off()
    status = ctrl.get_status()
    assert status.dut_power_on is False
    assert status.measuring is False


def test_mock_disconnect_fault_injection():
    ctrl = MockPPK2Controller(seed=1)
    ctrl.connect(MockPPK2Controller.MOCK_PORT)
    ctrl.inject_disconnect()
    with pytest.raises(HardwareDisconnectedError):
        ctrl.set_source_voltage(3000)
    status = ctrl.get_status()
    assert status.connected is False
    assert status.dut_power_on is False


def test_mock_command_error_when_not_connected():
    ctrl = MockPPK2Controller()
    with pytest.raises(HardwareNotConnectedError):
        ctrl.set_source_voltage(3000)
