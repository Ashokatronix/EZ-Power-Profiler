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


def test_discharge_curves_retain_full_run_past_rolling_buffer(qt_app):
    """Setpoint/SOC/Capacity curves must stay drawn from t=0 to now even after deque overflow."""
    from gui.plots import TelemetryPlotsWidget
    from gui.theme import get_palette

    max_pts = 50
    plots = TelemetryPlotsWidget(get_palette("dark"), max_points=max_pts)

    # Push far more than max_pts samples (simulating >40s at >100 batches/s)
    total = 250
    for i in range(total):
        t = i * 0.5
        v = 3.1 - (i / total) * 1.0
        plots.append_point(
            elapsed_s=t,
            voltage_v=v,
            current_ua=150.0,
            soc_percent=100.0 * (1.0 - i / total),
            consumed_mah=i * 0.01,
        )
    plots.refresh()

    # Rolling live buffer is capped to max_pts, dropping early points
    assert len(plots._t_vals) == max_pts
    assert plots._t_vals[0] > 0.0

    # Full-run discharge curves MUST still span from t=0.0 to the latest timestamp
    last_t = (total - 1) * 0.5
    vx, vy = plots._voltage_curve.getData()
    sx, _ = plots._soc_curve.getData()
    cx, _ = plots._capacity_curve.getData()
    assert vx is not None and len(vx) <= max_pts
    assert vx[0] == pytest.approx(0.0)
    assert vx[-1] == pytest.approx(last_t)
    assert vy[0] == pytest.approx(3.1)
    assert sx[0] == pytest.approx(0.0)
    assert sx[-1] == pytest.approx(last_t)
    assert cx[0] == pytest.approx(0.0)
    assert cx[-1] == pytest.approx(last_t)

    # Clearing live data also clears full-run curve history
    plots.clear_live_data()
    assert len(plots._curve_t_vals) == 0
    assert plots._curve_min_dt_s == pytest.approx(0.25)
    plots.close()


def test_overview_preview_batch_smoothness_and_shift_selection_stats(qt_app):
    """Verify fixed rate label, peak-preserving batch waveform, overview sync, and exact WIN/SEL stats."""
    import numpy as np
    from gui.plots import TelemetryPlotsWidget
    from gui.theme import get_palette

    plots = TelemetryPlotsWidget(get_palette("dark"))

    # Fixed-width monospace rate label prevents 1s/5s/10s buttons from shifting
    assert plots.rate_lbl.minimumWidth() == plots.rate_lbl.maximumWidth()
    assert plots.rate_lbl.width() >= 100

    # Feed 20 batches of 20ms each (0.4s total):
    # - First 0.2s is quiet sleep (10 uA)
    # - Last 0.2s has a brief 5000 uA burst inside each batch (mean = 500 uA, max = 5000 uA)
    for idx in range(20):
        t_end = (idx + 1) * 0.02
        is_burst = idx >= 10
        raw = np.full(200, 10.0, dtype=np.float64)
        dig = np.zeros(200, dtype=np.uint8)
        if is_burst:
            raw[80:100] = 5000.0
            dig[80:100] = 0b01
        mean_i = float(np.mean(raw))
        max_i = float(np.max(raw))
        plots.append_batch(
            elapsed_end_s=t_end,
            voltage_v=3.0,
            samples_ua=tuple(raw.tolist()),
            mean_current_ua=mean_i,
            max_current_ua=max_i,
            soc_percent=100.0 - idx * 0.1,
            consumed_mah=idx * 0.001,
            digital_samples=tuple(dig.tolist()),
            batch_dt_s=0.02,
        )
    plots.refresh()

    # Waveform must have far more than 20 points (smooth intra-batch detail, spike preserved)
    wf_t = plots._wf_t.view()
    wf_i = plots._wf_i.view()
    assert wf_t.size > 100
    assert float(np.max(wf_i)) == pytest.approx(5000.0)
    assert np.all(np.diff(wf_t) >= 0.0)

    # Overview preview curve is populated
    ov_x, _ = plots._overview_curve.getData()
    assert ov_x is not None and len(ov_x) > 0
    assert plots._overview_region.isVisible()

    # Dragging/updating overview gray box pans main plot & disables live follow
    plots._overview_region.setRegion((0.05, 0.25))
    assert plots._follow_live is False
    x_lo, x_hi = plots.current_plot.viewRange()[0]
    assert x_lo == pytest.approx(0.05, abs=0.02)
    assert x_hi == pytest.approx(0.25, abs=0.02)

    # Shift+Drag selection over quiet first half -> SEL avg ~10 uA, while WIN covers complete capture (>200 uA)
    plots._on_shift_drag_selection(0.02, 0.18)
    assert plots._selection_region.isVisible()
    assert "Δ" in plots._sel_hdr.text()
    # SEL should be much smaller than overall WIN avg (quiet slice vs full run with 5000 uA bursts)
    sel_avg_txt = plots._sel_avg_lbl.text()
    win_avg_txt = plots._win_avg_lbl.text()
    assert sel_avg_txt != "--" and win_avg_txt != "--"
    assert sel_avg_txt != win_avg_txt

    # Clicking "All" restores full range and live follow
    plots.set_time_window(None)
    assert plots._follow_live is True
    plots.close()


