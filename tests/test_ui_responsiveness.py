"""UI responsiveness, real-PPK2 throttling, and visual state-gating regression tests.

Directly guards against real-hardware bugs missed by small/slow unit tests:
1. Tiny serial reads flooding the Qt event loop (1,000+ signals/s).
2. Repeated QLabel.setStyleSheet() calls causing GUI lag on live KPI updates.
3. Dense 1080p full-capture noise starving button clicks (Enable power output / Stop).
4. Periodic 60 FPS PreciseTimer starving single-shot timers on Windows.
5. Inline button stylesheets missing `:disabled` rules (appearing clickable while disconnected).
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from config.settings import AppSettings
from gui.main_window import MainWindow
from gui.widgets import KpiCard
from hardware.ppk2_controller import PPK2Controller
from simulation.state_machine import SimulationState


@pytest.fixture(scope="module")
def qt_app():
    return QApplication.instance() or QApplication([])


def _wait_until(qt_app, predicate, timeout_s: float = 3.0, desc: str = "condition") -> float:
    t0 = time.monotonic()
    deadline = t0 + timeout_s
    while time.monotonic() < deadline:
        qt_app.processEvents()
        if predicate():
            return time.monotonic() - t0
        time.sleep(0.005)
    raise AssertionError(f"Timed out waiting for {desc}")


def _pump(qt_app, seconds: float) -> None:
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        qt_app.processEvents()
        time.sleep(0.005)


def test_ppk2_read_coalesces_small_chunks_into_10ms_batches():
    """Real PPK2 must coalesce <4 KB reads (<15 ms) to avoid 1,000+ Qt signals/s flooding the GUI."""
    from ppk2_api.ppk2_api import PPK2_API

    class _FakeSerial:
        def __init__(self) -> None:
            self.buf = bytearray()

        @property
        def in_waiting(self) -> int:
            return len(self.buf)

        def read(self, n: int) -> bytes:
            out = bytes(self.buf[:n])
            del self.buf[:n]
            return out

    fake_api = object.__new__(PPK2_API)
    fake_api.ser = _FakeSerial()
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
    fake_api.current_vdd = 3300
    fake_api.spike_filter_alpha = 0.18
    fake_api.spike_filter_alpha5 = 0.06
    fake_api.spike_filter_samples = 3

    ctrl = PPK2Controller()
    ctrl._ppk2 = fake_api
    ctrl._measuring = True
    ctrl._voltage_mv = 3300
    ctrl._last_read_mono = time.monotonic()

    # Small 200-byte arrival right after last read MUST be coalesced (returns None)
    word = np.uint32((100 & 0x3FFF) | (0 << 14))
    fake_api.ser.buf.extend(np.full(50, word, dtype="<u4").tobytes())  # 200 bytes
    assert ctrl.read_measurements() is None

    # Once >= 8,000 bytes (2,000 samples = 20 ms) accumulate, emit ONE clean batch immediately
    fake_api.ser.buf.extend(np.full(1950, word, dtype="<u4").tobytes())  # total 8,000 bytes
    batch = ctrl.read_measurements()
    assert batch is not None
    assert batch.sample_count == 2000
    assert batch.sample_rate_hz == pytest.approx(100_000.0)

    # Small chunk DOES flush once >= 25 ms have elapsed (no permanent stall at low throughput)
    fake_api.ser.buf.extend(np.full(20, word, dtype="<u4").tobytes())  # 80 bytes
    ctrl._last_read_mono = time.monotonic() - 0.030
    batch2 = ctrl.read_measurements()
    assert batch2 is not None
    assert batch2.sample_count == 20


def test_ppk2_connect_flushes_stale_binary_stream_and_retries_modifiers(monkeypatch):
    """If PPK2 is still streaming 0x82 binary bytes, connect() must stop/flush/retry instead of failing."""
    from hardware import ppk2_controller as mod

    class _FakeSer:
        def __init__(self) -> None:
            self.closed = False
            self._buf = bytearray(b"\x82\xff\x82\x00")

        @property
        def in_waiting(self) -> int:
            return len(self._buf)

        def read(self, n: int) -> bytes:
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out

        def reset_input_buffer(self) -> None:
            self._buf.clear()

        def close(self) -> None:
            self.closed = True

    class _FakePPK2:
        calls: list[str] = []
        attempts = 0
        fail_always = False

        def __init__(self, port, **kwargs) -> None:
            self.ser = _FakeSer()
            _FakePPK2.last_instance = self

        def stop_measuring(self) -> None:
            _FakePPK2.calls.append("stop")

        def toggle_DUT_power(self, state: str) -> None:  # noqa: N802
            _FakePPK2.calls.append(f"dut_{state}")

        def get_modifiers(self) -> bool:
            _FakePPK2.attempts += 1
            if _FakePPK2.fail_always or _FakePPK2.attempts < 3:
                raise UnicodeDecodeError("utf-8", b"\x82", 0, 1, "invalid start byte")
            return True

    monkeypatch.setattr(mod, "PPK2_API", _FakePPK2)
    ctrl = PPK2Controller()
    ctrl.connect("COM10")
    assert _FakePPK2.attempts == 3
    assert _FakePPK2.calls[0] == "stop"
    assert ctrl.get_status().connected is True
    assert ctrl.get_status().dut_power_on is False

    # When all 3 retries fail, serial handle must be closed cleanly (no COM port leak)
    ctrl.disconnect()
    _FakePPK2.attempts = 0
    _FakePPK2.fail_always = True
    with pytest.raises(Exception):
        ctrl.connect("COM10")
    assert _FakePPK2.last_instance.ser.closed is True


def test_kpi_card_caches_stylesheet_and_text(qt_app):
    """Repeated identical KPI updates must NOT re-parse Qt CSS or trigger redundant repaints."""
    card = KpiCard("Current", "0.3 µA", "Live")
    with (
        patch.object(card._value_lbl, "setStyleSheet", wraps=card._value_lbl.setStyleSheet) as spy_css,
        patch.object(card._value_lbl, "setText", wraps=card._value_lbl.setText) as spy_txt,
        patch.object(card._sub_lbl, "setText", wraps=card._sub_lbl.setText) as spy_sub,
    ):
        card.set_value("0.3 µA", "Live", color="#fbbf24")
        assert spy_css.call_count == 1  # color changed from None -> #fbbf24
        assert spy_txt.call_count == 0  # text unchanged
        assert spy_sub.call_count == 0  # subtitle unchanged

        for _ in range(100):
            card.set_value("0.3 µA", "Live", color="#fbbf24")
        assert spy_css.call_count == 1  # zero extra CSS re-parses
        assert spy_txt.call_count == 0
        assert spy_sub.call_count == 0

        card.set_value("1.2 µA", "Live", color="#fbbf24")
        assert spy_txt.call_count == 1
        assert spy_css.call_count == 1  # same color -> still no CSS re-parse
    card.close()


def test_capture_toggle_has_disabled_style_and_state_gating(qt_app, monkeypatch, tmp_path: Path):
    """Disconnected controls must be disabled AND visibly styled as disabled."""
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)

    win = MainWindow(AppSettings(theme="dark"), force_mock=True)
    win._logger._sessions_dir = tmp_path / "sessions"
    win.show()
    try:
        # Cold disconnected startup
        assert not win.dut_power_switch.isEnabled()
        assert not win.capture_toggle_btn.isEnabled()
        assert not win.start_btn.isEnabled()
        assert ":disabled" in win.capture_toggle_btn.styleSheet()

        # Connect -> both manual controls become enabled
        _wait_until(qt_app, lambda: win.port_combo.count() > 0, desc="port scan")
        win.connect_btn.click()
        _wait_until(qt_app, lambda: win._engine.state == SimulationState.READY, desc="READY")
        assert win.dut_power_switch.isEnabled()
        assert win.capture_toggle_btn.isEnabled()

        # Disconnect -> both lock back down cleanly
        win.disconnect_btn.click()
        _wait_until(qt_app, lambda: win._engine.state == SimulationState.DISCONNECTED, desc="DISCONNECTED")
        assert not win.dut_power_switch.isEnabled()
        assert not win.capture_toggle_btn.isEnabled()
    finally:
        win.close()
        _pump(qt_app, 0.05)


def test_plot_timer_does_not_starve_single_shot_timers(qt_app, monkeypatch, tmp_path: Path):
    """Periodic plot timer must stay CoarseTimer so single-shot pre-trigger timers never starve."""
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)

    win = MainWindow(AppSettings(theme="dark"), force_mock=True)
    win._logger._sessions_dir = tmp_path / "sessions"
    try:
        assert win._plot_timer.timerType() != Qt.TimerType.PreciseTimer
        assert 30 <= win._plot_fps <= 60
        assert win._dut_enable_timer.isSingleShot() is True
        assert win._dut_enable_timer.timerType() == Qt.TimerType.PreciseTimer
    finally:
        win.close()
        _pump(qt_app, 0.05)


def test_ui_stays_responsive_under_dense_noise_and_1080p_all_view(qt_app, monkeypatch, tmp_path: Path):
    """Toggle switch, Start/Stop, and Emergency Off must stay instant under 50k dense noise points at 1080p."""
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)

    win = MainWindow(AppSettings(theme="dark"), force_mock=True)
    win._logger._sessions_dir = tmp_path / "sessions"
    win.resize(1920, 1080)
    win.show()
    try:
        _wait_until(qt_app, lambda: win.port_combo.count() > 0, desc="port scan")
        win.connect_btn.click()
        _wait_until(qt_app, lambda: win._engine.state == SimulationState.READY, desc="READY")

        # Start manual capture and switch to full "All" view
        win.capture_toggle_btn.click()
        assert win._manual_logging_active is True
        win.plots.set_time_window(None)

        # Inject 50 batches x 1,000 samples of dense 0.3 uA floor noise (mirrors screenshot freeze scenario)
        rng = np.random.default_rng(7)
        refresh_times_ms: list[float] = []
        for idx in range(50):
            noise = np.maximum(-0.15, rng.normal(0.3, 0.2, size=1000))
            t_start = idx * 0.01
            win.plots.append_batch(
                elapsed_end_s=t_start + 0.01,
                voltage_v=3.3,
                samples_ua=noise,
                mean_current_ua=float(np.mean(noise)),
                max_current_ua=float(np.max(noise)),
                soc_percent=100.0,
                consumed_mah=0.0,
                digital_samples=np.zeros(1000, dtype=np.uint8),
                batch_dt_s=0.01,
                t_start_override=t_start,
            )
            t0 = time.perf_counter()
            win.plots.refresh(respect_pacing=True)
            refresh_times_ms.append((time.perf_counter() - t0) * 1000.0)

        # Steady-state plot refresh must stay lightweight
        assert np.median(refresh_times_ms) < 25.0, f"Median refresh too slow: {np.median(refresh_times_ms):.1f} ms"

        # Enable power output toggle switch responds promptly even while capturing dense noise
        win.dut_power_switch.click()
        on_latency = _wait_until(qt_app, lambda: win._last_hw_status.dut_power_on is True, timeout_s=1.0, desc="DUT ON")
        assert on_latency < 0.75

        # Stop freezes capture immediately AND requests PPK2 stop_measuring while DUT stays ON
        win.capture_toggle_btn.click()
        assert win._manual_logging_active is False
        frozen_n = len(win.plots._wf_t)
        _pump(qt_app, 0.15)
        assert len(win.plots._wf_t) == frozen_n
        assert "STOP_MEASURING" in win.cmd_log_edit.toPlainText()

        # Emergency Power Off always turns DUT OFF promptly
        win.emergency_btn.click()
        off_latency = _wait_until(
            qt_app, lambda: win._last_hw_status.dut_power_on is False, timeout_s=1.0, desc="Emergency OFF"
        )
        assert off_latency < 0.75
    finally:
        win.close()
        _pump(qt_app, 0.05)


def test_visible_window_switches_ma_to_ua_and_formats_readings_independently(qt_app):
    """Viewing a 0.7 uA region after a 176 mA boot spike must switch graph Y-axis and small stats to uA."""
    from gui.plots import TelemetryPlotsWidget
    from gui.theme import get_palette

    plots = TelemetryPlotsWidget(get_palette("dark"))
    for i in range(100):
        t = i * 0.1
        i_ua = 176_000.0 if i == 2 else 0.7
        plots.append_point(t, 3.3, i_ua, 100.0, i * 0.0001)
    plots.refresh(force=True)
    # Full view contains 176 mA spike -> graph is in mA, max is in mA
    assert plots.current_unit == "mA"
    assert plots._win_max_lbl.text().endswith("mA")

    # Pan into quiet floor (t = 5.0 .. 9.5 s, max 0.7 uA) -> graph switches automatically to uA!
    plots._overview_region.setRegion((5.0, 9.5))
    assert plots.current_unit == "uA"
    y_lo, y_hi = plots.current_plot.viewRange()[1]
    assert y_lo == pytest.approx(0.0, abs=1e-6)
    assert y_hi >= 0.7

    # Pan back over the 176 mA boot spike -> switches back to mA automatically!
    plots._overview_region.setRegion((0.0, 1.0))
    assert plots.current_unit == "mA"

    # Quiet SEL region formats in uA even while overall WIN max stays in mA
    plots._on_shift_drag_selection(5.0, 9.5)
    assert plots._sel_avg_lbl.text().endswith("µA")
    assert plots._sel_max_lbl.text().endswith("µA")
    assert plots._win_max_lbl.text().endswith("mA")
    plots.close()


def test_restart_manual_capture_resets_follow_live_and_sample_counter(qt_app, monkeypatch, tmp_path: Path):
    """Stop -> Start again must always restart streaming, re-enable follow_live, and handle counter reset."""
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)

    from hardware.base import MeasurementBatch

    win = MainWindow(AppSettings(theme="dark"), force_mock=True)
    win._logger._sessions_dir = tmp_path / "sessions"
    try:
        _wait_until(qt_app, lambda: win.port_combo.count() > 0, desc="port scan")
        win.connect_btn.click()
        _wait_until(qt_app, lambda: win._engine.state == SimulationState.READY, desc="READY")

        # 1. Start capture, enable DUT power, simulate user panning away (_follow_live=False)
        win.capture_toggle_btn.click()
        _wait_until(qt_app, lambda: len(win.plots._wf_t) > 0, desc="first capture points")
        win.dut_power_switch.click()
        _wait_until(qt_app, lambda: win._last_hw_status.dut_power_on is True, desc="DUT ON")
        win.plots._follow_live = False

        # 2. Stop capture, then IMMEDIATELY restart capture (even while status.measuring may still be True)
        win.capture_toggle_btn.click()
        assert win._manual_logging_active is False
        win.capture_toggle_btn.click()
        assert win._manual_logging_active is True
        assert win.plots._follow_live is True
        assert "Stop" in win.capture_toggle_btn.text()

        # 3. Simulate stale high sample_start_index tail followed by fresh counter reset at 0
        now_m = time.monotonic()
        stale_batch = MeasurementBatch(
            timestamp_monotonic=now_m,
            wall_time_iso="2026-12-23T00:00:00+00:00",
            samples_ua=(10.0, 10.0),
            mean_current_ua=10.0,
            min_current_ua=10.0,
            max_current_ua=10.0,
            sample_count=2,
            voltage_setpoint_mv=3300,
            dut_power_on=True,
            is_simulated=True,
            sample_rate_hz=100_000.0,
            samples_ua_np=np.array([10.0, 10.0], dtype=np.float64),
            digital_samples_np=np.zeros(2, dtype=np.uint8),
            sample_start_index=500_000,
        )
        win._on_measurement_received(stale_batch)
        assert win._live_sample_origin_idx == 500_000

        fresh_batch_1 = MeasurementBatch(
            timestamp_monotonic=now_m + 0.01,
            wall_time_iso="2026-12-23T00:00:00+00:00",
            samples_ua=(1500.0, 1600.0),
            mean_current_ua=1550.0,
            min_current_ua=1500.0,
            max_current_ua=1600.0,
            sample_count=1000,
            voltage_setpoint_mv=3300,
            dut_power_on=True,
            is_simulated=True,
            sample_rate_hz=100_000.0,
            samples_ua_np=np.full(1000, 1550.0, dtype=np.float64),
            digital_samples_np=np.zeros(1000, dtype=np.uint8),
            sample_start_index=0,
        )
        fresh_batch_2 = MeasurementBatch(
            timestamp_monotonic=now_m + 0.02,
            wall_time_iso="2026-12-23T00:00:00+00:00",
            samples_ua=(1550.0, 1650.0),
            mean_current_ua=1600.0,
            min_current_ua=1550.0,
            max_current_ua=1650.0,
            sample_count=1000,
            voltage_setpoint_mv=3300,
            dut_power_on=True,
            is_simulated=True,
            sample_rate_hz=100_000.0,
            samples_ua_np=np.full(1000, 1600.0, dtype=np.float64),
            digital_samples_np=np.zeros(1000, dtype=np.uint8),
            sample_start_index=1000,
        )
        win._on_measurement_received(fresh_batch_1)
        win._on_measurement_received(fresh_batch_2)
        win.plots.refresh(force=True)

        assert win._live_sample_origin_idx == 0
        wf_t = win.plots._wf_t.view()
        assert wf_t.size > 0
        assert float(wf_t[-1]) > float(wf_t[0])
        assert float(wf_t[-1]) >= 0.019
    finally:
        win.close()
        _pump(qt_app, 0.05)


def test_kpi_current_does_not_flicker_stale_value_when_dut_off_during_capture(qt_app, monkeypatch, tmp_path: Path):
    """Turning DUT OFF while manual capture is active must show live DUT-OFF floor without reverting to old 755 uA."""
    monkeypatch.setattr(QMessageBox, "warning", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "critical", lambda *a, **k: QMessageBox.StandardButton.Ok)
    monkeypatch.setattr(QMessageBox, "information", lambda *a, **k: QMessageBox.StandardButton.Ok)

    from hardware.base import MeasurementBatch

    win = MainWindow(AppSettings(theme="dark"), force_mock=True)
    win._logger._sessions_dir = tmp_path / "sessions"
    try:
        _wait_until(qt_app, lambda: win.port_combo.count() > 0, desc="port scan")
        win.connect_btn.click()
        _wait_until(qt_app, lambda: win._engine.state == SimulationState.READY, desc="READY")
        win.capture_toggle_btn.click()
        assert win._manual_logging_active is True

        # Active DUT ON batch -> engine stores 755.0 uA
        now_m = time.monotonic()
        win._last_hw_status.dut_power_on = True
        on_batch = MeasurementBatch(
            timestamp_monotonic=now_m,
            wall_time_iso="2026-12-25T00:00:00+00:00",
            samples_ua=(755.0, 755.0),
            mean_current_ua=755.0,
            min_current_ua=755.0,
            max_current_ua=755.0,
            sample_count=2,
            voltage_setpoint_mv=3300,
            dut_power_on=True,
            is_simulated=True,
            sample_rate_hz=100_000.0,
            samples_ua_np=np.array([755.0, 755.0], dtype=np.float64),
            digital_samples_np=np.zeros(2, dtype=np.uint8),
            sample_start_index=0,
        )
        win._on_measurement_received(on_batch)

        # Now turn DUT OFF while capture stays active; receive 0.3 uA floor batch
        win._last_hw_status.dut_power_on = False
        off_batch = MeasurementBatch(
            timestamp_monotonic=now_m + 0.2,
            wall_time_iso="2026-12-25T00:00:00+00:00",
            samples_ua=(0.3, 0.3),
            mean_current_ua=0.3,
            min_current_ua=0.3,
            max_current_ua=0.3,
            sample_count=2,
            voltage_setpoint_mv=3300,
            dut_power_on=False,
            is_simulated=True,
            sample_rate_hz=100_000.0,
            samples_ua_np=np.array([0.3, 0.3], dtype=np.float64),
            digital_samples_np=np.zeros(2, dtype=np.uint8),
            sample_start_index=2,
        )
        win._on_measurement_received(off_batch)
        assert win.kpi_current._last_value == "0.3 µA"
        assert "DUT OFF" in win.kpi_current._last_subtitle

        # Periodic _sim_timer -> _render_snapshot MUST NOT revert KPI back to stale 755.0 uA!
        win._render_snapshot(win._engine.snapshot())
        assert win.kpi_current._last_value == "0.3 µA"
        assert "DUT OFF" in win.kpi_current._last_subtitle
    finally:
        win.close()
        _pump(qt_app, 0.05)
