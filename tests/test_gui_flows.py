"""End-to-end mock-hardware GUI & workflow tests covering every user flow.

Runs headlessly (QT_QPA_PLATFORM=offscreen) using pytest + PySide6 QApplication
against MockPPK2Controller (no external libraries required, zero network calls).
"""

from __future__ import annotations

import json
import os
import shutil
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from config.settings import AppSettings
from gui.battery_dialog import BatterySelectDialog
from gui.main_window import MainWindow
from simulation.models import SimulationMode
from simulation.state_machine import SimulationState
from storage.session_store import SessionStore


@pytest.fixture(scope="module")
def qt_app():
    app = QApplication.instance() or QApplication([])
    yield app


@pytest.fixture
def sim_window(qt_app, monkeypatch, tmp_path: Path):
    """Launch a fresh isolated MainWindow in Mock mode with modal popups suppressed."""
    modals: list[tuple[str, str, str]] = []

    def _capture(kind: str):
        def _handler(_parent, title, text, *args, **kwargs):
            modals.append((kind, str(title), str(text)))
            return QMessageBox.StandardButton.Ok
        return _handler

    monkeypatch.setattr(QMessageBox, "warning", _capture("WARNING"))
    monkeypatch.setattr(QMessageBox, "critical", _capture("CRITICAL"))
    monkeypatch.setattr(QMessageBox, "information", _capture("INFO"))

    settings = AppSettings(use_mock_mode=True, theme="dark")
    win = MainWindow(settings=settings, force_mock=True)
    win._modals = modals  # type: ignore[attr-defined]
    win._logger._sessions_dir = tmp_path / "sessions"
    win._store = SessionStore(sessions_dir=tmp_path / "sessions")
    win.show()

    def pump(seconds: float) -> None:
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            qt_app.processEvents()
            time.sleep(0.01)

    win._pump = pump  # type: ignore[attr-defined]
    pump(0.25)
    yield win

    win.close()
    pump(0.1)


def test_flow_a_cold_launch_safety_and_single_window(qt_app, sim_window: MainWindow):
    visible_tops = [w for w in qt_app.topLevelWidgets() if w.isVisible()]
    assert len(visible_tops) == 1
    assert "MOCK" in sim_window.backend_badge.text()
    assert sim_window.hw_conn_badge.text() == "DISCONNECTED"
    assert sim_window.power_badge.text() == "DUT POWER: OFF"
    assert sim_window._engine.state == SimulationState.DISCONNECTED


def test_flow_b_connect_manual_control_and_live_capture(sim_window: MainWindow):
    pump = sim_window._pump
    sim_window.connect_btn.click()
    deadline = time.monotonic() + 2.0
    while sim_window._engine.state != SimulationState.READY and time.monotonic() < deadline:
        pump(0.05)
    assert sim_window._engine.state == SimulationState.READY

    assert sim_window.hw_conn_badge.text() == "CONNECTED"
    assert sim_window._engine.state == SimulationState.READY
    assert sim_window._last_hw_status.dut_power_on is False

    # Switch to Manual mode: voltage auto-applies (no Apply button), toggle switch enables DUT power
    idx = sim_window.mode_combo.findData(SimulationMode.MANUAL)
    sim_window.mode_combo.setCurrentIndex(idx)
    sim_window.manual_mv_spin.setValue(3100)
    pump(0.35)
    assert sim_window._last_hw_status.voltage_setpoint_mv == 3100

    sim_window.dut_power_switch.click()
    pump(0.35)
    assert sim_window._last_hw_status.dut_power_on is True
    assert "SET_SOURCE_VOLTAGE 3.100 V (3100 mV)" in sim_window.cmd_log_edit.toPlainText()
    assert "TOGGLE_DUT_POWER ON" in sim_window.cmd_log_edit.toPlainText()

    # Graphs MUST NOT start logging just from setting voltage or toggling DUT power
    assert sim_window._manual_logging_active is False
    assert len(sim_window.plots._t_vals) == 0

    # Explicit Start button starts graph capture; Stop freezes it even while DUT power stays ON
    sim_window.capture_toggle_btn.click()
    pump(0.35)
    assert sim_window._manual_logging_active is True
    pts_on = len(sim_window.plots._t_vals)
    assert pts_on > 0

    sim_window.capture_toggle_btn.click()
    pts_stopped = len(sim_window.plots._t_vals)
    pump(0.25)
    assert len(sim_window.plots._t_vals) == pts_stopped

    # Toggling DUT power OFF while stopped must NOT restart graph logging
    sim_window.dut_power_switch.click()
    pump(0.25)
    assert sim_window._last_hw_status.dut_power_on is False
    assert len(sim_window.plots._t_vals) == pts_stopped

    # Start again -> Live Capture OFF freezes -> ON resumes
    sim_window.capture_toggle_btn.click()
    pump(0.25)
    assert sim_window.live_capture_btn.isChecked() is True
    sim_window.live_capture_btn.click()
    pts_frozen = len(sim_window.plots._t_vals)
    pump(0.25)
    assert len(sim_window.plots._t_vals) == pts_frozen
    sim_window.live_capture_btn.click()
    pump(0.25)
    assert len(sim_window.plots._t_vals) > pts_frozen


