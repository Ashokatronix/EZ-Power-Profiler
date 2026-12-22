"""Tests for time-based simulation, pause/resume timing, capacity integration, and manual mode guards."""

from __future__ import annotations

import pytest

from battery.models import CurveAxisType, CurvePoint, DischargeProfile
from simulation.engine import SimulationEngine
from simulation.models import SimulationConfig, SimulationMode
from simulation.state_machine import SimulationState


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def _cr2032_profile() -> DischargeProfile:
    return DischargeProfile(
        profile_id="sim_test_cr2032",
        name="Test Curve",
        manufacturer="Generic (Illustrative)",
        battery_model="CR2032",
        axis_type=CurveAxisType.SOC_VS_VOLTAGE,
        x_unit="%",
        y_unit="V",
        raw_points=[
            CurvePoint(100.0, 3.0),
            CurvePoint(50.0, 2.8),
            CurvePoint(0.0, 2.0),
        ],
        cutoff_voltage_v=2.0,
        is_generic=True,
    )


def test_time_based_simulation_and_pause_resume_excludes_paused_time():
    clock = FakeClock(100.0)
    engine = SimulationEngine(clock=clock)
    engine.set_connected(True, is_mock=True)
    engine.set_profile(_cr2032_profile())
    engine.configure(
        SimulationConfig(
            mode=SimulationMode.TIME_BASED,
            duration_seconds=100.0,
            initial_soc_percent=100.0,
            dut_min_voltage_mv=1800,
            dut_max_voltage_mv=3600,
        )
    )

    initial_mv = engine.start()
    assert initial_mv == 3000
    assert engine.state == SimulationState.RUNNING

    # Run 50 s -> halfway (SOC 50%, V = 2.80 V = 2800 mV)
    clock.advance(50.0)
    assert engine.step() == 2800
    assert engine.snapshot().soc_percent == pytest.approx(50.0)

    # Pause for 500 s — paused time must NOT count!
    engine.pause()
    assert engine.state == SimulationState.PAUSED
    clock.advance(500.0)
    assert engine.step() is None
    assert engine.active_elapsed_seconds() == pytest.approx(50.0)

    # Resume and run 50 s -> completes cleanly at 2.00 V
    engine.resume()
    assert engine.state == SimulationState.RUNNING
    clock.advance(50.0)
    final_mv = engine.step()
    assert final_mv == 2000
    assert engine.state == SimulationState.COMPLETED
    assert engine.active_elapsed_seconds() == pytest.approx(100.0)


def test_capacity_based_integration_and_cutoff():
    clock = FakeClock(0.0)
    engine = SimulationEngine(clock=clock)
    engine.set_connected(True, is_mock=True)
    engine.set_profile(_cr2032_profile())
    engine.configure(
        SimulationConfig(
            mode=SimulationMode.CAPACITY_BASED,
            effective_capacity_mah=10.0,
            initial_soc_percent=100.0,
            cutoff_voltage_v=2.0,
        )
    )
    engine.start()

    # Draw constant 10 mA (10,000 uA) for 0.5 hours (1800 s) -> 5.0 mAh consumed -> SOC 50%
    engine.ingest_measurement(10000.0, timestamp_mono=0.0)
    clock.advance(1800.0)
    engine.ingest_measurement(10000.0, timestamp_mono=1800.0)
    mv = engine.step()
    assert mv == 2800
    assert engine.snapshot().consumed_capacity_mah == pytest.approx(5.0)
    assert engine.snapshot().soc_percent == pytest.approx(50.0)

    # Draw another 0.5 hours -> 10.0 mAh total -> cutoff reached
    clock.advance(1800.0)
    engine.ingest_measurement(10000.0, timestamp_mono=3600.0)
    mv_end = engine.step()
    assert mv_end == 2000
    assert engine.state == SimulationState.COMPLETED


def test_manual_voltage_blocked_during_active_simulation():
    clock = FakeClock(0.0)
    engine = SimulationEngine(clock=clock)
    engine.set_connected(True, is_mock=True)
    engine.set_profile(_cr2032_profile())
    engine.configure(SimulationConfig(mode=SimulationMode.TIME_BASED, duration_seconds=60.0))
    engine.start()
    with pytest.raises(RuntimeError):
        engine.record_manual_voltage(2500)
    engine.stop()
    engine.record_manual_voltage(2500)
    assert engine.snapshot().target_voltage_mv == 2500


def test_changing_battery_blocked_during_active_simulation():
    clock = FakeClock(0.0)
    engine = SimulationEngine(clock=clock)
    engine.set_connected(True, is_mock=True)
    engine.set_profile(_cr2032_profile())
    engine.start()
    with pytest.raises(RuntimeError):
        engine.set_profile(None)
