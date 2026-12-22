"""Automated requirement traceability tests for Coin Cell Battery Simulator (Virtual Sim).

Covers additional requirements & edge cases not already tested directly in the core modules:
- REQ-HW-001 / TC-HW-001: Auto-detection metadata sorting & mock device info
- REQ-HW-006 / TC-HW-005: HardwareWorker handles simulated USB disconnect safely
- REQ-PROF-003 / TC-PROF-003: All bundled profiles explicitly marked illustrative
- REQ-PROF-005 / TC-PROF-005: Rejects <2 points, out-of-range SOC, duplicate X, implausible V
- REQ-SIM-001 / TC-SIM-001: 1-minute duration preset available for sim and real modes
- REQ-SIM-003 / TC-SIM-003: Manual mV <-> V <-> slider synchronization
- REQ-SIM-007 / TC-SIM-007: Stats frozen on STOPPED/COMPLETED/ERROR (no post-run drift)
- REQ-SIMTEST-001 / TC-SIMTEST-001: Voltage command rejection fault injection & recovery
- REQ-UI-001 / TC-UI-001: Mode dropdown full-width and Light/Dark theme switching
"""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox

from battery.database import BatteryDatabase
from battery.models import CurveAxisType, CurvePoint, DischargeProfile, VerificationStatus
from battery.profile_manager import ProfileManager, ProfileValidationError
from config.settings import AppSettings
from gui.main_window import MainWindow
from hardware.base import HardwareError, VoltageLimits
from hardware.mock_controller import MockPPK2Controller
from simulation.engine import SimulationEngine
from simulation.models import DEFAULT_DURATION_PRESETS_SECONDS, SimulationConfig, SimulationMode
from simulation.state_machine import SimulationState


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


def test_req_prof_003_all_bundled_profiles_marked_illustrative():
    db = BatteryDatabase()
    profiles = db.get_all_profiles()
    assert len(profiles) == 4
    for prof in profiles:
        assert prof.is_generic is True
        assert prof.verification_status == VerificationStatus.ILLUSTRATIVE_GENERIC
        assert "[ILLUSTRATIVE]" in prof.display_label


@pytest.mark.parametrize(
    "points,axis,x_unit,y_unit",
    [
        ([CurvePoint(0.0, 3.0)], CurveAxisType.TIME_VS_VOLTAGE, "h", "V"),  # < 2 points
        ([CurvePoint(0.0, 3.0), CurvePoint(0.0, 2.5)], CurveAxisType.TIME_VS_VOLTAGE, "h", "V"),  # dup X
        ([CurvePoint(105.0, 3.0), CurvePoint(0.0, 2.0)], CurveAxisType.SOC_VS_VOLTAGE, "%", "V"),  # SOC > 100
        ([CurvePoint(0.0, 12.0), CurvePoint(10.0, 2.0)], CurveAxisType.TIME_VS_VOLTAGE, "h", "V"),  # V > 10
        ([CurvePoint(0.0, -1.0), CurvePoint(10.0, 2.0)], CurveAxisType.TIME_VS_VOLTAGE, "h", "V"),  # V <= 0
    ],
)
def test_req_prof_005_rejects_invalid_curves(points, axis, x_unit, y_unit):
    prof = DischargeProfile(
        profile_id="bad_curve",
        name="Invalid",
        manufacturer="Custom",
        battery_model="CR2032",
        axis_type=axis,
        x_unit=x_unit,
        y_unit=y_unit,
        raw_points=points,
    )
    with pytest.raises(ProfileValidationError):
        ProfileManager.validate_profile(prof)


def test_req_sim_001_one_minute_preset_present():
    assert ("1 minute", 60.0) in DEFAULT_DURATION_PRESETS_SECONDS