def test_numpy_ppk2_decoder_matches_ppk2_api_and_display_toggles(qt_app):
    """Vectorized PPK2 NumPy decoder must match ppk2-api calibration math and preserve frame alignment."""
    import numpy as np
    from ppk2_api.ppk2_api import PPK2_API
    from hardware.ppk2_controller import PPK2Controller
    from gui.plots import TelemetryPlotsWidget
    from gui.theme import get_palette

    # Construct a lightweight fake PPK2_API object (no serial port needed)
    fake_api = object.__new__(PPK2_API)
    fake_api.modifiers = {
        "R": {"0": 1031.64, "1": 101.65, "2": 10.15, "3": 0.94, "4": 0.043},
        "GS": {"0": 1.0, "1": 1.0, "2": 1.0, "3": 1.0, "4": 1.0},
        "GI": {"0": 1.0, "1": 1.0, "2": 1.0, "3": 1.0, "4": 1.0},
        "O": {"0": 10.0, "1": 5.0, "2": 2.0, "3": 1.0, "4": 0.0},
        "S": {"0": 0.0, "1": 0.0, "2": 0.0, "3": 0.0, "4": 0.0},
        "I": {"0": 0.0, "1": 0.0, "2": 0.0, "3": 0.0, "4": 0.0},
        "UG": {"0": 1.0, "1": 1.0, "2": 1.0, "3": 1.0, "4": 1.0},
    }
    fake_api.adc_mult = 1.8 / 163840.0
    fake_api.current_vdd = 3000
    fake_api.MEAS_ADC = {"mask": 0x3FFF, "pos": 0}
    fake_api.MEAS_RANGE = {"mask": 0x7 << 14, "pos": 14}
    fake_api.MEAS_LOGIC = {"mask": 0xFF << 24, "pos": 24}
    fake_api.rolling_avg = None
    fake_api.rolling_avg4 = None
    fake_api.prev_range = None
    fake_api.consecutive_range_samples = 0
    fake_api.spike_filter_alpha = 0.18
    fake_api.spike_filter_alpha5 = 0.06
    fake_api.spike_filter_samples = 3
    fake_api.after_spike = 0
    fake_api.remainder = {"sequence": b"", "len": 0}

    words = np.array(
        [
            (1200 & 0x3FFF) | (1 << 14) | (0b00000011 << 24),
            (1250 & 0x3FFF) | (1 << 14) | (0b00000001 << 24),
            (1300 & 0x3FFF) | (1 << 14) | (0b00000000 << 24),
            (2500 & 0x3FFF) | (2 << 14) | (0b00000100 << 24),
            (2400 & 0x3FFF) | (2 << 14) | (0b00000100 << 24),
            (2300 & 0x3FFF) | (2 << 14) | (0b00000100 << 24),
            (2200 & 0x3FFF) | (2 << 14) | (0b00000000 << 24),
        ],
        dtype="<u4",
    )
    raw = words.tobytes()

    ref_samples, ref_dig = fake_api.get_samples(raw)

    ctrl = PPK2Controller()
    ctrl._ppk2 = fake_api
    ctrl._voltage_mv = 3000
    # Split across an unaligned byte boundary to verify leftover frame buffering
    s1, d1 = ctrl._decode_raw_numpy(raw[:10])
    s2, d2 = ctrl._decode_raw_numpy(raw[10:])
    got_s = np.concatenate([s1, s2])
    got_d = np.concatenate([d1, d2])

    assert len(got_s) == len(ref_samples)
    assert np.allclose(got_s, np.array(ref_samples, dtype=np.float64), rtol=1e-6, atol=1e-6)
    assert list(got_d.tolist()) == list(ref_dig)

    # Display toggles: Minimap and Digital master toggle
    plots = TelemetryPlotsWidget(get_palette("dark"))
    plots.minimap_btn.click()
    assert plots._show_minimap is False
    plots.minimap_btn.click()
    assert plots._show_minimap is True
    plots.dig_master_btn.click()
    assert plots._show_digital_strip is False
    assert not plots._dig_buttons[0].isEnabled()
    plots.dig_master_btn.click()
    assert plots._show_digital_strip is True
    assert plots._dig_buttons[0].isEnabled()
    assert 0.1 in plots._window_buttons  # 100ms preset present
    plots.close()


