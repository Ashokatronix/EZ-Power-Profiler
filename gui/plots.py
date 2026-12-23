"""Minimal nRF Power Profiler v4.4.1-inspired PyQtGraph workspace.

Tab 1 — DATA LOGGER (hero Current chart + drag-selection stats + D0–D7 logic channels)
Tab 2 — DISCHARGE CURVES (Voltage vs Time w/ reference curve + SOC vs Time + Consumed Capacity)

Supports:
- Smart auto-scaling units (µA ↔ mA at 1 mA; µAh ↔ mAh at 1 mAh)
- Window & drag-Selection statistics (average, max, min, time Δt, charge, energy mWh)
- Quick time-window presets (1s, 5s, 10s, 30s, 1min, All)
- Lock Y-axis toggle
- Relative vs. Absolute wall-clock X-axis timestamps
- 8 digital logic channels (D0–D7) toggled individually
- Reset / Fit Graphs
"""

from __future__ import annotations

import math
import time
from collections import deque
from datetime import datetime
from typing import Optional

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from battery.profile_manager import NormalizedCurve
from config.settings import MAX_GUI_PLOT_POINTS
from gui.live_current_canvas import LiveCurrentCanvas, LiveLogicStrip, LiveOverviewStrip
from gui.theme import ThemePalette
from gui.widgets import format_charge, format_current

pg.setConfigOptions(antialias=False, useOpenGL=False)

LOGIC_CHANNEL_COLORS: tuple[str, ...] = (
    "#38bdf8",  # D0 - Sky Blue
    "#22c55e",  # D1 - Emerald
    "#f59e0b",  # D2 - Amber
    "#a78bfa",  # D3 - Violet
    "#f43f5e",  # D4 - Rose
    "#14b8a6",  # D5 - Teal
    "#e879f9",  # D6 - Fuchsia
    "#94a3b8",  # D7 - Slate
)


class _AbsoluteTimeAxis(pg.AxisItem):
    """Formats elapsed-seconds ticks as either relative (s) or absolute wall-clock HH:MM:SS."""

    def __init__(self, orientation: str = "bottom") -> None:
        super().__init__(orientation=orientation)
        self.absolute_mode = False
        self.epoch_start_s: float = time.time()

    def tickStrings(self, values, scale, spacing):  # noqa: N802 (Qt API)
        if not self.absolute_mode:
            return super().tickStrings(values, scale, spacing)
        out = []
        for val in values:
            try:
                ts = self.epoch_start_s + float(val)
                out.append(datetime.fromtimestamp(ts).strftime("%H:%M:%S"))
            except (OverflowError, OSError, ValueError):
                out.append("")
        return out


class _CurrentViewBox(pg.ViewBox):
    """ViewBox supporting Shift+Left-Drag selection and notifying on manual pan/zoom."""

    selection_dragged = Signal(float, float)
    user_panned_or_zoomed = Signal()

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._shift_selecting = False
        self._drag_start_x = 0.0

    def mouseDragEvent(self, ev, axis=None):  # noqa: N802 (Qt/PyQtGraph API)
        is_shift_left = (
            ev.button() == Qt.MouseButton.LeftButton
            and bool(ev.modifiers() & Qt.KeyboardModifier.ShiftModifier)
        )
        if is_shift_left or self._shift_selecting:
            ev.accept()
            if ev.isStart():
                self._shift_selecting = True
                self._drag_start_x = float(self.mapSceneToView(ev.buttonDownScenePos()).x())
            cur_x = float(self.mapSceneToView(ev.scenePos()).x())
            lo, hi = (self._drag_start_x, cur_x) if self._drag_start_x <= cur_x else (cur_x, self._drag_start_x)
            self.selection_dragged.emit(lo, hi)
            if ev.isFinish():
                self._shift_selecting = False
            return
        self.user_panned_or_zoomed.emit()
        super().mouseDragEvent(ev, axis=axis)

    def wheelEvent(self, ev, axis=None):  # noqa: N802 (Qt/PyQtGraph API)
        self.user_panned_or_zoomed.emit()
        super().wheelEvent(ev, axis=axis)


class _FloatArrayBuffer:
    """Compact growable NumPy float64 buffer with O(1) slice view and peak-preserving compaction."""

    def __init__(self, initial_capacity: int = 4096, max_points: int = 200_000) -> None:
        self._max_points = max(16, int(max_points))
        self._buf = np.empty(max(16, initial_capacity), dtype=np.float64)
        self._n = 0

    def __len__(self) -> int:
        return self._n

    def clear(self) -> None:
        self._n = 0

    def view(self) -> np.ndarray:
        return self._buf[: self._n]

    def _ensure_capacity(self, needed: int) -> None:
        if needed <= self._buf.size:
            return
        new_cap = min(max(needed, self._buf.size * 2), max(needed, self._max_points))
        new_buf = np.empty(new_cap, dtype=np.float64)
        new_buf[: self._n] = self._buf[: self._n]
        self._buf = new_buf

    def append(self, value: float) -> None:
        self._ensure_capacity(self._n + 1)
        self._buf[self._n] = value
        self._n += 1

    def extend(self, values: np.ndarray) -> None:
        m = int(values.size)
        if m == 0:
            return
        self._ensure_capacity(self._n + m)
        self._buf[self._n : self._n + m] = values
        self._n += m

    def replace_with(self, values: np.ndarray) -> None:
        m = int(values.size)
        if m > self._buf.size:
            self._buf = np.empty(max(m, 16), dtype=np.float64)
        self._buf[:m] = values
        self._n = m


def _downsample_peak_envelope(
    t_arr: np.ndarray,
    y_arr: np.ndarray,
    max_points: int,
    dig_arr: Optional[np.ndarray] = None,
) -> tuple[np.ndarray, np.ndarray, Optional[np.ndarray]]:
    """Downsample arrays to <= max_points using a chronological peak-preserving min/max envelope."""
    n = int(t_arr.size)
    if n <= max_points or max_points < 4:
        return t_arr, y_arr, dig_arr
    buckets = max_points // 2
    step = n // buckets
    if step < 2:
        return t_arr, y_arr, dig_arr
    usable = buckets * step
    t_trim = t_arr[:usable].reshape(buckets, step)
    y_trim = y_arr[:usable].reshape(buckets, step)
    rows = np.arange(buckets)
    if np.all(np.isfinite(y_trim)):
        idx_min = np.argmin(y_trim, axis=1)
        idx_max = np.argmax(y_trim, axis=1)
    else:
        safe_min = np.where(np.isfinite(y_trim), y_trim, np.inf)
        safe_max = np.where(np.isfinite(y_trim), y_trim, -np.inf)
        idx_min = np.argmin(safe_min, axis=1)
        idx_max = np.argmax(safe_max, axis=1)
    val_min = y_trim[rows, idx_min]
    val_max = y_trim[rows, idx_max]
    t_min = t_trim[rows, idx_min]
    t_max = t_trim[rows, idx_max]
    # Emit each bucket's min and max in true chronological order (prevents diagonal sawtooth slashes)
    min_first = idx_min <= idx_max
    t_out = np.empty(buckets * 2, dtype=np.float64)
    y_out = np.empty(buckets * 2, dtype=np.float64)
    t_out[0::2] = np.where(min_first, t_min, t_max)
    t_out[1::2] = np.where(min_first, t_max, t_min)
    y_out[0::2] = np.where(min_first, val_min, val_max)
    y_out[1::2] = np.where(min_first, val_max, val_min)
    d_out: Optional[np.ndarray] = None
    if dig_arr is not None and dig_arr.size >= usable:
        d_trim = dig_arr[:usable].reshape(buckets, step)
        d_or = np.bitwise_or.reduce(d_trim, axis=1)
        d_out = np.repeat(d_or, 2)
    return t_out, y_out, d_out


def _stat_label(title: str, parent: QWidget) -> tuple[QWidget, QLabel]:
    box = QFrame(parent)
    box.setProperty("role", "kpi_card")
    lay = QVBoxLayout(box)
    lay.setContentsMargins(5, 2, 5, 2)
    lay.setSpacing(0)
    val_lbl = QLabel("--", box)
    val_lbl.setStyleSheet("font-size: 11px; font-weight: 700;")
    val_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    t_lbl = QLabel(title, box)
    t_lbl.setProperty("role", "muted")
    t_lbl.setStyleSheet("font-size: 8px;")
    t_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
    lay.addWidget(val_lbl)
    lay.addWidget(t_lbl)
    return box, val_lbl