def test_flow_c_time_based_pause_resume_stop_preserves_graph(sim_window: MainWindow):
    pump = sim_window._pump
    sim_window.connect_btn.click()
    deadline = time.monotonic() + 2.0
    while sim_window._engine.state != SimulationState.READY and time.monotonic() < deadline:
        pump(0.05)
    assert sim_window._engine.state == SimulationState.READY

    # Pick Battery & Curve dialog, test generic toggle & tooltip hint
    dlg = BatterySelectDialog(
        sim_window._db,
        sim_window._palette,
        sim_window._active_entry,
        sim_window._active_profile,
        True,
        sim_window,
    )
    assert dlg.profile_combo.count() == 4
    dlg.show_generic_chk.setChecked(False)
    assert dlg.profile_combo.count() == 0
    dlg.show_generic_chk.setChecked(True)
    assert dlg.profile_combo.count() == 4
    tip = dlg.profile_combo.itemData(0, Qt.ItemDataRole.ToolTipRole)
    assert "When to use:" in tip
    dlg.close()

    # Start Time-Based simulation (1 minute): captures pre-trigger baseline, then auto-enables DUT power
    sim_window.duration_preset_combo.setCurrentIndex(0)  # 1 minute
    assert sim_window.custom_duration_spin.value() == 60.0
    sim_window.start_btn.click()
    pump(0.25)
    assert sim_window._engine.state == SimulationState.RUNNING
    assert sim_window._last_hw_status.dut_power_on is False
    deadline = time.monotonic() + 2.0
    while not sim_window._last_hw_status.dut_power_on and time.monotonic() < deadline:
        pump(0.05)
    assert sim_window._last_hw_status.dut_power_on is True
    assert "auto-enabling DUT power ON" in sim_window.cmd_log_edit.toPlainText()

    # Pause -> active elapsed frozen, button toggles to "Resume", no duplicate graph points stacked
    assert sim_window.pause_resume_btn.text() == "Pause"
    sim_window.pause_resume_btn.click()
    pump(0.15)
    assert sim_window._engine.state == SimulationState.PAUSED
    assert sim_window.pause_resume_btn.text() == "Resume"
    t_paused = sim_window._engine.active_elapsed_seconds()
    pts_paused = len(sim_window.plots._t_vals)
    pump(0.35)
    assert abs(sim_window._engine.active_elapsed_seconds() - t_paused) < 0.01
    assert len(sim_window.plots._t_vals) == pts_paused

    # Resume -> continues monotonically (no snap-back to 0!), button toggles back to "Pause"
    sim_window.pause_resume_btn.click()
    pump(0.35)
    assert sim_window._engine.state == SimulationState.RUNNING
    assert sim_window.pause_resume_btn.text() == "Pause"
    assert len(sim_window.plots._t_vals) > pts_paused
    t_series = list(sim_window.plots._t_vals)
    assert all(t_series[i] <= t_series[i + 1] for i in range(len(t_series) - 1)), (
        "Graph elapsed_s must stay monotonic across pause/resume!"
    )

    # Stop -> graph & stats MUST stay frozen and NEVER overwritten by idle noise!
    sim_window.stop_btn.click()
    pump(0.15)
    assert sim_window._engine.state == SimulationState.STOPPED
    pts_after_stop = len(sim_window.plots._t_vals)
    last_t_after_stop = sim_window.plots._t_vals[-1]
    avg_after_stop = sim_window._engine.snapshot().avg_current_ua
    pump(0.5)
    assert len(sim_window.plots._t_vals) == pts_after_stop, (
        "STOPPED simulation graph was overwritten by idle data!"
    )
    assert sim_window.plots._t_vals[-1] == last_t_after_stop
    assert sim_window._engine.snapshot().avg_current_ua == pytest.approx(avg_after_stop)

    # Flow D: New Session unlocks/resets back to READY cleanly & starts a second session
    first_session_id = sim_window._logger.session_id
    assert sim_window.start_btn.text() == "Start New"
    assert sim_window.new_session_btn.isEnabled()

    sim_window.live_capture_btn.click()  # freeze idle refill to assert clean clear
    sim_window.new_session_btn.click()
    pump(0.15)
    assert sim_window._engine.state == SimulationState.READY
    assert sim_window.start_btn.text() == "Start"
    assert len(sim_window.plots._t_vals) == 0

    sim_window.live_capture_btn.click()
    sim_window.custom_duration_spin.setValue(30.0)
    sim_window.start_btn.click()
    pump(0.25)
    second_session_id = sim_window._logger.session_id
    assert second_session_id != first_session_id
    sim_window.emergency_btn.click()
    pump(0.2)
    assert sim_window._engine.state == SimulationState.STOPPED
    assert "EMERGENCY_POWER_OFF" in sim_window.cmd_log_edit.toPlainText()

    # Verify Saved Sessions store can reopen both sessions cleanly
    sessions = sim_window._store.list_sessions()
    assert len(sessions) >= 2
    df = sessions[0].load_dataframe()
    assert not df.empty
    meta_raw = json.loads(sessions[0].meta_path.read_text(encoding="utf-8"))
    assert meta_raw["is_mock_hardware"] is True


def test_flow_e_voltage_validation_and_unit_autoscaling(sim_window: MainWindow):
    pump = sim_window._pump
    sim_window.connect_btn.click()
    pump(0.25)

    # Reject voltage outside DUT limits automatically (configured default 1800-3600 mV)
    sim_window.manual_mv_spin.setValue(4200)
    pump(0.3)
    assert sim_window._last_hw_status.voltage_setpoint_mv is None
    assert "Unsafe Voltage Rejected" in sim_window.cmd_log_edit.toPlainText()

    # Smart unit auto-scaling (µA -> mA at 1 mA, µAh -> mAh at 1 mAh)
    sim_window.plots.clear_live_data()
    sim_window.plots.append_point(0.0, 3.0, 200.0, 100.0, 0.01)
    sim_window.plots.refresh()
    assert sim_window.plots.current_unit == "uA"
    assert sim_window.plots.charge_unit == "uAh"

    sim_window.plots.append_point(1.0, 2.9, 1800.0, 90.0, 1.25)
    sim_window.plots.refresh()
    assert sim_window.plots.current_unit == "mA"
    assert sim_window.plots.charge_unit == "mAh"

    sim_window.reset_graphs_btn.click()
    pump(0.1)
