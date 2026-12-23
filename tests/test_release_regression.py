"""Release sanity & regression test suite for EZ Power Profiler v1.0.0.

Exercises end-to-end launch defaults, mock checkbox removal, safety interlocks,
pre-trigger cancellation, Capacity-Based simulation, crystal-clock waveform
continuity, vectorized 100 kS/s decoder throughput, Screenshot & session reload,
and version/CLI consistency.
"""

from __future__ import annotations

import os
import time
import tomllib
from pathlib import Path

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QCheckBox, QMessageBox

import main as app_main
from config.settings import APP_VERSION, AppSettings
from gui.main_window import MainWindow
from gui.plots import TelemetryPlotsWidget
from gui.theme import get_palette
from hardware.ppk2_controller import PPK2Controller
from simulation.models import SimulationMode
from simulation.state_machine import SimulationState
from storage.session_store import SessionStore


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


def _wait_until(qt_app, predicate, timeout_s: float = 4.0, desc: str = "condition") -> None:
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        qt_app.processEvents()
        if predicate():
            return
        time.sleep(0.01)
    raise AssertionError(f"Timed out waiting for {desc}")


def _pump(qt_app, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        qt_app.processEvents()
        time.sleep(0.01)


def test_release_version_and_cli_defaults():
    pyproject = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == APP_VERSION
    assert app_main.parse_args([]).mock is False
    assert app_main.parse_args(["--mock"]).mock is True
    assert app_main.parse_args(["--theme", "light"]).theme == "light"


def test_default_launch_is_real_ppk2_and_has_no_mock_checkbox(qt_app, monkeypatch, tmp_path: Path):
    """Production launch must start in REAL PPK2 mode even if stale settings had use_mock_mode=True."""
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)

    stale_settings = AppSettings(use_mock_mode=True, theme="dark")
    win = MainWindow(settings=stale_settings, force_mock=False)
    win._logger._sessions_dir = tmp_path / "sessions"
    win.show()
    _pump(qt_app, 0.2)

    try:
        assert not hasattr(win, "mock_checkbox")
        checkbox_texts = [cb.text() for cb in win.findChildren(QCheckBox)]
        assert not any("mock" in txt.lower() for txt in checkbox_texts)
        assert win.backend_badge.text() == "REAL PPK2"
        assert not win.mock_banner.isVisible()
        assert win._last_hw_status.is_mock is False
        assert win._last_hw_status.dut_power_on is False
        assert win.dut_power_switch.isChecked() is False
        assert win._manual_logging_active is False
        assert not hasattr(win, "apply_voltage_btn")
        assert 30 <= win._plot_fps <= 60
        assert 16 <= win._plot_timer.interval() <= 34
        assert len([w for w in qt_app.topLevelWidgets() if w.isVisible()]) == 1
    finally:
        win.close()
        _pump(qt_app, 0.1)


@pytest.mark.parametrize("cancel_action", ["stop", "emergency"])
def test_pretrigger_cancel_never_enables_dut_power(qt_app, monkeypatch, tmp_path: Path, cancel_action: str):
    """Stopping or pressing Emergency Off during the 1 s pre-trigger window must keep DUT power OFF."""
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)

    win = MainWindow(settings=AppSettings(theme="dark"), force_mock=True)
    win._logger._sessions_dir = tmp_path / "sessions"
    win.show()
    try:
        _wait_until(qt_app, lambda: win.port_combo.count() > 0, desc="port scan")
        win.connect_btn.click()
        _wait_until(qt_app, lambda: win._engine.state == SimulationState.READY, desc="READY state")

        win.custom_duration_spin.setValue(30.0)
        win.start_btn.click()
        _wait_until(qt_app, lambda: win._engine.state == SimulationState.RUNNING, desc="RUNNING state")
        assert win._dut_enable_timer.isActive() is True
        assert win._last_hw_status.dut_power_on is False

        if cancel_action == "stop":
            win.stop_btn.click()
        else:
            win.emergency_btn.click()
        _wait_until(qt_app, lambda: win._engine.state == SimulationState.STOPPED, desc="STOPPED state")
        assert win._dut_enable_timer.isActive() is False

        # Wait past the 1 s pre-trigger window to guarantee DUT power never turns ON late
        _pump(qt_app, 1.2)
        assert win._last_hw_status.dut_power_on is False
    finally:
        win.close()
        _pump(qt_app, 0.1)