class TelemetryPlotsWidget(QWidget):
    """Two-tab visualization workspace inspired by Nordic Power Profiler v4.4.1."""

    def __init__(self, palette: ThemePalette, max_points: int = MAX_GUI_PLOT_POINTS, parent=None) -> None:
        super().__init__(parent)
        self._palette = palette
        self._max_points = max_points

        self._t_vals: deque[float] = deque(maxlen=max_points)
        self._v_vals: deque[float] = deque(maxlen=max_points)
        self._i_vals_ua: deque[float] = deque(maxlen=max_points)
        self._soc_vals: deque[float] = deque(maxlen=max_points)
        self._cap_vals_mah: deque[float] = deque(maxlen=max_points)
        self._dig_vals: deque[int] = deque(maxlen=max_points)

        # Full-run history for Discharge Curves tab (Voltage Setpoint, SOC, Capacity)
        # so the beginning of the curve is never evicted by the rolling live buffer.
        self._curve_t_vals: list[float] = []
        self._curve_v_vals: list[float] = []
        self._curve_soc_vals: list[float] = []
        self._curve_cap_vals_mah: list[float] = []
        self._curve_min_dt_s: float = 0.25

        self._max_wf_points = 400_000
        self._wf_t = _FloatArrayBuffer(initial_capacity=16384, max_points=self._max_wf_points)
        self._wf_i = _FloatArrayBuffer(initial_capacity=16384, max_points=self._max_wf_points)
        self._wf_dig_buf = np.empty(16384, dtype=np.uint8)
        self._wf_dig_n = 0
        self._peak_wf_i_abs: float = 0.0
        self._peak_cap_mah_abs: float = 0.0
        self._wf_dirty: bool = False
        self._last_aux_refresh_mono: float = 0.0
        self._last_logic_refresh_mono: float = 0.0
        self._last_unit_drawn: str = "uA"
        self._last_refresh_cost_ms: float = 0.0
        self._last_x_range_drawn: tuple[float, float] = (0.0, 0.0)
        self._last_y_range_drawn: tuple[float, float] = (0.0, 0.0)
        self._next_allowed_refresh_mono: float = 0.0

        # Exact batch-level series for accurate WINDOW (overall) & SELECTION stats
        self._max_stats_points = 100_000
        self._stats_t = _FloatArrayBuffer(initial_capacity=4096, max_points=self._max_stats_points)
        self._stats_i_mean = _FloatArrayBuffer(initial_capacity=4096, max_points=self._max_stats_points)
        self._stats_i_max = _FloatArrayBuffer(initial_capacity=4096, max_points=self._max_stats_points)
        self._stats_v = _FloatArrayBuffer(initial_capacity=4096, max_points=self._max_stats_points)

        self._current_unit: str = "uA"   # "uA" or "mA"
        self._charge_unit: str = "uAh"   # "uAh" or "mAh"
        self._lock_y_axis: bool = False
        self._time_window_s: Optional[float] = None  # None = show all
        self._follow_live: bool = True
        self._syncing_overview: bool = False
        self._show_digital_strip: bool = True
        self._show_minimap: bool = True
        self._active_digital_channels: set[int] = {0, 1}
        self._last_epoch_start_s: float = time.time()
        self._sample_rate_hz: float = 0.0

        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(4)

        self.tabs = QTabWidget(self)
        self.tabs.setDocumentMode(True)
        root.addWidget(self.tabs, stretch=1)

        # ================== TAB 1: DATA LOGGER (Hero View) ==================
        logger_tab = QWidget(self.tabs)
        logger_lay = QVBoxLayout(logger_tab)
        logger_lay.setContentsMargins(0, 4, 0, 0)
        logger_lay.setSpacing(5)

        # Minimal top control strip (inspired by nRF PP v4.4.1)
        toolbar = QHBoxLayout()
        toolbar.setSpacing(4)
        self.lock_y_btn = QPushButton("Lock Y", logger_tab)
        self.lock_y_btn.setCheckable(True)
        self.lock_y_btn.setProperty("role", "compact")
        self.lock_y_btn.setToolTip("Lock Y-axis range on the Current chart while inspecting waveforms.")
        toolbar.addWidget(self.lock_y_btn)

        self.rel_abs_btn = QPushButton("Relative", logger_tab)
        self.rel_abs_btn.setCheckable(True)
        self.rel_abs_btn.setProperty("role", "compact")
        self.rel_abs_btn.setToolTip("Toggle X-axis timestamps between Relative (elapsed s) and Absolute (HH:MM:SS).")
        toolbar.addWidget(self.rel_abs_btn)

        self.rate_lbl = QLabel("Rate: -- kS/s", logger_tab)
        self.rate_lbl.setProperty("role", "muted")
        self.rate_lbl.setFixedWidth(116)
        self.rate_lbl.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.rate_lbl.setStyleSheet(
            "font-family: 'Consolas', 'Cascadia Mono', 'Menlo', monospace; font-size: 10px; font-weight: 600;"
        )
        self.rate_lbl.setToolTip("Actual measured sample rate (Nordic PPK2 hardware rate: 100 kS/s)")
        toolbar.addWidget(self.rate_lbl)

        toolbar.addStretch()
        self._window_buttons: dict[Optional[float], QPushButton] = {}
        for label, secs in (
            ("100ms", 0.1),
            ("1s", 1.0),
            ("5s", 5.0),
            ("10s", 10.0),
            ("30s", 30.0),
            ("1min", 60.0),
            ("All", None),
        ):
            btn = QPushButton(label, logger_tab)
            btn.setProperty("role", "compact")
            btn.clicked.connect(lambda _checked=False, s=secs: self.set_time_window(s))
            toolbar.addWidget(btn)
            self._window_buttons[secs] = btn

        toolbar.addStretch()
        self.minimap_btn = QPushButton("Minimap", logger_tab)
        self.minimap_btn.setCheckable(True)
        self.minimap_btn.setChecked(True)
        self.minimap_btn.setProperty("role", "compact")
        self.minimap_btn.setToolTip("Show or hide the full-capture overview minimap below the graph.")
        self.minimap_btn.toggled.connect(self._on_toggle_minimap)
        toolbar.addWidget(self.minimap_btn)

        self.screenshot_btn = QPushButton("Screenshot", logger_tab)
        self.screenshot_btn.setProperty("role", "compact")
        self.screenshot_btn.setToolTip("Save the current Data Logger view as a PNG screenshot.")
        self.screenshot_btn.clicked.connect(self._on_save_screenshot)
        toolbar.addWidget(self.screenshot_btn)

        self.dig_master_btn = QPushButton("D:", logger_tab)
        self.dig_master_btn.setCheckable(True)
        self.dig_master_btn.setChecked(True)
        self.dig_master_btn.setProperty("role", "compact")
        self.dig_master_btn.setToolTip("Show or hide all digital logic channels (D0–D7).")
        self.dig_master_btn.toggled.connect(self._on_toggle_digital_strip)
        toolbar.addWidget(self.dig_master_btn)
        self._dig_buttons: dict[int, QPushButton] = {}
        for ch in range(8):
            b = QPushButton(str(ch), logger_tab)
            b.setCheckable(True)
            b.setChecked(ch in self._active_digital_channels)
            b.setProperty("role", "compact")
            b.setFixedWidth(24)
            b.setToolTip(f"Toggle digital logic channel D{ch}")
            b.toggled.connect(lambda checked, c=ch: self._toggle_digital_channel(c, checked))
            toolbar.addWidget(b)
            self._dig_buttons[ch] = b

        logger_lay.addLayout(toolbar)

        # Hero Current Plot — immediate-mode QPainter canvas for true 60 FPS rendering
        self.current_plot = LiveCurrentCanvas(
            palette=palette,
            title="Current Consumption vs Time  (Shift+Drag to select)",
            parent=logger_tab,
        )
        self.current_plot.selection_dragged.connect(self._on_shift_drag_selection)
        self.current_plot.user_panned_or_zoomed.connect(self._on_user_interacted_with_main_plot)
        self._current_x_axis = self.current_plot.getAxis("bottom")
        self._selection_region = self.current_plot.selection_region
        self._selection_region.sigRegionChanged.connect(self._recompute_selection_stats)
        self.current_plot.sigXRangeChanged.connect(self._on_current_x_range_changed)
        logger_lay.addWidget(self.current_plot, stretch=6)

        # Compact adaptive Digital Channels strip — immediate-mode QPainter, pixel-aligned with Current chart
        self._logic_x_axis = _AbsoluteTimeAxis("bottom")
        self.logic_plot = LiveLogicStrip(palette=palette, colors=LOGIC_CHANNEL_COLORS, parent=logger_tab)
        logger_lay.addWidget(self.logic_plot, stretch=0)
        self._update_logic_strip_geometry()

        # Whole-capture overview/preview strip — immediate-mode QPainter with draggable gray viewport box
        self.overview_plot = LiveOverviewStrip(palette=palette, parent=logger_tab)
        self._overview_curve = self.overview_plot.curve
        self._overview_region = self.overview_plot.region
        self._overview_region.sigRegionChanged.connect(self._on_overview_region_changed)
        logger_lay.addWidget(self.overview_plot, stretch=0)

        # Ultra-compact WINDOW | SELECTION Stats strip
        stats_row = QHBoxLayout()
        stats_row.setSpacing(6)

        win_box = QHBoxLayout()
        win_box.setSpacing(3)
        win_hdr = QLabel("WIN", logger_tab)
        win_hdr.setProperty("role", "muted")
        win_hdr.setStyleSheet("font-size: 9px; font-weight: 700; letter-spacing: 0.4px;")
        win_box.addWidget(win_hdr)
        for attr, title in (
            ("_win_avg_lbl", "avg"),
            ("_win_max_lbl", "max"),
            ("_win_time_lbl", "time"),
            ("_win_charge_lbl", "charge"),
            ("_win_energy_lbl", "energy"),
        ):
            w, lbl = _stat_label(title, logger_tab)
            setattr(self, attr, lbl)
            win_box.addWidget(w, stretch=1)
        stats_row.addLayout(win_box, stretch=1)

        sel_box = QHBoxLayout()
        sel_box.setSpacing(3)
        self._sel_hdr = QLabel("SEL", logger_tab)
        self._sel_hdr.setProperty("role", "muted")
        self._sel_hdr.setStyleSheet("font-size: 9px; font-weight: 700; letter-spacing: 0.4px;")
        self._sel_hdr.setFixedWidth(68)
        self.sel_select_all_btn = QPushButton("Select", logger_tab)
        self.sel_select_all_btn.setProperty("role", "compact")
        self.sel_select_all_btn.setToolTip("Show draggable selection window (or Shift+Drag directly on the chart).")
        self.sel_zoom_btn = QPushButton("Zoom", logger_tab)
        self.sel_zoom_btn.setProperty("role", "compact")
        self.sel_clear_btn = QPushButton("Clear", logger_tab)
        self.sel_clear_btn.setProperty("role", "compact")
        sel_box.addWidget(self._sel_hdr)
        for attr, title in (
            ("_sel_avg_lbl", "avg"),
            ("_sel_max_lbl", "max"),
            ("_sel_time_lbl", "time"),
            ("_sel_charge_lbl", "charge"),
            ("_sel_energy_lbl", "energy"),
        ):
            w, lbl = _stat_label(title, logger_tab)
            setattr(self, attr, lbl)
            sel_box.addWidget(w, stretch=1)
        sel_box.addWidget(self.sel_select_all_btn)
        sel_box.addWidget(self.sel_zoom_btn)
        sel_box.addWidget(self.sel_clear_btn)
        stats_row.addLayout(sel_box, stretch=1)
        logger_lay.addLayout(stats_row)

        self.tabs.addTab(logger_tab, "DATA LOGGER")

        # ================== TAB 2: DISCHARGE CURVES ==================
        curves_tab = QWidget(self.tabs)
        curves_lay = QGridLayout(curves_tab)
        curves_lay.setContentsMargins(0, 6, 0, 0)
        curves_lay.setSpacing(8)

        self.voltage_plot = pg.PlotWidget(title="Battery Voltage Setpoint vs Time")
        self.voltage_plot.setLabel("left", "Voltage", units="V")
        self.voltage_plot.setLabel("bottom", "Elapsed Time", units="s")
        self.voltage_plot.addLegend(offset=(8, 8))
        self._ref_curve = self.voltage_plot.plot(
            [], [],
            name="Reference Curve",
            pen=pg.mkPen(palette.ref_curve_line, width=2, style=Qt.PenStyle.DashLine),
        )
        self._voltage_curve = self.voltage_plot.plot(
            [], [],
            name="Setpoint",
            pen=pg.mkPen(palette.voltage_line, width=2.2),
        )
        self._position_marker = pg.ScatterPlotItem(
            size=10,
            pen=pg.mkPen("#ffffff", width=1.5),
            brush=pg.mkBrush(palette.danger),
        )
        self.voltage_plot.addItem(self._position_marker)

        self.soc_plot = pg.PlotWidget(title="Battery State of Charge vs Time")
        self.soc_plot.setLabel("left", "SOC", units="%")
        self.soc_plot.setLabel("bottom", "Elapsed Time", units="s")
        self.soc_plot.setYRange(0, 105)
        self._soc_curve = self.soc_plot.plot(
            [], [],
            pen=pg.mkPen(palette.soc_line, width=2.0),
        )

        self.capacity_plot = pg.PlotWidget(title="Accumulated Capacity Consumption vs Time")
        self.capacity_plot.setLabel("left", "Consumed", units="µAh")
        self.capacity_plot.setLabel("bottom", "Elapsed Time", units="s")
        self._capacity_curve = self.capacity_plot.plot(
            [], [],
            pen=pg.mkPen(palette.capacity_line, width=2.0),
        )

        curves_lay.addWidget(self.voltage_plot, 0, 0, 1, 2)
        curves_lay.addWidget(self.soc_plot, 1, 0)
        curves_lay.addWidget(self.capacity_plot, 1, 1)
        self.tabs.addTab(curves_tab, "DISCHARGE CURVES")

        self._plots = (
            self.voltage_plot,
            self.soc_plot,
            self.capacity_plot,
        )
        for p in self._plots:
            p.getAxis("left").enableAutoSIPrefix(False)

        # Toolbar signals
        self.lock_y_btn.toggled.connect(self._on_lock_y_toggled)
        self.rel_abs_btn.toggled.connect(self._on_rel_abs_toggled)
        self.sel_select_all_btn.clicked.connect(self._on_select_region_activate)
        self.sel_zoom_btn.clicked.connect(self._on_zoom_to_selection)
        self.sel_clear_btn.clicked.connect(self._on_clear_selection)

        self.tabs.currentChanged.connect(lambda _idx: self.refresh(force=True))
        self.apply_theme(palette)
        self._style_window_buttons()

    @property
    def current_unit(self) -> str:
        """Active display unit for current plot & KPIs: 'uA' or 'mA'."""
        return self._current_unit

    @property
    def charge_unit(self) -> str:
        """Active display unit for consumed charge plot & KPIs: 'uAh' or 'mAh'."""
        return self._charge_unit

    def _on_lock_y_toggled(self, checked: bool) -> None:
        self._lock_y_axis = bool(checked)
        self.current_plot.enableAutoRange(axis=pg.ViewBox.YAxis, enable=False)
        if not self._lock_y_axis:
            self._last_y_range_drawn = (float("nan"), float("nan"))
            self._auto_scale_visible_y()

    def _auto_scale_visible_y(self, x_lo: Optional[float] = None, x_hi: Optional[float] = None) -> None:
        """Auto-scale Current Y-axis to the peak within the visible X window (floor pinned at 0 if non-negative)."""
        if self._lock_y_axis:
            return
        wf_t = self._wf_t.view()
        wf_i = self._wf_i.view()
        if wf_t.size == 0 or wf_i.size == 0:
            return
        if x_lo is None or x_hi is None:
            vr_x = self.current_plot.viewRange()[0]
            x_lo, x_hi = float(vr_x[0]), float(vr_x[1])
        if not (math.isfinite(x_lo) and math.isfinite(x_hi) and x_hi > x_lo):
            return
        i0 = max(0, int(np.searchsorted(wf_t, x_lo, side="left")) - 1)
        i1 = min(int(wf_t.size), int(np.searchsorted(wf_t, x_hi, side="right")) + 1)
        if i1 <= i0:
            i0, i1 = 0, int(wf_t.size)
        slice_i = wf_i[i0:i1]
        finite = slice_i[np.isfinite(slice_i)]
        if finite.size == 0:
            return
        raw_min = float(np.min(finite))
        raw_max = float(np.max(finite))
        # Auto-switch graph Y-axis unit (µA <-> mA) based on the VISIBLE window peak
        vis_peak_ua = max(abs(raw_min), abs(raw_max))
        prev_unit = self._current_unit
        self._update_current_unit(vis_peak_ua)
        if self._current_unit != prev_unit:
            self._last_y_range_drawn = (float("nan"), float("nan"))
        scale = 1000.0 if self._current_unit == "mA" else 1.0
        y_min = raw_min / scale
        y_max = raw_max / scale
        min_span = 0.1 if self._current_unit == "mA" else 1.0
        if y_min >= 0.0:
            y_lo = 0.0
            y_hi = max(y_max * 1.08, min_span)
        else:
            span = max(y_max - y_min, min_span)
            y_lo = y_min - 0.08 * span
            y_hi = y_max + 0.08 * span
        # Skip redundant setYRange calls that trigger extra full repaints
        prev_lo, prev_hi = self._last_y_range_drawn
        if abs(y_lo - prev_lo) < 1e-6 and abs(y_hi - prev_hi) < 1e-6:
            return
        self._last_y_range_drawn = (y_lo, y_hi)
        self.current_plot.setYRange(y_lo, y_hi, padding=0.0)

    def _on_rel_abs_toggled(self, checked: bool) -> None:
        self.current_plot.set_time_axis_mode(bool(checked), self._last_epoch_start_s)
        self._logic_x_axis.absolute_mode = bool(checked)
        self._logic_x_axis.epoch_start_s = self._last_epoch_start_s
        self.rel_abs_btn.setText("Absolute" if checked else "Relative")
        self.current_plot.setLabel("bottom", "Wall Clock" if checked else "Elapsed Time", units="" if checked else "s")

    def _style_digital_button(self, channel: int, enabled: bool) -> None:
        btn = self._dig_buttons[channel]
        color = LOGIC_CHANNEL_COLORS[channel]
        if enabled:
            btn.setStyleSheet(
                f"background-color: {color}; color: #0f172a; "
                f"border: 1px solid {color}; border-radius: 5px; "
                "padding: 2px 4px; font-weight: 800; font-size: 11px; min-height: 20px;"
            )
        else:
            btn.setStyleSheet(
                f"background-color: {self._palette.bg_card}; color: {color}; "
                f"border: 1px solid {color}; border-radius: 5px; "
                "padding: 2px 4px; font-weight: 600; font-size: 11px; min-height: 20px;"
            )

    def _on_toggle_minimap(self, visible: bool) -> None:
        self._show_minimap = bool(visible)
        self.overview_plot.setVisible(self._show_minimap)

    def _on_toggle_digital_strip(self, visible: bool) -> None:
        self._show_digital_strip = bool(visible)
        for btn in self._dig_buttons.values():
            btn.setEnabled(self._show_digital_strip)
        self._update_logic_strip_geometry()
        if self._show_digital_strip:
            self.refresh()

    def _on_save_screenshot(self) -> None:
        default_name = f"ppk2_capture_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
        path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Save Data Logger Screenshot",
            default_name,
            "PNG Image (*.png)",
        )
        if not path_str:
            return
        pixmap = self.tabs.widget(0).grab()
        pixmap.save(path_str, "PNG")

    def _update_logic_strip_geometry(self) -> None:
        """Adapt logic strip height & labels to exact count of enabled channels."""
        if not self._show_digital_strip:
            self.logic_plot.setVisible(False)
            return
        active = sorted(self._active_digital_channels)
        if not active:
            self.logic_plot.setVisible(False)
            return
        self.logic_plot.setVisible(True)
        self.logic_plot.set_channels(active)

    def _toggle_digital_channel(self, channel: int, enabled: bool) -> None:
        if enabled:
            self._active_digital_channels.add(channel)
        else:
            self._active_digital_channels.discard(channel)
        self._style_digital_button(channel, enabled)
        self._update_logic_strip_geometry()
        self.refresh(force=True)

    def _style_window_buttons(self) -> None:
        for secs, btn in self._window_buttons.items():
            active = self._follow_live and (self._time_window_s == secs)
            if active:
                btn.setStyleSheet(
                    f"background-color: {self._palette.accent}; color: #0f172a; "
                    f"border: 1px solid {self._palette.accent}; border-radius: 5px; "
                    "padding: 2px 8px; font-weight: 700; font-size: 11px; min-height: 20px;"
                )
            else:
                btn.setStyleSheet("")

    def _on_user_interacted_with_main_plot(self) -> None:
        if self._follow_live or self._time_window_s is not None:
            self._follow_live = False
            self._time_window_s = None
            self._style_window_buttons()

    def _on_shift_drag_selection(self, lo: float, hi: float) -> None:
        if hi <= lo:
            return
        self._selection_region.setRegion((lo, hi))
        if not self._selection_region.isVisible():
            self._selection_region.setVisible(True)
        self._recompute_selection_stats()

    def _on_current_x_range_changed(self, _view, x_range) -> None:
        if self._syncing_overview or len(self._wf_t) == 0:
            return
        lo, hi = float(x_range[0]), float(x_range[1])
        if not (math.isfinite(lo) and math.isfinite(hi) and hi > lo):
            return
        t_arr = self._wf_t.view()
        t_min = float(t_arr[0])
        t_max = float(t_arr[-1])
        if t_max <= t_min:
            return
        c_lo = max(t_min, min(t_max, lo))
        c_hi = max(c_lo, min(t_max, hi))
        self._syncing_overview = True
        try:
            self._overview_region.setRegion((c_lo, c_hi))
            if not self._overview_region.isVisible():
                self._overview_region.setVisible(True)
        finally:
            self._syncing_overview = False
        self._auto_scale_visible_y(lo, hi)
        self._render_visible_current(lo, hi, update_logic=True)

    def _on_overview_region_changed(self) -> None:
        if self._syncing_overview or len(self._wf_t) == 0:
            return
        lo, hi = self._overview_region.getRegion()
        if not (math.isfinite(lo) and math.isfinite(hi) and hi > lo):
            return
        t_arr = self._wf_t.view()
        t_min, t_max = float(t_arr[0]), float(t_arr[-1])
        lo = max(t_min, min(t_max, lo))
        hi = max(lo + 1e-4, min(t_max, hi))
        # User manually dragged/resized the preview window -> stay put instead of snapping live
        self._follow_live = False
        self._time_window_s = None
        self._style_window_buttons()
        self._syncing_overview = True
        try:
            self.current_plot.setXRange(lo, hi, padding=0.0, emit_signal=False)
        finally:
            self._syncing_overview = False
        self._auto_scale_visible_y(lo, hi)
        self._render_visible_current(lo, hi, update_logic=True)

    def _on_overview_clicked(self, event) -> None:
        if len(self._wf_t) == 0 or event.button() != Qt.MouseButton.LeftButton:
            return
        vb = self.overview_plot.getViewBox()
        if not vb.sceneBoundingRect().contains(event.scenePos()):
            return
        click_x = float(vb.mapSceneToView(event.scenePos()).x())
        lo, hi = self._overview_region.getRegion()
        if lo <= click_x <= hi:
            return  # Clicking inside the box is for dragging it
        t_arr = self._wf_t.view()
        t_min, t_max = float(t_arr[0]), float(t_arr[-1])
        span = max(0.01, hi - lo)
        if span >= (t_max - t_min):
            return
        new_lo = max(t_min, min(t_max - span, click_x - span * 0.5))
        new_hi = min(t_max, new_lo + span)
        self._follow_live = False
        self._time_window_s = None
        self._style_window_buttons()
        self._syncing_overview = True
        try:
            self._overview_region.setRegion((new_lo, new_hi))
            self.current_plot.setXRange(new_lo, new_hi, padding=0.0, emit_signal=False)
        finally:
            self._syncing_overview = False
        self._auto_scale_visible_y(new_lo, new_hi)
        self._render_visible_current(new_lo, new_hi, update_logic=True)

    def _sync_overview_to_full_range(self, lo: float, hi: float) -> None:
        if len(self._wf_t) == 0:
            return
        self._syncing_overview = True
        try:
            self._overview_region.setRegion((lo, hi))
            if not self._overview_region.isVisible():
                self._overview_region.setVisible(True)
        finally:
            self._syncing_overview = False

    def set_time_window(self, window_seconds: Optional[float]) -> None:
        """Limit visible X-axis window on Current chart (None = show all)."""
        self._time_window_s = window_seconds
        self._follow_live = True
        self._style_window_buttons()
        t_arr = self._wf_t.view()
        if t_arr.size:
            t_min = float(t_arr[0])
            end_t = float(t_arr[-1])
            if window_seconds is None:
                lo = t_min
                hi = max(t_min + 0.01, end_t)
            else:
                lo = max(t_min, end_t - window_seconds)
                hi = max(lo + 0.01, end_t)
            self._syncing_overview = True
            try:
                self.current_plot.setXRange(lo, hi, padding=0.01, emit_signal=False)
            finally:
                self._syncing_overview = False
            self._sync_overview_to_full_range(lo, hi)
            self._auto_scale_visible_y(lo, hi)
            self._render_visible_current(lo, hi, update_logic=True)

    def _on_select_region_activate(self) -> None:
        t_arr = self._wf_t.view()
        if t_arr.size == 0:
            return
        # Default selection sits nicely inside the currently visible window
        x_lo, x_hi = self.current_plot.viewRange()[0]
        t0 = max(float(t_arr[0]), float(x_lo))
        t1 = min(float(t_arr[-1]), float(x_hi))
        if t1 <= t0:
            t0, t1 = float(t_arr[0]), float(t_arr[-1])
        span = max(0.01, t1 - t0)
        lo = t0 + 0.15 * span
        hi = t0 + 0.85 * span
        # If the current view range was stale (e.g. default [0, 1]) and the inset misses data, use full capture
        if np.count_nonzero((t_arr >= lo) & (t_arr <= hi)) == 0:
            t0, t1 = float(t_arr[0]), float(t_arr[-1])
            span = max(0.01, t1 - t0)
            lo = t0 + 0.15 * span
            hi = t0 + 0.85 * span
        self._selection_region.setRegion((lo, hi))
        self._selection_region.setVisible(True)
        self._recompute_selection_stats()

    def _on_zoom_to_selection(self) -> None:
        if not self._selection_region.isVisible():
            return
        lo, hi = self._selection_region.getRegion()
        if hi > lo:
            self._time_window_s = None
            self._follow_live = False
            self._style_window_buttons()
            self._syncing_overview = True
            try:
                self.current_plot.setXRange(lo, hi, padding=0.01, emit_signal=False)
            finally:
                self._syncing_overview = False
            self._sync_overview_to_full_range(lo, hi)
            self._auto_scale_visible_y(lo, hi)
            self._render_visible_current(lo, hi, update_logic=True)

    def _on_clear_selection(self) -> None:
        self._selection_region.setVisible(False)
        self._sel_hdr.setText("SEL")
        for lbl in (
            self._sel_avg_lbl,
            self._sel_max_lbl,
            self._sel_time_lbl,
            self._sel_charge_lbl,
            self._sel_energy_lbl,
        ):
            lbl.setText("--")

    def _compute_stats_slice(
        self,
        t_arr: np.ndarray,
        i_mean_ua: np.ndarray,
        v_arr: np.ndarray,
        i_max_ua: Optional[np.ndarray] = None,
    ) -> tuple[str, str, str, str, str, float]:
        if t_arr.size == 0 or i_mean_ua.size == 0:
            return ("--", "--", "--", "--", "--", 0.0)
        finite_mask = np.isfinite(i_mean_ua) & np.isfinite(t_arr)
        t_f = t_arr[finite_mask]
        i_f = i_mean_ua[finite_mask]
        v_f = v_arr[finite_mask]
        if t_f.size == 0:
            return ("--", "--", "--", "--", "--", 0.0)
        if i_max_ua is not None and i_max_ua.size == t_arr.size:
            im_f = i_max_ua[finite_mask]
            max_ua = float(np.nanmax(im_f)) if np.any(np.isfinite(im_f)) else float(np.max(i_f))
        else:
            max_ua = float(np.max(i_f))
        avg_ua = float(np.mean(i_f))
        dt_s = float(max(0.0, t_f[-1] - t_f[0])) if t_f.size >= 2 else 0.0
        if t_f.size >= 2 and dt_s > 0:
            charge_mah = float(np.trapezoid(np.maximum(0.0, i_f) / 1000.0, t_f / 3600.0))
            v_clean = np.where(np.isfinite(v_f), v_f, 3.0)
            power_mw = (np.maximum(0.0, i_f) / 1000.0) * v_clean
            energy_mwh = float(np.trapezoid(power_mw, t_f / 3600.0))
        else:
            charge_mah = 0.0
            energy_mwh = 0.0
        dt_txt = f"{dt_s:.3f} s" if dt_s < 10.0 else f"{dt_s:.2f} s"
        # Auto-scale each reading independently (e.g. 0.3 µA, 398.0 µA, 176.076 mA)
        return (
            format_current(avg_ua),
            format_current(max_ua),
            dt_txt,
            format_charge(charge_mah),
            f"{energy_mwh:.4f} mWh" if energy_mwh >= 0.01 else f"{energy_mwh * 1000.0:.2f} µWh",
            dt_s,
        )

    def _recompute_selection_stats(self) -> None:
        if not self._selection_region.isVisible() or len(self._stats_t) == 0:
            return
        lo, hi = self._selection_region.getRegion()
        if hi < lo:
            lo, hi = hi, lo
        t_arr = self._stats_t.view()
        i_mean = self._stats_i_mean.view()
        i_max = self._stats_i_max.view()
        v_arr = self._stats_v.view()
        mask = (t_arr >= lo) & (t_arr <= hi)
        if np.count_nonzero(mask) >= 1:
            avg_s, max_s, dt_s, q_s, e_s, span = self._compute_stats_slice(
                t_arr[mask], i_mean[mask], v_arr[mask], i_max[mask]
            )
        else:
            # Fallback to high-res waveform samples if user dragged inside a single batch interval
            wf_t = self._wf_t.view()
            wf_i = self._wf_i.view()
            wmask = (wf_t >= lo) & (wf_t <= hi)
            if np.count_nonzero(wmask) == 0:
                self._sel_hdr.setText(f"SEL Δ{max(0.0, hi - lo):.3f}s")
                for lbl in (
                    self._sel_avg_lbl,
                    self._sel_max_lbl,
                    self._sel_time_lbl,
                    self._sel_charge_lbl,
                    self._sel_energy_lbl,
                ):
                    lbl.setText("--")
                return
            w_v = np.full(int(np.count_nonzero(wmask)), float(v_arr[-1]) if v_arr.size else 3.0)
            avg_s, max_s, dt_s, q_s, e_s, span = self._compute_stats_slice(wf_t[wmask], wf_i[wmask], w_v)
        self._sel_hdr.setText(f"SEL Δ{span:.3f}s" if span < 10.0 else f"SEL Δ{span:.1f}s")
        self._sel_avg_lbl.setText(avg_s)
        self._sel_max_lbl.setText(max_s)
        self._sel_time_lbl.setText(dt_s)
        self._sel_charge_lbl.setText(q_s)
        self._sel_energy_lbl.setText(e_s)

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.current_plot.apply_theme(palette)
        self.logic_plot.apply_theme(palette)
        self.overview_plot.apply_theme(palette)
        for plot in self._plots:
            plot.setBackground(palette.bg_plot)
            plot.showGrid(x=True, y=True, alpha=palette.grid_alpha)
            for axis_name in ("left", "bottom"):
                axis = plot.getAxis(axis_name)
                axis.setTextPen(pg.mkPen(palette.text_secondary))
                axis.setPen(pg.mkPen(palette.border))
            title_item = plot.getPlotItem().titleLabel
            if title_item is not None:
                title_item.setAttr("color", palette.text_primary)
        self._ref_curve.setPen(pg.mkPen(palette.ref_curve_line, width=2, style=Qt.PenStyle.DashLine))
        self._voltage_curve.setPen(pg.mkPen(palette.voltage_line, width=2.2))
        self._soc_curve.setPen(pg.mkPen(palette.soc_line, width=2.0))
        self._capacity_curve.setPen(pg.mkPen(palette.capacity_line, width=2.0))
        self._style_window_buttons()
        for ch in range(8):
            self._style_digital_button(ch, ch in self._active_digital_channels)

    def reset_view(self) -> None:
        """Reset zoom/pan on all plots to fit visible data cleanly."""
        self._time_window_s = None
        self._follow_live = True
        self._style_window_buttons()
        for plot in (self.voltage_plot, self.soc_plot, self.capacity_plot):
            plot.enableAutoRange(axis=pg.ViewBox.XYAxes, enable=True)
            plot.autoRange(padding=0.05)
        self.soc_plot.setYRange(0, 105)
        t_arr = self._wf_t.view()
        if t_arr.size:
            t_min, t_max = float(t_arr[0]), max(float(t_arr[0]) + 0.01, float(t_arr[-1]))
            self._syncing_overview = True
            try:
                self.current_plot.setXRange(t_min, t_max, padding=0.0, emit_signal=False)
            finally:
                self._syncing_overview = False
            self._sync_overview_to_full_range(t_min, t_max)
            self._auto_scale_visible_y(t_min, t_max)
            self._render_visible_current(t_min, t_max, update_logic=True)
        else:
            self.current_plot.enableAutoRange(axis=pg.ViewBox.XAxis, enable=True)

    def _update_current_unit(self, peak_abs_ua: float) -> str:
        new_unit = "mA" if peak_abs_ua > 1000.0 else "uA"
        if new_unit != self._current_unit:
            self._current_unit = new_unit
            self.current_plot.setLabel("left", "Current", units="mA" if new_unit == "mA" else "µA")
        return self._current_unit

    def _update_charge_unit(self, max_abs_mah: float) -> str:
        new_unit = "mAh" if max_abs_mah >= 1.0 else "uAh"
        if new_unit != self._charge_unit:
            self._charge_unit = new_unit
            self.capacity_plot.setLabel("left", "Consumed", units="mAh" if new_unit == "mAh" else "µAh")
        return self._charge_unit

    def set_reference_curve(
        self,
        curve: Optional[NormalizedCurve],
        duration_seconds: float,
        initial_soc_percent: float = 100.0,
    ) -> None:
        if curve is None or duration_seconds <= 0:
            self._ref_curve.setData([], [])
            self._position_marker.setData([], [])
            return
        xs = np.linspace(0.0, duration_seconds, 200)
        socs = initial_soc_percent * (1.0 - (xs / duration_seconds))
        socs = np.clip(socs, float(np.min(curve.soc_percent)), float(np.max(curve.soc_percent)))
        ys = curve.voltage_at_soc_array(socs)
        self._ref_curve.setData(xs, ys)
        self.voltage_plot.autoRange(padding=0.05)

    def clear_live_data(self) -> None:
        self._t_vals.clear()
        self._v_vals.clear()
        self._i_vals_ua.clear()
        self._soc_vals.clear()
        self._cap_vals_mah.clear()
        self._dig_vals.clear()
        self._curve_t_vals.clear()
        self._curve_v_vals.clear()
        self._curve_soc_vals.clear()
        self._curve_cap_vals_mah.clear()
        self._curve_min_dt_s = 0.25
        self._wf_t.clear()
        self._wf_i.clear()
        self._wf_dig_n = 0
        self._peak_wf_i_abs = 0.0
        self._peak_cap_mah_abs = 0.0
        self._wf_dirty = False
        self._last_aux_refresh_mono = 0.0
        self._last_logic_refresh_mono = 0.0
        self._last_unit_drawn = "uA"
        self._last_x_range_drawn = (0.0, 0.0)
        self._last_y_range_drawn = (0.0, 0.0)
        self._next_allowed_refresh_mono = 0.0
        self._follow_live = True
        self._style_window_buttons()
        self._stats_t.clear()
        self._stats_i_mean.clear()
        self._stats_i_max.clear()
        self._stats_v.clear()
        self._last_epoch_start_s = time.time()
        self.current_plot.set_time_axis_mode(self._current_x_axis.absolute_mode, self._last_epoch_start_s)
        self._logic_x_axis.epoch_start_s = self._last_epoch_start_s
        self._current_unit = "uA"
        self._charge_unit = "uAh"
        self.current_plot.setLabel("left", "Current", units="µA")
        self.capacity_plot.setLabel("left", "Consumed", units="µAh")
        self._sample_rate_hz = 0.0
        self.rate_lbl.setText("Rate: -- kS/s")
        self._voltage_curve.setData([], [])
        self.current_plot.clear_waveform()
        self.overview_plot.clear()
        self.logic_plot.clear()
        self._soc_curve.setData([], [])
        self._capacity_curve.setData([], [])
        self._position_marker.setData([], [])
        self._on_clear_selection()
        for lbl in (
            self._win_avg_lbl,
            self._win_max_lbl,
            self._win_time_lbl,
            self._win_charge_lbl,
            self._win_energy_lbl,
        ):
            lbl.setText("--")

    def set_sample_rate(self, rate_hz: float) -> None:
        if rate_hz > 0:
            # Smooth display readout slightly
            self._sample_rate_hz = rate_hz if self._sample_rate_hz <= 0 else (0.7 * self._sample_rate_hz + 0.3 * rate_hz)
            self.rate_lbl.setText(f"Rate: {self._sample_rate_hz / 1000.0:5.1f} kS/s")

    def _extend_wf_dig(self, values: np.ndarray) -> None:
        m = int(values.size)
        if m == 0:
            return
        needed = self._wf_dig_n + m
        if needed > self._wf_dig_buf.size:
            new_cap = min(max(needed, self._wf_dig_buf.size * 2), max(needed, self._max_wf_points))
            new_buf = np.empty(new_cap, dtype=np.uint8)
            new_buf[: self._wf_dig_n] = self._wf_dig_buf[: self._wf_dig_n]
            self._wf_dig_buf = new_buf
        self._wf_dig_buf[self._wf_dig_n : needed] = values
        self._wf_dig_n = needed

    def _append_waveform_chunk(
        self,
        t_chunk: np.ndarray,
        i_chunk: np.ndarray,
        dig_chunk: np.ndarray,
    ) -> None:
        if i_chunk.size:
            finite_c = i_chunk[np.isfinite(i_chunk)]
            if finite_c.size:
                c_peak = float(np.max(np.abs(finite_c)))
                if c_peak > self._peak_wf_i_abs:
                    self._peak_wf_i_abs = c_peak
        self._wf_t.extend(t_chunk)
        self._wf_i.extend(i_chunk)
        self._extend_wf_dig(dig_chunk)
        self._wf_dirty = True
        if len(self._wf_t) > self._max_wf_points:
            target = self._max_wf_points // 2
            t_comp, i_comp, d_comp = _downsample_peak_envelope(
                self._wf_t.view(),
                self._wf_i.view(),
                max_points=target,
                dig_arr=self._wf_dig_buf[: self._wf_dig_n],
            )
            self._wf_t.replace_with(t_comp)
            self._wf_i.replace_with(i_comp)
            if d_comp is not None:
                m = int(d_comp.size)
                if m > self._wf_dig_buf.size:
                    self._wf_dig_buf = np.empty(m, dtype=np.uint8)
                self._wf_dig_buf[:m] = d_comp
                self._wf_dig_n = m

    def _append_stats_point(
        self,
        elapsed_s: float,
        mean_ua: float,
        max_ua: float,
        voltage_v: float,
    ) -> None:
        self._stats_t.append(elapsed_s)
        self._stats_i_mean.append(mean_ua)
        self._stats_i_max.append(max_ua)
        self._stats_v.append(voltage_v)
        if len(self._stats_t) > self._max_stats_points:
            n = len(self._stats_t)
            even_n = (n // 2) * 2
            t_v = self._stats_t.view()[:even_n].reshape(-1, 2)
            im_v = self._stats_i_mean.view()[:even_n].reshape(-1, 2)
            ix_v = self._stats_i_max.view()[:even_n].reshape(-1, 2)
            vv_v = self._stats_v.view()[:even_n].reshape(-1, 2)
            self._stats_t.replace_with(t_v[:, 1].copy())
            self._stats_i_mean.replace_with(np.mean(im_v, axis=1))
            self._stats_i_max.replace_with(np.max(ix_v, axis=1))
            self._stats_v.replace_with(vv_v[:, 1].copy())

    def _append_curve_point(
        self,
        elapsed_s: float,
        voltage_v: float,
        soc_percent: float,
        consumed_mah: float,
    ) -> None:
        """Record a point in the full-run discharge-curve history without losing t=0."""
        if math.isfinite(consumed_mah) and abs(consumed_mah) > self._peak_cap_mah_abs:
            self._peak_cap_mah_abs = abs(consumed_mah)
        n = len(self._curve_t_vals)
        if n == 0 or n == 1:
            self._curve_t_vals.append(elapsed_s)
            self._curve_v_vals.append(voltage_v)
            self._curve_soc_vals.append(soc_percent)
            self._curve_cap_vals_mah.append(consumed_mah)
            return

        prev_v = self._curve_v_vals[-1]
        v_changed = (voltage_v != prev_v) and not (math.isnan(voltage_v) and math.isnan(prev_v))
        if v_changed or (elapsed_s - self._curve_t_vals[-2]) >= self._curve_min_dt_s:
            self._curve_t_vals.append(elapsed_s)
            self._curve_v_vals.append(voltage_v)
            self._curve_soc_vals.append(soc_percent)
            self._curve_cap_vals_mah.append(consumed_mah)
            if len(self._curve_t_vals) > self._max_points:
                # Keep t=0, every other interior sample, and the exact latest tip.
                self._curve_t_vals = self._curve_t_vals[:-1:2] + [self._curve_t_vals[-1]]
                self._curve_v_vals = self._curve_v_vals[:-1:2] + [self._curve_v_vals[-1]]
                self._curve_soc_vals = self._curve_soc_vals[:-1:2] + [self._curve_soc_vals[-1]]
                self._curve_cap_vals_mah = self._curve_cap_vals_mah[:-1:2] + [self._curve_cap_vals_mah[-1]]
                self._curve_min_dt_s *= 2.0
        else:
            # Update the tip in place so the curve always reaches the current marker.
            self._curve_t_vals[-1] = elapsed_s
            self._curve_v_vals[-1] = voltage_v
            self._curve_soc_vals[-1] = soc_percent
            self._curve_cap_vals_mah[-1] = consumed_mah

    def append_point(
        self,
        elapsed_s: float,
        voltage_v: Optional[float],
        current_ua: float,
        soc_percent: float,
        consumed_mah: float,
        digital_mask: int = 0,
    ) -> None:
        if not self._t_vals:
            self._last_epoch_start_s = time.time() - elapsed_s
            self.current_plot.set_time_axis_mode(self._current_x_axis.absolute_mode, self._last_epoch_start_s)
            self._logic_x_axis.epoch_start_s = self._last_epoch_start_s
        v_val = voltage_v if voltage_v is not None else float("nan")
        d_val = int(digital_mask) & 0xFF
        self._t_vals.append(elapsed_s)
        self._v_vals.append(v_val)
        self._i_vals_ua.append(current_ua)
        self._soc_vals.append(soc_percent)
        self._cap_vals_mah.append(consumed_mah)
        self._dig_vals.append(d_val)
        self._append_waveform_chunk(
            np.array([elapsed_s], dtype=np.float64),
            np.array([current_ua], dtype=np.float64),
            np.array([d_val], dtype=np.uint8),
        )
        self._append_stats_point(elapsed_s, current_ua, current_ua, v_val)
        self._append_curve_point(elapsed_s, v_val, soc_percent, consumed_mah)

    def append_batch(
        self,
        elapsed_end_s: float,
        voltage_v: Optional[float],
        samples_ua: tuple[float, ...] | list[float] | np.ndarray,
        mean_current_ua: float,
        max_current_ua: float,
        soc_percent: float,
        consumed_mah: float,
        digital_samples: tuple[int, ...] | list[int] | np.ndarray = (),
        batch_dt_s: float = 0.02,
        t_start_override: Optional[float] = None,
    ) -> None:
        """Ingest a high-resolution measurement batch with peak-preserving waveform downsampling."""
        if not self._t_vals:
            self._last_epoch_start_s = time.time() - elapsed_end_s
            self.current_plot.set_time_axis_mode(self._current_x_axis.absolute_mode, self._last_epoch_start_s)
            self._logic_x_axis.epoch_start_s = self._last_epoch_start_s

        v_val = voltage_v if voltage_v is not None else float("nan")
        prev_t = float(self._wf_t.view()[-1]) if len(self._wf_t) else 0.0
        end_t = max(prev_t, float(elapsed_end_s))

        raw_i = samples_ua if isinstance(samples_ua, np.ndarray) else np.asarray(samples_ua, dtype=np.float64)
        if raw_i.size >= 2:
            if t_start_override is not None:
                start_t = max(prev_t, float(t_start_override))
                end_t = max(start_t, float(elapsed_end_s))
                dt = max(1e-6, end_t - start_t)
            else:
                dt = max(0.0, min(float(batch_dt_s), max(0.0, end_t - prev_t) if prev_t > 0.0 else float(batch_dt_s)))
                start_t = max(prev_t, end_t - dt)
            raw_t = np.linspace(start_t, end_t, raw_i.size, dtype=np.float64)
            if isinstance(digital_samples, np.ndarray) and digital_samples.size == raw_i.size:
                raw_d = digital_samples.astype(np.uint8, copy=False)
            elif len(digital_samples) == raw_i.size:
                raw_d = np.asarray(digital_samples, dtype=np.uint8)
            else:
                mask_or = 0
                if isinstance(digital_samples, np.ndarray) and digital_samples.size:
                    mask_or = int(np.bitwise_or.reduce(digital_samples))
                else:
                    for b in digital_samples:
                        mask_or |= int(b)
                raw_d = np.full(raw_i.size, mask_or & 0xFF, dtype=np.uint8)
            # Target ~0.5 ms peak-preserving resolution (max 160 pts/batch) for crisp BLE TX spikes
            target_pts = max(8, min(160, int(round(max(dt, 0.004) / 0.0005)) * 2))
            t_chunk, i_chunk, d_chunk = _downsample_peak_envelope(raw_t, raw_i, target_pts, raw_d)
            dig_mask = int(np.bitwise_or.reduce(raw_d)) if raw_d.size else 0
            self._append_waveform_chunk(
                t_chunk,
                i_chunk,
                d_chunk if d_chunk is not None else np.zeros(t_chunk.size, dtype=np.uint8),
            )
        else:
            dig_mask = 0
            if isinstance(digital_samples, np.ndarray) and digital_samples.size:
                dig_mask = int(np.bitwise_or.reduce(digital_samples))
            else:
                for b in digital_samples:
                    dig_mask |= int(b)
            dig_mask &= 0xFF
            plot_i = max_current_ua if (max_current_ua > mean_current_ua * 2.0 and max_current_ua > 200.0) else mean_current_ua
            self._append_waveform_chunk(
                np.array([end_t], dtype=np.float64),
                np.array([plot_i], dtype=np.float64),
                np.array([dig_mask], dtype=np.uint8),
            )

        summary_i = max_current_ua if (max_current_ua > mean_current_ua * 2.0 and max_current_ua > 200.0) else mean_current_ua
        self._t_vals.append(end_t)
        self._v_vals.append(v_val)
        self._i_vals_ua.append(summary_i)
        self._soc_vals.append(soc_percent)
        self._cap_vals_mah.append(consumed_mah)
        self._dig_vals.append(dig_mask)
        self._append_stats_point(end_t, mean_current_ua, max_current_ua, v_val)
        self._append_curve_point(end_t, v_val, soc_percent, consumed_mah)

    def _render_visible_current(self, x_lo: float, x_hi: float, update_logic: bool = False) -> None:
        """Slice and render ONLY the visible X window with coalesced painting and fast finite path."""
        wf_t = self._wf_t.view()
        if wf_t.size == 0:
            return
        wf_i = self._wf_i.view()
        wf_d = self._wf_dig_buf[: self._wf_dig_n]
        i0 = max(0, int(np.searchsorted(wf_t, x_lo, side="left")) - 2)
        i1 = min(int(wf_t.size), int(np.searchsorted(wf_t, x_hi, side="right")) + 2)
        if i1 <= i0:
            i0, i1 = 0, int(wf_t.size)
        t_slice = wf_t[i0:i1]
        i_slice = wf_i[i0:i1]
        d_slice = wf_d[i0:i1] if (update_logic and self._show_digital_strip and wf_d.size == wf_t.size) else None

        i_display = i_slice / 1000.0 if self._current_unit == "mA" else i_slice
        plot_w = max(400, int(self.current_plot.width()))
        max_pts = min(1800, max(600, plot_w))
        pt_t, pt_i, pt_d = _downsample_peak_envelope(t_slice, i_display, max_points=max_pts, dig_arr=d_slice)
        self.current_plot.set_waveform(pt_t, pt_i, is_finite=bool(np.all(np.isfinite(pt_i))))

        if update_logic and self._show_digital_strip:
            if pt_d is not None and pt_d.size == pt_t.size:
                self.logic_plot.set_data(pt_t, pt_d, x_lo, x_hi)
            else:
                self.logic_plot.clear()

    def refresh(self, force: bool = False, respect_pacing: bool = False) -> None:
        """Render visible waveform with coalesced painting and throttle heavy aux updates to 4 Hz."""
        wf_t = self._wf_t.view()
        if wf_t.size == 0:
            return
        if not force and not self._wf_dirty:
            return
        now = time.monotonic()
        if respect_pacing and not force and now < self._next_allowed_refresh_mono:
            return
        frame_t0 = time.perf_counter()
        self._wf_dirty = False

        wf_i = self._wf_i.view()
        t_min = float(wf_t[0])
        t_max = float(wf_t[-1])

        # Keep charge unit tracking running peak; current unit auto-switches per visible window inside _auto_scale_visible_y()
        prev_unit = self._last_unit_drawn
        c_unit = self._update_charge_unit(self._peak_cap_mah_abs)

        is_first_aux = self._last_aux_refresh_mono == 0.0
        do_aux = force or is_first_aux or (now - self._last_aux_refresh_mono >= 0.25)
        do_logic = force or is_first_aux or (now - self._last_logic_refresh_mono >= 0.05)

        # Coalesce X/Y range + curve updates into ONE single paint pass per widget
        self.current_plot.setUpdatesEnabled(False)
        try:
            if self._follow_live:
                if self._time_window_s is not None:
                    lo = max(t_min, t_max - self._time_window_s)
                    hi = max(lo + 0.01, t_max)
                else:
                    lo = t_min
                    hi = max(t_min + 0.01, t_max)
                self._syncing_overview = True
                try:
                    self.current_plot.setXRange(lo, hi, padding=0.0, emit_signal=False)
                finally:
                    self._syncing_overview = False
                self._auto_scale_visible_y(lo, hi)
            else:
                vr_x = self.current_plot.viewRange()[0]
                lo, hi = float(vr_x[0]), float(vr_x[1])
                self._auto_scale_visible_y(lo, hi)

            i_unit = self._current_unit
            self._last_unit_drawn = i_unit
            if self.tabs.currentIndex() == 0 or force or i_unit != prev_unit:
                self._render_visible_current(lo, hi, update_logic=do_logic)
                if do_logic:
                    self._last_logic_refresh_mono = now
        finally:
            self.current_plot.setUpdatesEnabled(True)

        if not do_aux:
            self._last_refresh_cost_ms = (time.perf_counter() - frame_t0) * 1000.0
            if self._last_refresh_cost_ms > 20.0:
                self._next_allowed_refresh_mono = time.monotonic() + min(0.1, self._last_refresh_cost_ms * 0.002)
            return
        self._last_aux_refresh_mono = now

        # Whole-capture overview minimap & viewport box (pure QPainter — < 1 ms)
        if (self._show_minimap and self.tabs.currentIndex() == 0) or force:
            ov_t, ov_i_raw, _ = _downsample_peak_envelope(wf_t, wf_i, max_points=1000)
            ov_i = ov_i_raw / 1000.0 if i_unit == "mA" else ov_i_raw
            self.overview_plot.set_waveform(ov_t, ov_i, t_min=t_min, t_max=max(t_min + 0.01, t_max))
            if self._follow_live:
                self._sync_overview_to_full_range(lo, hi)

        # Update Discharge Curves tab only when visible, forced, or on initial populate
        if self.tabs.currentIndex() == 1 or force or is_first_aux:
            ct_arr = np.asarray(self._curve_t_vals, dtype=np.float64)
            cv_arr = np.asarray(self._curve_v_vals, dtype=np.float64)
            cs_arr = np.asarray(self._curve_soc_vals, dtype=np.float64)
            cc_mah = np.asarray(self._curve_cap_vals_mah, dtype=np.float64)
            cc_display = cc_mah * 1000.0 if c_unit == "uAh" else cc_mah
            self._voltage_curve.setData(ct_arr, cv_arr, connect="finite")
            self._soc_curve.setData(ct_arr, cs_arr, connect="finite")
            self._capacity_curve.setData(ct_arr, cc_display, connect="finite")
            if cv_arr.size and np.isfinite(cv_arr[-1]):
                self._position_marker.setData([ct_arr[-1]], [cv_arr[-1]])

        # Update WINDOW (overall complete capture) stats from exact batch means
        st_t = self._stats_t.view()
        st_im = self._stats_i_mean.view()
        st_ix = self._stats_i_max.view()
        st_v = self._stats_v.view()
        avg_s, max_s, dt_s, q_s, e_s, _ = self._compute_stats_slice(st_t, st_im, st_v, st_ix)
        self._win_avg_lbl.setText(avg_s)
        self._win_max_lbl.setText(max_s)
        self._win_time_lbl.setText(dt_s)
        self._win_charge_lbl.setText(q_s)
        self._win_energy_lbl.setText(e_s)
        if self._selection_region.isVisible():
            self._recompute_selection_stats()
        self._last_refresh_cost_ms = (time.perf_counter() - frame_t0) * 1000.0
        if self._last_refresh_cost_ms > 20.0:
            self._next_allowed_refresh_mono = time.monotonic() + min(0.1, self._last_refresh_cost_ms * 0.002)

    def load_series(
        self,
        t_arr: np.ndarray,
        v_arr: np.ndarray,
        i_arr_ua: np.ndarray,
        s_arr: np.ndarray,
        c_arr_mah: np.ndarray,
    ) -> None:
        """Populate plots directly from a saved session DataFrame."""
        self.clear_live_data()
        t_f = np.asarray(t_arr, dtype=np.float64)
        v_f = np.asarray(v_arr, dtype=np.float64)
        i_f = np.asarray(i_arr_ua, dtype=np.float64)
        s_f = np.asarray(s_arr, dtype=np.float64)
        c_f = np.asarray(c_arr_mah, dtype=np.float64)
        if t_f.size == 0:
            return
        self._append_waveform_chunk(t_f, i_f, np.zeros(t_f.size, dtype=np.uint8))
        for tf, vf, imf, sf, cf in zip(t_f, v_f, i_f, s_f, c_f):
            tf_v, vf_v, imf_v, sf_v, cf_v = float(tf), float(vf), float(imf), float(sf), float(cf)
            self._t_vals.append(tf_v)
            self._v_vals.append(vf_v)
            self._i_vals_ua.append(imf_v)
            self._soc_vals.append(sf_v)
            self._cap_vals_mah.append(cf_v)
            self._dig_vals.append(0)
            self._append_stats_point(tf_v, imf_v, imf_v, vf_v)
            self._append_curve_point(tf_v, vf_v, sf_v, cf_v)
        self.refresh(force=True)
        self.reset_view()