def test_peak_envelope_preserves_chronological_extrema_order():
    """Peak-preserving downsampling must emit (min, max) in true time order without backward zigzags."""
    import numpy as np
    from gui.plots import _downsample_peak_envelope

    t = np.linspace(0.0, 1.0, 20)
    # First half: high peak early (idx 1), low valley late (idx 8)
    # Second half: low valley early (idx 11), high peak late (idx 18)
    y = np.array([
        1.0, 99.0, 2.0, 2.0, 2.0, 2.0, 2.0, 2.0, -5.0, 2.0,
        2.0, -4.0, 2.0, 2.0, 2.0, 2.0, 2.0, 2.0, 88.0, 1.0,
    ])
    t_out, y_out, _ = _downsample_peak_envelope(t, y, max_points=4)
    assert np.all(np.diff(t_out) >= 0.0)
    # First bucket must emit max (99.0) BEFORE min (-5.0)
    assert y_out[0] == pytest.approx(99.0)
    assert y_out[1] == pytest.approx(-5.0)
    # Second bucket must emit min (-4.0) BEFORE max (88.0)
    assert y_out[2] == pytest.approx(-4.0)
    assert y_out[3] == pytest.approx(88.0)


def test_visible_window_y_autoscale_zero_floor_lock_and_x_only_pan(qt_app):
    """Current plot must auto-scale Y to the visible window peak, keep floor at 0 when >= 0, respect Lock Y, and pan X only."""
    from gui.plots import TelemetryPlotsWidget
    from gui.theme import get_palette

    plots = TelemetryPlotsWidget(get_palette("dark"))

    # Mouse drag moves left/right only (X enabled, Y disabled)
    vb = plots.current_plot.getViewBox()
    assert vb.state["mouseEnabled"] == [True, False]

    # Early huge spike (200 mA), later quiet section (10 mA max) — all non-negative
    for i in range(100):
        t = i * 0.1
        i_ua = 200_000.0 if i == 5 else 10_000.0
        plots.append_point(t, 3.0, i_ua, 100.0 - i * 0.1, i * 0.01)
    plots.refresh()

    # Full view sees 200 mA spike, floor pinned at 0.0
    y_lo, y_hi = plots.current_plot.viewRange()[1]
    assert y_lo == pytest.approx(0.0, abs=1e-6)
    assert y_hi == pytest.approx(216.0, rel=0.02)

    # Pan preview window to quiet second half (t=5..9.9s) -> Y scales down to ~10.8 mA, floor stays 0.0!
    plots._overview_region.setRegion((5.0, 9.5))
    y_lo_q, y_hi_q = plots.current_plot.viewRange()[1]
    assert y_lo_q == pytest.approx(0.0, abs=1e-6)
    assert y_hi_q == pytest.approx(10.8, rel=0.05)

    # Lock Y freezes range even when panning back over the 200 mA spike
    plots.lock_y_btn.click()
    plots._overview_region.setRegion((0.0, 2.0))
    y_lo_l, y_hi_l = plots.current_plot.viewRange()[1]
    assert y_lo_l == pytest.approx(y_lo_q, abs=1e-6)
    assert y_hi_l == pytest.approx(y_hi_q, abs=1e-6)

    # Unlocking Y immediately re-scales to the visible 200 mA peak
    plots.lock_y_btn.click()
    y_lo_u, y_hi_u = plots.current_plot.viewRange()[1]
    assert y_hi_u == pytest.approx(216.0, rel=0.02)

    # Negative sample allows Y lower bound below 0
    plots.clear_live_data()
    plots.append_point(0.0, 3.0, -500.0, 100.0, 0.0)
    plots.append_point(1.0, 3.0, 500.0, 100.0, 0.0)
    plots.refresh()
    y_lo_n, _ = plots.current_plot.viewRange()[1]
    assert y_lo_n < 0.0
    plots.close()
