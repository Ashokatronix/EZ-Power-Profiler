"""Automated Release Gate Matrix: Intake, Sanity, Black-Box, White-Box, Gray-Box & Soak Tests.

Complements the existing unit/GUI/responsiveness tests so a single pytest run
exercises every release-critical failure mode before tagging a public release.
"""

from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox

from config.settings import AppSettings, load_settings, save_settings
from gui.main_window import MainWindow
from gui.plots import TelemetryPlotsWidget, _FloatArrayBuffer, _downsample_peak_envelope
from gui.theme import get_palette
from hardware.ppk2_controller import PPK2Controller
from simulation.state_machine import SimulationState
from storage.session_store import SessionStore


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


def _wait_until(qt_app, predicate, timeout_s: float = 3.0, desc: str = "condition") -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return
        time.sleep(0.005)
    raise AssertionError(f"Timed out waiting for {desc}")


def _pump(qt_app, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        qt_app.processEvents()
        time.sleep(0.005)


# ==================== 1. INTAKE / SMOKE ====================

def test_intake_all_packages_import_and_release_files_exist():
    for pkg in ("app_logging", "battery", "config", "gui", "hardware", "simulation", "storage", "main"):
        mod = importlib.import_module(pkg)
        assert mod is not None

    root = Path(__file__).resolve().parent.parent
    required = (
        "README.md",
        "LICENSE",
        "CHANGELOG.md",
        "CONTRIBUTING.md",
        "requirements.txt",
        "pyproject.toml",
        "EZ-Power-Profiler.spec",
        ".github/workflows/ci.yml",
        ".github/ISSUE_TEMPLATE/bug_report.md",
        ".github/ISSUE_TEMPLATE/feature_request.md",
        "docs/RELEASE_GATE_PROMPT.md",
    )
    for rel in required:
        assert (root / rel).exists(), f"Missing release file: {rel}"
    assert list((root / "profiles").glob("*.json")), "No bundled profiles found"


def test_blackbox_cli_help_exits_cleanly():
    proc = subprocess.run(
        [sys.executable, "main.py", "--help"],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0
    assert "--mock" in proc.stdout
    assert "--theme" in proc.stdout


# ==================== 2. BLACK-BOX ====================

@pytest.mark.parametrize(
    "payload",
    [
        "{corrupt json",
        "[]",
        json.dumps({"theme": "neon", "dut_min_voltage_mv": 4000, "dut_max_voltage_mv": 2000}),
        json.dumps({"update_interval_ms": -5, "logging_interval_ms": 999999, "manual_step_mv": 0}),
    ],
)
def test_blackbox_settings_handles_corrupt_or_invalid_json_safely(tmp_path: Path, payload: str):
    cfg_path = tmp_path / "settings.json"
    cfg_path.write_text(payload, encoding="utf-8")
    loaded = load_settings(cfg_path)
    assert loaded.theme in ("dark", "light")
    assert loaded.dut_min_voltage_mv < loaded.dut_max_voltage_mv
    assert 100 <= loaded.update_interval_ms <= 60000
    assert 50 <= loaded.logging_interval_ms <= 60000
    assert 1 <= loaded.manual_step_mv <= 1000


def test_blackbox_settings_roundtrip(tmp_path: Path):
    cfg_path = tmp_path / "settings.json"
    original = AppSettings(theme="light", dut_min_voltage_mv=2000, dut_max_voltage_mv=3500, manual_step_mv=25)
    save_settings(original, cfg_path)
    reloaded = load_settings(cfg_path)
    assert reloaded.theme == "light"
    assert reloaded.dut_min_voltage_mv == 2000
    assert reloaded.dut_max_voltage_mv == 3500
    assert reloaded.manual_step_mv == 25


# ==================== 3. WHITE-BOX ====================

def test_whitebox_float_buffer_and_downsample_edge_cases():
    buf = _FloatArrayBuffer(initial_capacity=8, max_points=64)
    assert len(buf) == 0
    buf.extend(np.arange(20, dtype=np.float64))
    assert len(buf) == 20
    buf.replace_with(np.array([1.0, 2.0, 3.0], dtype=np.float64))
    assert len(buf) == 3
    buf.clear()
    assert len(buf) == 0

    # Empty, tiny, odd-length, and NaN/Inf inputs must never raise or go backward in time
    empty = np.empty(0, dtype=np.float64)
    te, ye, _ = _downsample_peak_envelope(empty, empty, max_points=10)
    assert te.size == 0 and ye.size == 0

    t_odd = np.linspace(0.0, 1.0, 17)
    y_nan = np.array([1.0, np.nan, 5.0, -2.0, np.inf, 0.0, 2.0, 3.0, 4.0, 1.0, 2.0, 0.0, 8.0, 1.0, 2.0, 3.0, 4.0])
    t_out, y_out, _ = _downsample_peak_envelope(t_odd, y_nan, max_points=8)
    assert t_out.size <= 8
    assert np.all(np.diff(t_out) >= 0.0)


def test_whitebox_ppk2_decoder_partial_frames_and_range4_transitions():
    from ppk2_api.ppk2_api import PPK2_API

    fake_api = object.__new__(PPK2_API)
    fake_api.modifiers = {
        "R": {"0": 1031.64, "1": 101.65, "2": 10.15, "3": 0.94, "4": 0.043},
        "GS": {str(i): 1.0 for i in range(5)},
        "GI": {str(i): 1.0 for i in range(5)},
        "O": {str(i): 0.0 for i in range(5)},
        "S": {str(i): 0.0 for i in range(5)},
        "I": {str(i): 0.0 for i in range(5)},
        "UG": {str(i): 1.0 for i in range(5)},
    }
    fake_api.adc_mult = 1.8 / 163840.0
    fake_api.current_vdd = 3000
    fake_api.spike_filter_alpha = 0.18
    fake_api.spike_filter_alpha5 = 0.06
    fake_api.spike_filter_samples = 3

    ctrl = PPK2Controller()
    ctrl._ppk2 = fake_api
    ctrl._voltage_mv = 3000

    # 0 bytes and 3-byte partial frame return empty arrays and buffer remainder
    s0, d0 = ctrl._decode_raw_numpy(b"")
    assert s0.size == 0 and d0.size == 0
    s_part, _ = ctrl._decode_raw_numpy(b"\x01\x02")
    assert s_part.size == 0

    # Complete frame spanning ranges 0 -> 4 -> 0 (exercises range-4 spike filter branch)
    ctrl._raw_remainder.clear()
    words = np.array(
        [
            (500 & 0x3FFF) | (0 << 14),
            (520 & 0x3FFF) | (0 << 14),
            (2000 & 0x3FFF) | (4 << 14) | (0x01 << 24),
            (2050 & 0x3FFF) | (4 << 14) | (0x01 << 24),
            (2100 & 0x3FFF) | (4 << 14) | (0x01 << 24),
            (2150 & 0x3FFF) | (4 << 14) | (0x01 << 24),
            (510 & 0x3FFF) | (0 << 14),
        ],
        dtype="<u4",
    )
    samples, dig = ctrl._decode_raw_numpy(words.tobytes())
    assert samples.size == words.size
    assert dig.size == words.size
    assert np.all(np.isfinite(samples))
    assert dig[2] == 0x01 and dig[6] == 0x00


@pytest.mark.parametrize("raw_hz,expected", [(0.0, 60), (15.0, 30), (24.0, 30), (59.94, 60), (60.06, 60), (144.0, 60)])
def test_whitebox_refresh_fps_clamp(qt_app, monkeypatch, raw_hz: float, expected: int):
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)

    class _FakeScreen:
        def refreshRate(self) -> float:  # noqa: N802 (Qt API)
            return raw_hz

    win = MainWindow(AppSettings(theme="dark"), force_mock=True)
    try:
        with monkeypatch.context() as mp:
            mp.setattr(win, "screen", lambda: _FakeScreen())
            assert win._detect_plot_refresh_fps() == expected
    finally:
        win.close()
        _pump(qt_app, 0.05)


# ==================== 4. GRAY-BOX ====================

def test_graybox_corrupt_session_dir_does_not_crash_store(tmp_path: Path):
    bad_dir = tmp_path / "sim_broken"
    bad_dir.mkdir(parents=True)
    (bad_dir / "metadata.json").write_text("{not valid json", encoding="utf-8")
    (bad_dir / "measurements.csv").write_text("bad,header\n1,2\n", encoding="utf-8")

    store = SessionStore(sessions_dir=tmp_path)
    sessions = store.list_sessions()
    assert isinstance(sessions, list)
    assert isinstance(store.find_unclosed_sessions(), list)


def test_graybox_hw_mode_switch_and_select_zoom_reset_roundtrip(qt_app, monkeypatch, tmp_path: Path):
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)

    win = MainWindow(AppSettings(theme="dark"), force_mock=True)
    win._logger._sessions_dir = tmp_path / "sessions"
    win.show()
    try:
        _wait_until(qt_app, lambda: win.port_combo.count() > 0, desc="port scan")
        win.connect_btn.click()
        _wait_until(qt_app, lambda: win._engine.state == SimulationState.READY, desc="READY")

        # Switch to Ampere Meter mode -> DUT power must remain OFF
        win.amp_meter_btn.click()
        _wait_until(qt_app, lambda: win._last_hw_status.mode == "AMPERE_MODE", desc="AMPERE_MODE")
        assert win._last_hw_status.dut_power_on is False
        win.src_meter_btn.click()
        _wait_until(qt_app, lambda: win._last_hw_status.mode == "SOURCE_METER", desc="SOURCE_METER")

        # Populate capture -> Select -> Zoom -> Reset roundtrip preserves WIN stats & isolates SEL
        plots = win.plots
        plots.clear_live_data()
        for i in range(40):
            plots.append_point(float(i) * 0.1, 3.0, 20000.0 if i < 5 else 200.0, 100.0 - i * 0.1, i * 0.01)
        plots.refresh(force=True)
        win_avg_before = plots._win_avg_lbl.text()

        plots._on_shift_drag_selection(1.5, 3.5)
        sel_avg = plots._sel_avg_lbl.text()
        assert sel_avg != "--" and sel_avg != win_avg_before

        plots._on_zoom_to_selection()
        y_lo, _ = plots.current_plot.viewRange()[1]
        assert y_lo == pytest.approx(0.0, abs=1e-6)
        assert plots._win_avg_lbl.text() == win_avg_before

        plots.reset_view()
        assert plots._follow_live is True
        assert plots._win_avg_lbl.text() == win_avg_before
    finally:
        win.close()
        _pump(qt_app, 0.05)


