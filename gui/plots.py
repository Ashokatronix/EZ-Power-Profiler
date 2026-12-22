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

import time
from collections import deque
from datetime import datetime
from typing import Optional

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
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
from gui.theme import ThemePalette
from gui.widgets import format_charge, format_current

pg.setConfigOptions(antialias=True, useOpenGL=False)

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

        self._current_unit: str = "uA"   # "uA" or "mA"
        self._charge_unit: str = "uAh"   # "uAh" or "mAh"
        self._lock_y_axis: bool = False
        self._time_window_s: Optional[float] = None  # None = show all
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
        self.rate_lbl.setStyleSheet("font-size: 10px; font-weight: 600;")
        self.rate_lbl.setToolTip("Actual measured sample rate (Nordic PPK2 hardware rate: 100 kS/s)")
        toolbar.addWidget(self.rate_lbl)

        toolbar.addStretch()
        self._window_buttons: list[QPushButton] = []
        for label, secs in (("1s", 1.0), ("5s", 5.0), ("10s", 10.0), ("30s", 30.0), ("1min", 60.0), ("All", None)):
            btn = QPushButton(label, logger_tab)
            btn.setProperty("role", "compact")
            btn.clicked.connect(lambda _checked=False, s=secs: self.set_time_window(s))
            toolbar.addWidget(btn)
            self._window_buttons.append(btn)

        toolbar.addStretch()
        dig_lbl = QLabel("D:", logger_tab)
        dig_lbl.setProperty("role", "muted")
        toolbar.addWidget(dig_lbl)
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

        # Hero Current Plot with draggable LinearRegionItem selection
        self._current_x_axis = _AbsoluteTimeAxis("bottom")
        self.current_plot = pg.PlotWidget(
            title="Current Consumption vs Time",
            axisItems={"bottom": self._current_x_axis},
        )
        self.current_plot.setLabel("left", "Current", units="µA")
        self.current_plot.setLabel("bottom", "Time", units="s")
        self._current_curve = self.current_plot.plot(
            [], [],
            pen=pg.mkPen(palette.current_line, width=1.8),
        )
        self._current_curve.setDownsampling(auto=True, method="peak")
        self._current_curve.setClipToView(True)
        self._selection_region = pg.LinearRegionItem(values=[0.0, 1.0], brush=pg.mkBrush(56, 189, 248, 45))
        self._selection_region.setZValue(10)
        self._selection_region.setVisible(False)
        self._selection_region.sigRegionChanged.connect(self._recompute_selection_stats)
        self.current_plot.addItem(self._selection_region)
        logger_lay.addWidget(self.current_plot, stretch=6)

        # Compact adaptive Digital Channels strip (height scales with active channel count)
        self._logic_x_axis = _AbsoluteTimeAxis("bottom")
        self.logic_plot = pg.PlotWidget(axisItems={"bottom": self._logic_x_axis})
        self.logic_plot.setLabel("left", "")
        self.logic_plot.hideAxis("bottom")
        self.logic_plot.setXLink(self.current_plot)
        self.logic_plot.setMouseEnabled(y=False)
        self._logic_curves: dict[int, pg.PlotDataItem] = {}
        for ch in range(8):
            self._logic_curves[ch] = self.logic_plot.plot(
                [], [],
                pen=pg.mkPen(LOGIC_CHANNEL_COLORS[ch], width=1.8),
            )
        logger_lay.addWidget(self.logic_plot, stretch=0)
        self._update_logic_strip_geometry()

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
        sel_hdr = QLabel("SEL", logger_tab)
        sel_hdr.setProperty("role", "muted")
        sel_hdr.setStyleSheet("font-size: 9px; font-weight: 700; letter-spacing: 0.4px;")
        self.sel_select_all_btn = QPushButton("Select", logger_tab)
        self.sel_select_all_btn.setProperty("role", "compact")
        self.sel_select_all_btn.setToolTip("Show draggable selection window across visible data.")
        self.sel_zoom_btn = QPushButton("Zoom", logger_tab)
        self.sel_zoom_btn.setProperty("role", "compact")
        self.sel_clear_btn = QPushButton("Clear", logger_tab)
        self.sel_clear_btn.setProperty("role", "compact")
        sel_box.addWidget(sel_hdr)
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

        self._plots = (self.voltage_plot, self.current_plot, self.soc_plot, self.capacity_plot, self.logic_plot)
        for p in self._plots:
            p.getAxis("left").enableAutoSIPrefix(False)

        # Toolbar signals
        self.lock_y_btn.toggled.connect(self._on_lock_y_toggled)
        self.rel_abs_btn.toggled.connect(self._on_rel_abs_toggled)
        self.sel_select_all_btn.clicked.connect(self._on_select_region_activate)
        self.sel_zoom_btn.clicked.connect(self._on_zoom_to_selection)
        self.sel_clear_btn.clicked.connect(self._on_clear_selection)

        self.apply_theme(palette)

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
        self.current_plot.enableAutoRange(axis=pg.ViewBox.YAxis, enable=not self._lock_y_axis)

    def _on_rel_abs_toggled(self, checked: bool) -> None:
        self._current_x_axis.absolute_mode = bool(checked)
        self._logic_x_axis.absolute_mode = bool(checked)
        self._current_x_axis.epoch_start_s = self._last_epoch_start_s
        self._logic_x_axis.epoch_start_s = self._last_epoch_start_s
        self.rel_abs_btn.setText("Absolute" if checked else "Relative")
        self.current_plot.setLabel("bottom", "Wall Clock" if checked else "Elapsed Time", units="" if checked else "s")
        self.current_plot.getAxis("bottom").picture = None
        self.current_plot.update()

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

    def _update_logic_strip_geometry(self) -> None:
        """Adapt logic plot height & Y-axis labels to exact count of enabled channels."""
        active = sorted(self._active_digital_channels)
        count = len(active)
        if count == 0:
            self.logic_plot.setVisible(False)
            return
        self.logic_plot.setVisible(True)
        # 12 px vertical padding + 22 px per active digital channel
        target_height = 12 + count * 22
        self.logic_plot.setFixedHeight(target_height)
        ticks = [(idx + 0.36, f"D{ch}") for idx, ch in enumerate(active)]
        self.logic_plot.getAxis("left").setTicks([ticks])
        self.logic_plot.setYRange(-0.12, count + 0.02, padding=0.0)

    def _toggle_digital_channel(self, channel: int, enabled: bool) -> None:
        if enabled:
            self._active_digital_channels.add(channel)
        else:
            self._active_digital_channels.discard(channel)
        self._style_digital_button(channel, enabled)
        self._update_logic_strip_geometry()
        self.refresh()

    def set_time_window(self, window_seconds: Optional[float]) -> None:
        """Limit visible X-axis window on Current chart (None = show all)."""
        self._time_window_s = window_seconds
        if self._t_vals:
            end_t = self._t_vals[-1]
            if window_seconds is None:
                self.current_plot.enableAutoRange(axis=pg.ViewBox.XAxis, enable=True)
                self.current_plot.autoRange(padding=0.04)
            else:
                self.current_plot.setXRange(max(0.0, end_t - window_seconds), end_t, padding=0.02)

    def _on_select_region_activate(self) -> None:
        if not self._t_vals:
            return
        t0 = self._t_vals[0]
        t1 = self._t_vals[-1]
        span = max(0.1, t1 - t0)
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
            self.current_plot.setXRange(lo, hi, padding=0.02)

    def _on_clear_selection(self) -> None:
        self._selection_region.setVisible(False)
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
        i_ua: np.ndarray,
        v_arr: np.ndarray,
    ) -> tuple[str, str, str, str, str]:
        if t_arr.size == 0 or i_ua.size == 0:
            return ("--", "--", "--", "--", "--")
        finite_mask = np.isfinite(i_ua) & np.isfinite(t_arr)
        t_f = t_arr[finite_mask]
        i_f = i_ua[finite_mask]
        v_f = v_arr[finite_mask]
        if t_f.size == 0:
            return ("--", "--", "--", "--", "--")
        avg_ua = float(np.mean(i_f))
        max_ua = float(np.max(i_f))
        dt_s = float(max(0.0, t_f[-1] - t_f[0])) if t_f.size >= 2 else 0.0
        if t_f.size >= 2 and dt_s > 0:
            charge_mah = float(np.trapezoid(np.maximum(0.0, i_f) / 1000.0, t_f / 3600.0))
            v_clean = np.where(np.isfinite(v_f), v_f, 3.0)
            power_mw = (np.maximum(0.0, i_f) / 1000.0) * v_clean
            energy_mwh = float(np.trapezoid(power_mw, t_f / 3600.0))
        else:
            charge_mah = 0.0
            energy_mwh = 0.0
        return (
            format_current(avg_ua, force_unit=self._current_unit),
            format_current(max_ua, force_unit=self._current_unit),
            f"{dt_s:.2f} s",
            format_charge(charge_mah, force_unit=self._charge_unit),
            f"{energy_mwh:.4f} mWh" if energy_mwh >= 0.01 else f"{energy_mwh * 1000.0:.2f} µWh",
        )

    def _recompute_selection_stats(self) -> None:
        if not self._selection_region.isVisible() or not self._t_vals:
            return
        lo, hi = self._selection_region.getRegion()
        t_arr = np.fromiter(self._t_vals, dtype=np.float64)
        i_ua = np.fromiter(self._i_vals_ua, dtype=np.float64)
        v_arr = np.fromiter(self._v_vals, dtype=np.float64)
        mask = (t_arr >= lo) & (t_arr <= hi)
        avg_s, max_s, dt_s, q_s, e_s = self._compute_stats_slice(t_arr[mask], i_ua[mask], v_arr[mask])
        self._sel_avg_lbl.setText(avg_s)
        self._sel_max_lbl.setText(max_s)
        self._sel_time_lbl.setText(dt_s)
        self._sel_charge_lbl.setText(q_s)
        self._sel_energy_lbl.setText(e_s)

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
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
        self._current_curve.setPen(pg.mkPen(palette.current_line, width=1.8))
        self._soc_curve.setPen(pg.mkPen(palette.soc_line, width=2.0))
        self._capacity_curve.setPen(pg.mkPen(palette.capacity_line, width=2.0))
        for ch in range(8):
            self._logic_curves[ch].setPen(pg.mkPen(LOGIC_CHANNEL_COLORS[ch], width=1.8))
            self._style_digital_button(ch, ch in self._active_digital_channels)

    def reset_view(self) -> None:
        """Reset zoom/pan on all plots to fit visible data cleanly."""
        self._time_window_s = None
        for plot in (self.voltage_plot, self.current_plot, self.soc_plot, self.capacity_plot):
            plot.enableAutoRange(axis=pg.ViewBox.XYAxes, enable=True)
            plot.autoRange(padding=0.05)
        self.soc_plot.setYRange(0, 105)
        self.logic_plot.enableAutoRange(axis=pg.ViewBox.YAxis, enable=True)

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
        self._last_epoch_start_s = time.time()
        self._current_x_axis.epoch_start_s = self._last_epoch_start_s
        self._logic_x_axis.epoch_start_s = self._last_epoch_start_s
        self._current_unit = "uA"
        self._charge_unit = "uAh"
        self.current_plot.setLabel("left", "Current", units="µA")
        self.capacity_plot.setLabel("left", "Consumed", units="µAh")
        self._sample_rate_hz = 0.0
        self.rate_lbl.setText("Rate: -- kS/s")
        self._voltage_curve.setData([], [])
        self._current_curve.setData([], [])
        self._soc_curve.setData([], [])
        self._capacity_curve.setData([], [])
        self._position_marker.setData([], [])
        for curve in self._logic_curves.values():
            curve.setData([], [])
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
            self.rate_lbl.setText(f"Rate: {self._sample_rate_hz / 1000.0:.1f} kS/s")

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
            self._current_x_axis.epoch_start_s = self._last_epoch_start_s
            self._logic_x_axis.epoch_start_s = self._last_epoch_start_s
        self._t_vals.append(elapsed_s)
        self._v_vals.append(voltage_v if voltage_v is not None else float("nan"))
        self._i_vals_ua.append(current_ua)
        self._soc_vals.append(soc_percent)
        self._cap_vals_mah.append(consumed_mah)
        self._dig_vals.append(int(digital_mask) & 0xFF)

    def refresh(self) -> None:
        """Push buffered arrays into PyQtGraph items and update window/selection stats."""
        if not self._t_vals:
            return
        t_arr = np.fromiter(self._t_vals, dtype=np.float64)
        v_arr = np.fromiter(self._v_vals, dtype=np.float64)
        i_ua = np.fromiter(self._i_vals_ua, dtype=np.float64)
        s_arr = np.fromiter(self._soc_vals, dtype=np.float64)
        c_mah = np.fromiter(self._cap_vals_mah, dtype=np.float64)
        d_arr = np.fromiter(self._dig_vals, dtype=np.int32)

        finite_i = i_ua[np.isfinite(i_ua)]
        peak_i = float(np.max(np.abs(finite_i))) if finite_i.size else 0.0
        i_unit = self._update_current_unit(peak_i)
        i_display = i_ua / 1000.0 if i_unit == "mA" else i_ua

        finite_c = c_mah[np.isfinite(c_mah)]
        max_c = float(np.max(np.abs(finite_c))) if finite_c.size else 0.0
        c_unit = self._update_charge_unit(max_c)
        c_display = c_mah * 1000.0 if c_unit == "uAh" else c_mah

        self._voltage_curve.setData(t_arr, v_arr, connect="finite")
        self._current_curve.setData(t_arr, i_display, connect="finite")
        self._soc_curve.setData(t_arr, s_arr, connect="finite")
        self._capacity_curve.setData(t_arr, c_display, connect="finite")

        if self._time_window_s is not None and t_arr.size:
            end_t = float(t_arr[-1])
            self.current_plot.setXRange(max(0.0, end_t - self._time_window_s), end_t, padding=0.02)

        last_v = v_arr[-1]
        if np.isfinite(last_v):
            self._position_marker.setData([t_arr[-1]], [last_v])

        # Render active digital channels D0–D7 stacked cleanly (sorted to match Y-axis ticks)
        active_sorted = sorted(self._active_digital_channels)
        active_pos = {ch: float(idx) for idx, ch in enumerate(active_sorted)}
        for ch in range(8):
            curve = self._logic_curves[ch]
            if ch in active_pos and d_arr.size == t_arr.size:
                bit = ((d_arr >> ch) & 1).astype(np.float64) * 0.72 + active_pos[ch]
                curve.setData(t_arr, bit, stepMode=False)
            else:
                curve.setData([], [])
        if active_sorted:
            self.logic_plot.setYRange(-0.12, len(active_sorted) + 0.02, padding=0.0)

        # Update WINDOW stats
        avg_s, max_s, dt_s, q_s, e_s = self._compute_stats_slice(t_arr, i_ua, v_arr)
        self._win_avg_lbl.setText(avg_s)
        self._win_max_lbl.setText(max_s)
        self._win_time_lbl.setText(dt_s)
        self._win_charge_lbl.setText(q_s)
        self._win_energy_lbl.setText(e_s)
        if self._selection_region.isVisible():
            self._recompute_selection_stats()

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
        for t, v, i, s, c in zip(t_arr, v_arr, i_arr_ua, s_arr, c_arr_mah):
            self._t_vals.append(float(t))
            self._v_vals.append(float(v))
            self._i_vals_ua.append(float(i))
            self._soc_vals.append(float(s))
            self._cap_vals_mah.append(float(c))
            self._dig_vals.append(0)
        self.refresh()
        self.reset_view()