def test_capacity_based_simulation_export_and_plot_reload(qt_app, monkeypatch, tmp_path: Path):
    """End-to-end Capacity-Based simulation regression: run -> log -> stop -> reload into plots."""
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)

    sessions_dir = tmp_path / "sessions"
    win = MainWindow(settings=AppSettings(theme="dark"), force_mock=True)
    win._logger._sessions_dir = sessions_dir
    win._store = SessionStore(sessions_dir=sessions_dir)
    win.show()
    try:
        _wait_until(qt_app, lambda: win.port_combo.count() > 0, desc="port scan")
        win.connect_btn.click()
        _wait_until(qt_app, lambda: win._engine.state == SimulationState.READY, desc="READY state")

        idx = win.mode_combo.findData(SimulationMode.CAPACITY_BASED)
        win.mode_combo.setCurrentIndex(idx)
        win.eff_capacity_spin.setValue(50.0)
        win.start_btn.click()
        _wait_until(qt_app, lambda: win._last_hw_status.dut_power_on is True, timeout_s=3.0, desc="auto DUT ON")
        _pump(qt_app, 0.5)

        # Verify crystal-timed waveform has zero backward time steps
        wf_t = win.plots._wf_t.view()
        assert wf_t.size > 10
        assert np.all(np.diff(wf_t) >= 0.0)

        # Stop cleanly & verify DUT power turns OFF
        win.stop_btn.click()
        _wait_until(qt_app, lambda: not win._last_hw_status.dut_power_on, desc="DUT OFF on stop")

        # Saved session reloads cleanly into a fresh TelemetryPlotsWidget
        sessions = win._store.list_sessions()
        assert len(sessions) == 1
        df = sessions[0].load_dataframe()
        assert not df.empty

        fresh_plots = TelemetryPlotsWidget(get_palette("light"))
        fresh_plots.load_series(
            df["elapsed_simulation_s"].to_numpy(dtype=np.float64),
            df["voltage_setpoint_mv"].fillna(3000.0).to_numpy(dtype=np.float64) / 1000.0,
            df["measured_current_ua"].to_numpy(dtype=np.float64),
            df["soc_percent"].to_numpy(dtype=np.float64),
            df["consumed_capacity_mah"].to_numpy(dtype=np.float64),
        )
        assert fresh_plots._win_avg_lbl.text() != "--"
        assert fresh_plots._overview_region.isVisible()
        ov_x, _ = fresh_plots._overview_curve.getData()
        assert ov_x is not None and len(ov_x) > 0
        fresh_plots.close()

        # Theme toggle regression (dark -> light -> dark)
        win._toggle_theme()
        assert win._palette.name == "light"
        win._toggle_theme()
        assert win._palette.name == "dark"
    finally:
        win.close()
        _pump(qt_app, 0.1)


def test_numpy_ppk2_decoder_50k_throughput_and_screenshot_export(qt_app, tmp_path: Path):
    """50,000-sample PPK2 decode must complete quickly with exact 100 kS/s integrity and valid PNG grab."""
    from ppk2_api.ppk2_api import PPK2_API

    fake_api = object.__new__(PPK2_API)
    fake_api.modifiers = {
        "R": {"0": 1031.64, "1": 101.65, "2": 10.15, "3": 0.94, "4": 0.043},
        "GS": {"0": 1.0, "1": 1.0, "2": 1.0, "3": 1.0, "4": 1.0},
        "GI": {"0": 1.0, "1": 1.0, "2": 1.0, "3": 1.0, "4": 1.0},
        "O": {"0": 0.0, "1": 0.0, "2": 0.0, "3": 0.0, "4": 0.0},
        "S": {"0": 0.0, "1": 0.0, "2": 0.0, "3": 0.0, "4": 0.0},
        "I": {"0": 0.0, "1": 0.0, "2": 0.0, "3": 0.0, "4": 0.0},
        "UG": {"0": 1.0, "1": 1.0, "2": 1.0, "3": 1.0, "4": 1.0},
    }
    fake_api.adc_mult = 1.8 / 163840.0
    fake_api.current_vdd = 3000
    fake_api.spike_filter_alpha = 0.18
    fake_api.spike_filter_alpha5 = 0.06
    fake_api.spike_filter_samples = 3

    n = 50_000
    words = np.full(n, (1500 & 0x3FFF) | (1 << 14) | (0b00000010 << 24), dtype="<u4")
    # Inject a brief range-2 TX burst inside the 0.5 s stream
    words[20_000:20_800] = (2000 & 0x3FFF) | (2 << 14) | (0b00000001 << 24)
    raw = words.tobytes()

    ctrl = PPK2Controller()
    ctrl._ppk2 = fake_api
    ctrl._voltage_mv = 3000

    t0 = time.perf_counter()
    samples, dig = ctrl._decode_raw_numpy(raw)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert samples.size == n
    assert dig.size == n
    assert np.all(np.isfinite(samples))
    assert float(np.max(samples)) > 5000.0
    assert elapsed_ms < 250.0, f"50k decode took too long: {elapsed_ms:.1f} ms"

    # Data Logger screenshot grab produces a valid non-empty PNG
    plots = TelemetryPlotsWidget(get_palette("dark"))
    plots.resize(900, 500)
    plots.append_point(0.0, 3.0, 100.0, 100.0, 0.0)
    plots.append_point(0.5, 3.0, 9000.0, 99.9, 0.01)
    plots.refresh()
    png_path = tmp_path / "capture.png"
    assert plots.tabs.widget(0).grab().save(str(png_path), "PNG")
    assert png_path.exists() and png_path.stat().st_size > 1000
    plots.close()
