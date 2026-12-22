"""Automated tests covering newly implemented GAP requirements (nRF PP v4.4.1 & Otii parity)."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox

from config.settings import AppSettings
from gui.main_window import MainWindow
from hardware.base import VoltageLimits
from hardware.mock_controller import MockPPK2Controller
from simulation.battery_models import InternalResistanceModel, estimate_battery_life
from storage.session_logger import SessionLogger, SessionMetadata
from storage.session_store import SessionStore


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


def test_req_hw_005_ampere_meter_and_modifiers():
    ctrl = MockPPK2Controller(seed=11)
    ctrl.connect(MockPPK2Controller.MOCK_PORT, VoltageLimits(1800, 3600))
    ctrl.use_ampere_meter()
    status = ctrl.get_status()
    assert status.mode == "AMPERE_MODE"
    assert status.dut_power_on is False
    mods = ctrl.get_modifiers_info()
    assert "HW" in mods and "R" in mods
    ctrl.start_measuring()
    time.sleep(0.05)
    batch = ctrl.read_measurements()
    assert batch is not None
    # REQ-HW-007: digital samples align 1:1 with batch samples (peak-preserving envelope at 100 kS/s)
    assert len(batch.digital_samples) == len(batch.samples_ua)
    assert batch.sample_rate_hz == pytest.approx(100_000.0, rel=0.05)
    assert batch.sample_count >= 4000
    ctrl.disconnect()


def test_req_sim_009_internal_resistance_model():
    model = InternalResistanceModel(r_base_ohm=20.0, r_eol_multiplier=3.0, temp_ref_c=23.0)
    # 10 mA load at 100% SOC, 23°C -> sag = 0.01 * 20 = 0.20 V
    v_full = model.adjust_terminal_voltage_v(ocv_v=3.0, soc_percent=100.0, load_current_ma=10.0, temperature_c=23.0)
    assert v_full == pytest.approx(2.80, abs=1e-4)
    # At 0% SOC, R_int increases 3x -> sag = 0.01 * 60 = 0.60 V
    v_empty = model.adjust_terminal_voltage_v(ocv_v=2.2, soc_percent=0.0, load_current_ma=10.0, temperature_c=23.0)
    assert v_empty == pytest.approx(1.60, abs=1e-4)
    # Colder temperature increases R_int further
    assert model.resistance_ohm(50.0, 0.0) > model.resistance_ohm(50.0, 23.0)


def test_req_sim_010_battery_life_estimator():
    # 220 mAh at 20 µA avg + ~2.5 µA self-discharge (~1%/yr) -> ~1.1 years
    est = estimate_battery_life(220.0, avg_current_ua=20.0, self_discharge_pct_per_year=1.0)
    assert est.hours is not None and est.hours > 9000
    assert "months" in est.format_human() or "years" in est.format_human()
    zero_est = estimate_battery_life(0.0, 0.0, 0.0)
    assert zero_est.format_human() == "--"


def test_req_log_004_crash_session_recovery(tmp_path: Path):
    logger = SessionLogger(sessions_dir=tmp_path, logging_interval_ms=50)
    meta = SessionMetadata(
        session_id="sim_crashed_test",
        created_at_utc="2026-12-22T10:00:00+00:00",
        manufacturer="Energizer",
        battery_model="CR2032",
        profile_id="generic_cr2032_illustrative_time",
        profile_name="Generic CR2032",
        simulation_mode="Time-Based Discharge",
        configured_duration_s=60.0,
        initial_soc_percent=100.0,
        effective_capacity_mah=235.0,
        nominal_capacity_mah=235.0,
        cutoff_voltage_v=2.0,
        voltage_update_interval_ms=500,
        logging_interval_ms=50,
        is_mock_hardware=True,
    )
    logger.start_session(meta)
    logger.log_row(
        elapsed_simulation_s=1.0,
        wall_clock_s=1.0,
        soc_percent=98.0,
        voltage_setpoint_mv=3000,
        measured_current_ua=500.0,
        consumed_capacity_mah=0.001,
        dut_power_on=True,
        simulation_state="RUNNING",
        force=True,
    )
    # Simulate abrupt crash by flushing CSV and dropping handle WITHOUT calling close()
    logger._csv_file.flush()
    logger._csv_file.close()
    logger._csv_file = None

    store = SessionStore(sessions_dir=tmp_path)
    unclosed = store.find_unclosed_sessions()
    assert len(unclosed) == 1
    recovered = store.recover_unclosed_session(unclosed[0])
    assert recovered.metadata.final_state == "RECOVERED"
    assert recovered.metadata.sample_count == 1
    assert recovered.metadata.peak_current_ua == pytest.approx(500.0)
    raw = json.loads(recovered.meta_path.read_text(encoding="utf-8"))
    assert raw["final_state"] == "RECOVERED"


def test_minimal_ui_features_selection_stats_and_toggles(qt_app, monkeypatch, tmp_path: Path):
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

    pump(0.2)

    # Tabs: DATA LOGGER + DISCHARGE CURVES
    assert win.plots.tabs.count() == 2
    assert win.plots.tabs.tabText(0) == "DATA LOGGER"
    assert win.plots.tabs.tabText(1) == "DISCHARGE CURVES"

    # Collapsible side panel & log drawer
    win.toggle_side_btn.click()
    assert not win.left_scroll.isVisible()
    win.toggle_side_btn.click()
    assert win.left_scroll.isVisible()

    win.toggle_log_btn.click()
    assert not win.cmd_log_wrapper.isVisible()
    win.toggle_log_btn.click()
    assert win.cmd_log_wrapper.isVisible()

    # Relative / Absolute X-axis toggle & Lock Y-axis
    win.plots.rel_abs_btn.click()
    assert win.plots.rel_abs_btn.text() == "Absolute"
    win.plots.rel_abs_btn.click()
    assert win.plots.rel_abs_btn.text() == "Relative"

    win.plots.lock_y_btn.click()
    assert win.plots._lock_y_axis is True
    win.plots.lock_y_btn.click()
    assert win.plots._lock_y_axis is False

    # Populate synthetic waveform with digital logic bits & verify WINDOW / SELECTION stats
    win.plots.clear_live_data()
    for i in range(10):
        win.plots.append_point(
            elapsed_s=float(i),
            voltage_v=3.0,
            current_ua=2000.0 if i in (3, 4) else 50.0,
            soc_percent=100.0 - i,
            consumed_mah=0.001 * i,
            digital_mask=0b00000011 if i in (3, 4) else 0,
        )
    win.plots.refresh()
    assert win.plots.current_unit == "mA"
    assert win.plots._win_avg_lbl.text() != "--"
    assert win.plots._win_energy_lbl.text() != "--"

    # Activate selection region and verify SELECTION stats compute cleanly
    win.plots.sel_select_all_btn.click()
    assert win.plots._selection_region.isVisible()
    assert win.plots._sel_avg_lbl.text() != "--"
    assert win.plots._sel_energy_lbl.text() != "--"
    win.plots.sel_clear_btn.click()
    assert not win.plots._selection_region.isVisible()
    assert win.plots._sel_avg_lbl.text() == "--"

    # Quick time-window preset & Alt+P shortcut exists
    win.plots.set_time_window(5.0)
    win.plots.set_time_window(None)
    assert win._dut_power_shortcut.key().toString() == "Alt+P"

    win.close()
    pump(0.1)