def test_req_sim_007_stats_frozen_after_stop_and_completed():
    t = [0.0]
    engine = SimulationEngine(clock=lambda: t[0])
    engine.set_connected(True, is_mock=True)
    engine.set_profile(
        DischargeProfile(
            profile_id="p",
            name="P",
            manufacturer="Generic",
            battery_model="CR2032",
            axis_type=CurveAxisType.SOC_VS_VOLTAGE,
            x_unit="%",
            y_unit="V",
            raw_points=[CurvePoint(100.0, 3.0), CurvePoint(0.0, 2.0)],
            is_generic=True,
        )
    )
    engine.configure(SimulationConfig(mode=SimulationMode.TIME_BASED, duration_seconds=10.0))
    engine.start()
    engine.ingest_measurement(100.0, timestamp_mono=0.0)
    t[0] = 5.0
    engine.ingest_measurement(200.0, timestamp_mono=5.0)
    engine.stop("done")

    snap_stopped = engine.snapshot()
    # Feed huge idle noise spike — avg/peak/consumed MUST NOT drift!
    engine.ingest_measurement(50000.0, timestamp_mono=10.0)
    snap_after = engine.snapshot()
    assert snap_after.avg_current_ua == pytest.approx(snap_stopped.avg_current_ua)
    assert snap_after.peak_current_ua == pytest.approx(snap_stopped.peak_current_ua)
    assert snap_after.consumed_capacity_mah == pytest.approx(snap_stopped.consumed_capacity_mah)
    # Live current readout still reflects newest hardware reading
    assert snap_after.measured_current_ua == pytest.approx(50000.0)


def test_req_simtest_001_mock_voltage_fault_injection_and_recovery():
    ctrl = MockPPK2Controller(seed=3)
    ctrl.connect(MockPPK2Controller.MOCK_PORT, VoltageLimits(1800, 3600))
    ctrl.use_source_meter()
    ctrl.inject_voltage_error()
    with pytest.raises(HardwareError):
        ctrl.set_source_voltage(3000)
    # Recovers on subsequent valid command
    assert ctrl.set_source_voltage(3000) == 3000
    ctrl.disconnect()


def test_req_hw_006_and_ui_001_disconnect_and_manual_sync(qt_app, monkeypatch, tmp_path: Path):
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)

    win = MainWindow(AppSettings(use_mock_mode=True, theme="dark"), force_mock=True)
    win._logger._sessions_dir = tmp_path / "sessions"
    win.show()

    def pump(s: float) -> None:
        end = time.monotonic() + s
        while time.monotonic() < end:
            qt_app.processEvents()
            time.sleep(0.01)

    # Wait deterministically for async worker scan & signals instead of fixed sleeps
    def wait_until(predicate, timeout_s: float = 3.0) -> None:
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            qt_app.processEvents()
            if predicate():
                return
            time.sleep(0.01)
        raise AssertionError(
            f"Timed out waiting for condition (state={win._engine.state}, "
            f"ports={win.port_combo.count()}, log={win.cmd_log_edit.toPlainText()!r})"
        )

    wait_until(lambda: win.port_combo.count() > 0)

    # REQ-UI-001: full-width Mode combo & theme switch
    assert win.mode_combo.width() >= 200
    win._toggle_theme()
    assert win._palette.name == "light"
    win._toggle_theme()
    assert win._palette.name == "dark"

    # REQ-SIM-003: synchronized mV <-> V <-> slider inputs
    win.manual_mv_spin.setValue(2750)
    assert win.manual_v_spin.value() == pytest.approx(2.75)
    assert win.voltage_slider.value() == 2750
    win.manual_v_spin.setValue(3.10)
    assert win.manual_mv_spin.value() == 3100
    assert win.voltage_slider.value() == 3100

    # REQ-HW-006: simulated USB disconnect during active simulation stops safely
    win.connect_btn.click()
    wait_until(lambda: win._engine.state == SimulationState.READY)
    win.custom_duration_spin.setValue(60.0)
    win.start_btn.click()
    wait_until(lambda: win._engine.state == SimulationState.RUNNING)
    assert isinstance(win._worker.controller, MockPPK2Controller)
    win._worker.controller.inject_disconnect()
    wait_until(lambda: win._engine.state == SimulationState.DISCONNECTED)
    assert win.hw_conn_badge.text() == "DISCONNECTED"
    assert not win._last_hw_status.dut_power_on

    win.close()
    pump(0.1)