# ==================== 5. SOAK / STRESS REGRESSION ====================

def test_soak_200k_samples_bounded_monotonic_and_clean_reset(qt_app):
    """Simulate 200,000 samples (2.0 s at 100 kS/s) with BLE bursts & logic bits."""
    plots = TelemetryPlotsWidget(get_palette("dark"))
    plots.resize(1280, 720)
    rng = np.random.default_rng(123)

    for idx in range(200):
        t_start = idx * 0.01
        arr = np.maximum(0.0, rng.normal(5.0, 1.0, size=1000))
        dig = np.zeros(1000, dtype=np.uint8)
        if idx % 10 == 0:
            arr[200:350] = rng.normal(12000.0, 300.0, size=150)
            dig[200:350] = 0b00000011
        plots.append_batch(
            elapsed_end_s=t_start + 0.01,
            voltage_v=3.0,
            samples_ua=arr,
            mean_current_ua=float(np.mean(arr)),
            max_current_ua=float(np.max(arr)),
            soc_percent=100.0 - idx * 0.01,
            consumed_mah=idx * 0.0005,
            digital_samples=dig,
            batch_dt_s=0.01,
            t_start_override=t_start,
        )
        if idx % 4 == 0:
            plots.refresh(respect_pacing=True)

    plots.refresh(force=True)
    wf_t = plots._wf_t.view()
    assert 0 < wf_t.size <= plots._max_wf_points
    assert np.all(np.diff(wf_t) >= 0.0)
    assert plots._win_avg_lbl.text() != "--"
    assert plots._win_max_lbl.text() != "--"
    assert plots.current_unit == "mA"

    # Clean reset empties every buffer
    plots.clear_live_data()
    assert len(plots._wf_t) == 0
    assert len(plots._stats_t) == 0
    assert len(plots._curve_t_vals) == 0
    assert plots._win_avg_lbl.text() == "--"
    plots.close()
