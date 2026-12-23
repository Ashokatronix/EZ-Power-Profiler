"""Immediate-mode QPainter waveform canvas for true 60 FPS live current rendering.

Replaces PyQtGraph on the hero Data Logger Current chart to eliminate scene-graph
and axis-relayout overhead (~50-60 ms/frame -> ~2-8 ms/frame on Windows).

Supports:
- Crisp peak-preserving polyline rendering with viewport clipping
- Visible-window X-axis pan (Left-Drag) & cursor-anchored X-axis zoom (Wheel)
- Shift+Left-Drag region selection + direct left/right edge handle dragging
- Relative elapsed-seconds or Absolute wall-clock (HH:MM:SS) X-axis labels
- Smart nice tick spacing for both µA and mA scales
- Lightweight PyQtGraph-compatible API for TelemetryPlotsWidget and tests
"""

from __future__ import annotations

import math
import time
from datetime import datetime
from typing import Optional

import numpy as np
from PySide6.QtCore import QObject, QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QMouseEvent, QPainter, QPen, QPolygonF, QWheelEvent
from PySide6.QtWidgets import QSizePolicy, QWidget

from gui.theme import ThemePalette


def _nice_step(span: float, target_ticks: int = 6) -> float:
    """Return a clean human-readable tick interval (1, 2, 2.5, 5 × 10^k)."""
    if not math.isfinite(span) or span <= 0.0:
        return 1.0
    rough = span / max(2, target_ticks)
    exponent = math.floor(math.log10(rough))
    mag = 10.0**exponent
    norm = rough / mag
    if norm <= 1.0:
        factor = 1.0
    elif norm <= 2.0:
        factor = 2.0
    elif norm <= 2.5:
        factor = 2.5
    elif norm <= 5.0:
        factor = 5.0
    else:
        factor = 10.0
    return factor * mag


def _compute_nice_ticks(lo: float, hi: float, target_ticks: int = 6) -> list[float]:
    if not (math.isfinite(lo) and math.isfinite(hi) and hi > lo):
        return []
    step = _nice_step(hi - lo, target_ticks)
    if step <= 0.0 or not math.isfinite(step):
        return []
    first = math.ceil(lo / step - 1e-9) * step
    ticks: list[float] = []
    val = first
    limit = 40
    while val <= hi + step * 1e-6 and len(ticks) < limit:
        # Clean -0.0
        ticks.append(0.0 if abs(val) < step * 1e-9 else val)
        val += step
    return ticks


def _format_tick_value(val: float, step: float) -> str:
    if abs(val) < 1e-12:
        return "0"
    if step >= 1.0:
        return f"{val:.0f}"
    if step >= 0.1:
        return f"{val:.1f}"
    if step >= 0.01:
        return f"{val:.2f}"
    if step >= 0.001:
        return f"{val:.3f}"
    return f"{val:.4g}"


class _AxisShim:
    """Minimal compatibility shim matching the subset of pg.AxisItem accessed by TelemetryPlotsWidget."""

    def __init__(self, canvas: "LiveCurrentCanvas", orientation: str) -> None:
        self._canvas = canvas
        self.orientation = orientation
        self.picture = None
        self.absolute_mode = False
        self.epoch_start_s: float = time.time()

    def enableAutoSIPrefix(self, _enable: bool) -> None:  # noqa: N802 (Qt/PG API)
        return

    def setTextPen(self, _pen) -> None:  # noqa: N802 (Qt/PG API)
        return

    def setPen(self, _pen) -> None:  # noqa: N802 (Qt/PG API)
        return


class _ViewBoxProxy:
    """Minimal compatibility proxy exposing state['mouseEnabled'] for tests."""

    def __init__(self) -> None:
        self.state: dict[str, list[bool]] = {"mouseEnabled": [True, False]}


class SelectionRegionProxy(QObject):
    """Lightweight LinearRegionItem-compatible state holder rendered directly inside LiveCurrentCanvas."""

    sigRegionChanged = Signal()

    def __init__(self, canvas: "LiveCurrentCanvas") -> None:
        super().__init__(canvas)
        self._canvas = canvas
        self._lo: float = 0.0
        self._hi: float = 1.0
        self._visible: bool = False

    def setRegion(self, bounds: tuple[float, float] | list[float]) -> None:  # noqa: N802 (PG API)
        lo, hi = float(bounds[0]), float(bounds[1])
        if hi < lo:
            lo, hi = hi, lo
        changed = (lo != self._lo) or (hi != self._hi)
        self._lo, self._hi = lo, hi
        if self._visible:
            self._canvas.update()
        if changed:
            self.sigRegionChanged.emit()

    def getRegion(self) -> tuple[float, float]:  # noqa: N802 (PG API)
        return (self._lo, self._hi)

    def setVisible(self, visible: bool) -> None:  # noqa: N802 (Qt/PG API)
        vis = bool(visible)
        if vis != self._visible:
            self._visible = vis
            self._canvas.update()

    def isVisible(self) -> bool:  # noqa: N802 (Qt/PG API)
        return self._visible


class LiveCurrentCanvas(QWidget):
    """High-speed immediate-mode QPainter current waveform plot widget."""

    sigXRangeChanged = Signal(object, object)
    selection_dragged = Signal(float, float)
    user_panned_or_zoomed = Signal()

    LEFT_MARGIN = 64
    RIGHT_MARGIN = 14
    TOP_MARGIN = 24
    BOTTOM_MARGIN = 36

    def __init__(self, palette: ThemePalette, title: str = "", parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._title = title
        self._palette = palette
        self._bg_color = QColor(palette.bg_plot)
        self._line_color = QColor(palette.current_line)
        self._text_primary = QColor(palette.text_primary)
        self._text_secondary = QColor(palette.text_secondary)
        self._border_color = QColor(palette.border)
        self._grid_color = QColor(palette.border)
        self._grid_alpha = float(palette.grid_alpha)
        self._sel_fill = QColor(148, 163, 184, 52)
        self._sel_edge = QColor("#cbd5e1")
        self._accent_color = QColor(palette.accent)
        self._show_grid_x = True
        self._show_grid_y = True

        self._y_label = "Current (µA)"
        self._x_label = "Elapsed Time (s)"
        self._absolute_time = False
        self._epoch_start_s = time.time()

        self._x_lo = 0.0
        self._x_hi = 1.0
        self._y_lo = 0.0
        self._y_hi = 1.0

        self._t_arr: np.ndarray = np.empty(0, dtype=np.float64)
        self._y_arr: np.ndarray = np.empty(0, dtype=np.float64)
        self._data_finite = True

        self._selection = SelectionRegionProxy(self)
        self._x_axis_shim = _AxisShim(self, "bottom")
        self._y_axis_shim = _AxisShim(self, "left")
        self._vb_proxy = _ViewBoxProxy()

        # Interaction state
        self._drag_mode: Optional[str] = None  # None | "pan" | "select" | "resize_lo" | "resize_hi"
        self._drag_start_px: float = 0.0
        self._drag_start_x: float = 0.0
        self._pan_start_lo: float = 0.0
        self._pan_start_hi: float = 1.0
        self._hover_edge: Optional[str] = None

        self._font_title = QFont()
        self._font_title.setPointSize(9)
        self._font_title.setBold(True)

        self._font_axis = QFont()
        self._font_axis.setPointSize(8)

        self._font_tick = QFont()
        self._font_tick.setPointSize(8)

        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setMouseTracking(True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumHeight(140)
        self.apply_theme(palette)

    @property
    def selection_region(self) -> SelectionRegionProxy:
        return self._selection

    def plot_rect(self) -> QRectF:
        w = max(1, self.width())
        h = max(1, self.height())
        pw = max(10.0, float(w - self.LEFT_MARGIN - self.RIGHT_MARGIN))
        ph = max(10.0, float(h - self.TOP_MARGIN - self.BOTTOM_MARGIN))
        return QRectF(float(self.LEFT_MARGIN), float(self.TOP_MARGIN), pw, ph)

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self._bg_color = QColor(palette.bg_plot)
        self._line_color = QColor(palette.current_line)
        self._text_primary = QColor(palette.text_primary)
        self._text_secondary = QColor(palette.text_secondary)
        self._border_color = QColor(palette.border)
        self._accent_color = QColor(palette.accent)
        self._grid_alpha = max(0.05, min(0.6, float(palette.grid_alpha)))
        grid_rgb = QColor(palette.text_secondary)
        grid_rgb.setAlphaF(self._grid_alpha * 0.75)
        self._grid_color = grid_rgb
        if palette.name == "dark":
            self._sel_fill = QColor(148, 163, 184, 52)
            self._sel_edge = QColor("#cbd5e1")
        else:
            self._sel_fill = QColor(100, 116, 139, 48)
            self._sel_edge = QColor("#64748b")
        self.update()

    def setBackground(self, color: str) -> None:  # noqa: N802 (PG API)
        self._bg_color = QColor(color)
        self.update()

    def showGrid(self, x: bool = True, y: bool = True, alpha: float = 0.25) -> None:  # noqa: N802 (PG API)
        self._show_grid_x = bool(x)
        self._show_grid_y = bool(y)
        self._grid_alpha = max(0.05, min(0.8, float(alpha)))
        grid_rgb = QColor(self._text_secondary)
        grid_rgb.setAlphaF(self._grid_alpha * 0.75)
        self._grid_color = grid_rgb
        self.update()

    def setLabel(self, axis: str, text: str, units: str = "") -> None:  # noqa: N802 (PG API)
        full = f"{text} ({units})" if units else text
        if axis == "left":
            if full != self._y_label:
                self._y_label = full
                self.update()
        elif axis == "bottom":
            if full != self._x_label:
                self._x_label = full
                self.update()

    def set_time_axis_mode(self, absolute_mode: bool, epoch_start_s: float) -> None:
        self._absolute_time = bool(absolute_mode)
        self._epoch_start_s = float(epoch_start_s)
        self._x_axis_shim.absolute_mode = self._absolute_time
        self._x_axis_shim.epoch_start_s = self._epoch_start_s
        self.update()

    def getAxis(self, name: str) -> _AxisShim:  # noqa: N802 (PG API)
        return self._y_axis_shim if name == "left" else self._x_axis_shim

    def getViewBox(self) -> _ViewBoxProxy:  # noqa: N802 (PG API)
        return self._vb_proxy

    def enableAutoRange(self, axis=None, enable: bool = True) -> None:  # noqa: N802 (PG API)
        return

    def viewRange(self) -> list[list[float]]:  # noqa: N802 (PG API)
        return [[self._x_lo, self._x_hi], [self._y_lo, self._y_hi]]

    def setXRange(self, lo: float, hi: float, padding: float = 0.0, emit_signal: bool = True) -> None:  # noqa: N802
        lo_f, hi_f = float(lo), float(hi)
        if not (math.isfinite(lo_f) and math.isfinite(hi_f)):
            return
        if hi_f <= lo_f:
            hi_f = lo_f + 0.01
        if padding and padding > 0.0:
            pad = (hi_f - lo_f) * float(padding)
            lo_f -= pad
            hi_f += pad
        if abs(lo_f - self._x_lo) < 1e-12 and abs(hi_f - self._x_hi) < 1e-12:
            return
        self._x_lo = lo_f
        self._x_hi = hi_f
        self.update()
        if emit_signal:
            self.sigXRangeChanged.emit(self, (self._x_lo, self._x_hi))

    def setYRange(self, lo: float, hi: float, padding: float = 0.0) -> None:  # noqa: N802 (PG API)
        lo_f, hi_f = float(lo), float(hi)
        if not (math.isfinite(lo_f) and math.isfinite(hi_f)):
            return
        if hi_f <= lo_f:
            hi_f = lo_f + 1.0
        if padding and padding > 0.0:
            pad = (hi_f - lo_f) * float(padding)
            lo_f -= pad
            hi_f += pad
        if abs(lo_f - self._y_lo) < 1e-12 and abs(hi_f - self._y_hi) < 1e-12:
            return
        self._y_lo = lo_f
        self._y_hi = hi_f
        self.update()

    def set_waveform(self, t_arr: np.ndarray, y_arr: np.ndarray, is_finite: bool = True) -> None:
        self._t_arr = t_arr
        self._y_arr = y_arr
        self._data_finite = bool(is_finite)
        self.update()

    def clear_waveform(self) -> None:
        self._t_arr = np.empty(0, dtype=np.float64)
        self._y_arr = np.empty(0, dtype=np.float64)
        self._data_finite = True
        self._x_lo = 0.0
        self._x_hi = 1.0
        self._y_lo = 0.0
        self._y_hi = 1.0
        self.update()

    # -------------------------------------------------------------- Coordinate helpers

    def _px_to_x(self, px: float, r: QRectF) -> float:
        frac = (px - r.left()) / max(1.0, r.width())
        return self._x_lo + frac * (self._x_hi - self._x_lo)

    def _x_to_px(self, x: float, r: QRectF) -> float:
        span = max(1e-12, self._x_hi - self._x_lo)
        return r.left() + ((x - self._x_lo) / span) * r.width()

    def _hit_test_selection_edge(self, px: float, r: QRectF) -> Optional[str]:
        if not self._selection.isVisible():
            return None
        lo, hi = self._selection.getRegion()
        lo_px = self._x_to_px(lo, r)
        hi_px = self._x_to_px(hi, r)
        if abs(px - lo_px) <= 6.0:
            return "resize_lo"
        if abs(px - hi_px) <= 6.0:
            return "resize_hi"
        return None

    # -------------------------------------------------------------- Mouse interactions

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt API)
        if event.button() != Qt.MouseButton.LeftButton:
            return super().mousePressEvent(event)
        r = self.plot_rect()
        pos = event.position()
        if not r.contains(pos):
            return
        if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
            self._drag_mode = "select"
            self._drag_start_x = self._px_to_x(pos.x(), r)
            self.selection_dragged.emit(self._drag_start_x, self._drag_start_x)
            event.accept()
            return
        edge = self._hit_test_selection_edge(pos.x(), r)
        if edge is not None:
            self._drag_mode = edge
            event.accept()
            return
        self._drag_mode = "pan"
        self._drag_start_px = pos.x()
        self._pan_start_lo = self._x_lo
        self._pan_start_hi = self._x_hi
        self.user_panned_or_zoomed.emit()
        event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt API)
        r = self.plot_rect()
        pos = event.position()
        if self._drag_mode == "select":
            cur_x = self._px_to_x(pos.x(), r)
            lo, hi = (self._drag_start_x, cur_x) if self._drag_start_x <= cur_x else (cur_x, self._drag_start_x)
            self.selection_dragged.emit(lo, hi)
            event.accept()
            return
        if self._drag_mode in ("resize_lo", "resize_hi"):
            cur_x = self._px_to_x(pos.x(), r)
            lo, hi = self._selection.getRegion()
            if self._drag_mode == "resize_lo":
                lo = cur_x
            else:
                hi = cur_x
            if hi < lo:
                lo, hi = hi, lo
                self._drag_mode = "resize_hi" if self._drag_mode == "resize_lo" else "resize_lo"
            self.selection_dragged.emit(lo, hi)
            event.accept()
            return
        if self._drag_mode == "pan":
            span = self._pan_start_hi - self._pan_start_lo
            dx_px = pos.x() - self._drag_start_px
            dx = (dx_px / max(1.0, r.width())) * span
            self.setXRange(self._pan_start_lo - dx, self._pan_start_hi - dx, padding=0.0, emit_signal=True)
            event.accept()
            return
        # Idle hover cursor feedback for selection edges
        edge = self._hit_test_selection_edge(pos.x(), r) if r.contains(pos) else None
        if edge != self._hover_edge:
            self._hover_edge = edge
            if edge is not None:
                self.setCursor(Qt.CursorShape.SizeHorCursor)
            else:
                self.unsetCursor()
            if self._selection.isVisible():
                self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton and self._drag_mode is not None:
            self._drag_mode = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802 (Qt API)
        r = self.plot_rect()
        pos = event.position()
        if not r.contains(pos):
            return super().wheelEvent(event)
        delta_y = event.angleDelta().y()
        if delta_y == 0:
            return
        self.user_panned_or_zoomed.emit()
        anchor_x = self._px_to_x(pos.x(), r)
        span = max(1e-4, self._x_hi - self._x_lo)
        factor = 0.8 if delta_y > 0 else 1.25
        new_span = max(1e-4, min(1e7, span * factor))
        rel = (anchor_x - self._x_lo) / span
        new_lo = anchor_x - rel * new_span
        new_hi = new_lo + new_span
        self.setXRange(new_lo, new_hi, padding=0.0, emit_signal=True)
        event.accept()

    # -------------------------------------------------------------- Fast QPainter render

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)

        w = self.width()
        h = self.height()
        painter.fillRect(0, 0, w, h, self._bg_color)

        r = self.plot_rect()
        x_lo, x_hi = self._x_lo, self._x_hi
        y_lo, y_hi = self._y_lo, self._y_hi
        x_span = max(1e-12, x_hi - x_lo)
        y_span = max(1e-12, y_hi - y_lo)

        # Title
        if self._title:
            painter.setFont(self._font_title)
            painter.setPen(self._text_primary)
            painter.drawText(
                QRectF(r.left(), 2.0, r.width(), self.TOP_MARGIN - 4.0),
                Qt.AlignmentFlag.AlignCenter,
                self._title,
            )

        # Grid + ticks
        painter.setFont(self._font_tick)
        fm_tick = QFontMetrics(self._font_tick)
        y_step = _nice_step(y_span, target_ticks=max(3, min(8, int(r.height() // 48))))
        y_ticks = _compute_nice_ticks(y_lo, y_hi, target_ticks=max(3, min(8, int(r.height() // 48))))
        x_target = max(4, min(12, int(r.width() // 96)))
        x_step = _nice_step(x_span, target_ticks=x_target)
        x_ticks = _compute_nice_ticks(x_lo, x_hi, target_ticks=x_target)

        grid_pen = QPen(self._grid_color, 1.0, Qt.PenStyle.SolidLine)
        axis_text_pen = QPen(self._text_secondary)

        # Horizontal grid lines & Y tick labels
        for yv in y_ticks:
            py = r.bottom() - ((yv - y_lo) / y_span) * r.height()
            if r.top() - 1.0 <= py <= r.bottom() + 1.0:
                if self._show_grid_y:
                    painter.setPen(grid_pen)
                    painter.drawLine(QPointF(r.left(), py), QPointF(r.right(), py))
                painter.setPen(axis_text_pen)
                label = _format_tick_value(yv, y_step)
                painter.drawText(
                    QRectF(18.0, py - fm_tick.height() * 0.5, self.LEFT_MARGIN - 24.0, float(fm_tick.height())),
                    Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                    label,
                )

        # Vertical grid lines & X tick labels
        use_abs = self._absolute_time
        epoch_s = self._epoch_start_s
        for xv in x_ticks:
            px = r.left() + ((xv - x_lo) / x_span) * r.width()
            if r.left() - 1.0 <= px <= r.right() + 1.0:
                if self._show_grid_x:
                    painter.setPen(grid_pen)
                    painter.drawLine(QPointF(px, r.top()), QPointF(px, r.bottom()))
                painter.setPen(axis_text_pen)
                if use_abs:
                    try:
                        label = datetime.fromtimestamp(epoch_s + xv).strftime("%H:%M:%S")
                    except (OverflowError, OSError, ValueError):
                        label = ""
                else:
                    label = _format_tick_value(xv, x_step)
                painter.drawText(
                    QRectF(px - 36.0, r.bottom() + 4.0, 72.0, 16.0),
                    Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                    label,
                )

        # Axis titles
        painter.setFont(self._font_axis)
        painter.setPen(axis_text_pen)
        painter.drawText(
            QRectF(r.left(), float(h - 17), r.width(), 15.0),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
            self._x_label,
        )
        painter.save()
        painter.translate(12.0, r.center().y())
        painter.rotate(-90.0)
        painter.drawText(
            QRectF(-r.height() * 0.5, -8.0, r.height(), 16.0),
            Qt.AlignmentFlag.AlignCenter,
            self._y_label,
        )
        painter.restore()

        # Clip to plot region for waveform and selection overlay
        painter.save()
        painter.setClipRect(r)

        # Waveform polyline
        t_arr = self._t_arr
        y_arr = self._y_arr
        if t_arr.size >= 2 and y_arr.size == t_arr.size:
            sx = r.width() / x_span
            sy = r.height() / y_span
            r_left = r.left()
            r_bottom = r.bottom()
            y_px_lo = r.top() - 2048.0
            y_px_hi = r.bottom() + 2048.0

            px_arr = r_left + (t_arr - x_lo) * sx
            py_arr = r_bottom - (y_arr - y_lo) * sy

            pen = QPen(self._line_color, 1.0)
            pen.setCosmetic(True)
            painter.setPen(pen)

            if self._data_finite:
                py_clamped = np.clip(py_arr, y_px_lo, y_px_hi)
                poly = QPolygonF(list(map(QPointF, px_arr.tolist(), py_clamped.tolist())))
                painter.drawPolyline(poly)
            else:
                valid = np.isfinite(px_arr) & np.isfinite(py_arr)
                if np.any(valid):
                    py_safe = np.clip(np.where(valid, py_arr, 0.0), y_px_lo, y_px_hi)
                    px_list = px_arr.tolist()
                    py_list = py_safe.tolist()
                    v_list = valid.tolist()
                    start: Optional[int] = None
                    n = len(v_list)
                    for idx in range(n + 1):
                        ok = v_list[idx] if idx < n else False
                        if ok and start is None:
                            start = idx
                        elif not ok and start is not None:
                            if idx - start >= 2:
                                seg = QPolygonF(
                                    list(map(QPointF, px_list[start:idx], py_list[start:idx]))
                                )
                                painter.drawPolyline(seg)
                            start = None
        elif t_arr.size == 1 and y_arr.size == 1 and math.isfinite(t_arr[0]) and math.isfinite(y_arr[0]):
            px = r.left() + (float(t_arr[0]) - x_lo) / x_span * r.width()
            py = r.bottom() - (float(y_arr[0]) - y_lo) / y_span * r.height()
            painter.setPen(QPen(self._line_color, 3.0))
            painter.drawPoint(QPointF(px, py))

        # Selection region overlay
        if self._selection.isVisible():
            slo, shi = self._selection.getRegion()
            spx0 = r.left() + ((slo - x_lo) / x_span) * r.width()
            spx1 = r.left() + ((shi - x_lo) / x_span) * r.width()
            if spx1 < spx0:
                spx0, spx1 = spx1, spx0
            painter.fillRect(QRectF(spx0, r.top(), max(1.0, spx1 - spx0), r.height()), self._sel_fill)
            lo_pen = QPen(
                self._accent_color if self._hover_edge == "resize_lo" or self._drag_mode == "resize_lo" else self._sel_edge,
                1.6,
                Qt.PenStyle.DashLine,
            )
            hi_pen = QPen(
                self._accent_color if self._hover_edge == "resize_hi" or self._drag_mode == "resize_hi" else self._sel_edge,
                1.6,
                Qt.PenStyle.DashLine,
            )
            painter.setPen(lo_pen)
            painter.drawLine(QPointF(spx0, r.top()), QPointF(spx0, r.bottom()))
            painter.setPen(hi_pen)
            painter.drawLine(QPointF(spx1, r.top()), QPointF(spx1, r.bottom()))

        painter.restore()

        # Crisp plot border frame
        painter.setPen(QPen(self._border_color, 1.0))
        painter.drawRect(r)
        painter.end()


class _OverviewCurveProxy:
    """Minimal PlotDataItem-compatible shim exposing getData() / setData() for tests."""

    def __init__(self, strip: "LiveOverviewStrip") -> None:
        self._strip = strip

    def getData(self) -> tuple[np.ndarray, np.ndarray]:  # noqa: N802 (PG API)
        return self._strip._t_arr, self._strip._y_arr

    def setData(self, x, y, **_kwargs) -> None:  # noqa: N802 (PG API)
        t_a = x if isinstance(x, np.ndarray) else np.asarray(x, dtype=np.float64)
        y_a = y if isinstance(y, np.ndarray) else np.asarray(y, dtype=np.float64)
        self._strip.set_waveform(t_a, y_a)


class LiveLogicStrip(QWidget):
    """Immediate-mode QPainter digital logic channel strip (D0-D7), pixel-aligned with LiveCurrentCanvas."""

    LEFT_MARGIN = LiveCurrentCanvas.LEFT_MARGIN
    RIGHT_MARGIN = LiveCurrentCanvas.RIGHT_MARGIN

    def __init__(self, palette: ThemePalette, colors: tuple[str, ...], parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._palette = palette
        self._colors = [QColor(c) for c in colors]
        self._bg_color = QColor(palette.bg_plot)
        self._border_color = QColor(palette.border)
        self._text_color = QColor(palette.text_secondary)
        self._active_channels: list[int] = [0, 1]
        self._t_arr = np.empty(0, dtype=np.float64)
        self._d_arr = np.empty(0, dtype=np.uint8)
        self._x_lo = 0.0
        self._x_hi = 1.0
        self._font_lbl = QFont()
        self._font_lbl.setPointSize(8)
        self._font_lbl.setBold(True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.apply_theme(palette)

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self._bg_color = QColor(palette.bg_plot)
        self._border_color = QColor(palette.border)
        self._text_color = QColor(palette.text_secondary)
        self.update()

    def set_channels(self, active_channels: list[int]) -> None:
        self._active_channels = list(active_channels)
        if self._active_channels:
            self.setFixedHeight(10 + len(self._active_channels) * 22)
        self.update()

    def set_data(self, t_arr: np.ndarray, dig_arr: np.ndarray, x_lo: float, x_hi: float) -> None:
        self._t_arr = t_arr
        self._d_arr = dig_arr
        self._x_lo = float(x_lo)
        self._x_hi = float(x_hi) if x_hi > x_lo else float(x_lo) + 0.01
        self.update()

    def clear(self) -> None:
        self._t_arr = np.empty(0, dtype=np.float64)
        self._d_arr = np.empty(0, dtype=np.uint8)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        w = self.width()
        h = self.height()
        painter.fillRect(0, 0, w, h, self._bg_color)

        active = self._active_channels
        if not active:
            painter.end()
            return

        r = QRectF(float(self.LEFT_MARGIN), 4.0, max(10.0, float(w - self.LEFT_MARGIN - self.RIGHT_MARGIN)), max(10.0, float(h - 8)))
        n_ch = len(active)
        row_h = r.height() / n_ch
        x_lo, x_hi = self._x_lo, self._x_hi
        x_span = max(1e-12, x_hi - x_lo)

        painter.setFont(self._font_lbl)
        # Draw channel labels + faint baselines
        base_pen = QPen(self._border_color, 1.0)
        for idx, ch in enumerate(active):
            y_base = r.bottom() - idx * row_h - 3.0
            painter.setPen(base_pen)
            painter.drawLine(QPointF(r.left(), y_base), QPointF(r.right(), y_base))
            painter.setPen(self._text_color)
            painter.drawText(
                QRectF(4.0, r.bottom() - (idx + 1) * row_h, self.LEFT_MARGIN - 10.0, row_h),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"D{ch}",
            )

        t_arr = self._t_arr
        d_arr = self._d_arr
        if t_arr.size >= 2 and d_arr.size == t_arr.size:
            painter.save()
            painter.setClipRect(r)
            sx = r.width() / x_span
            px_arr = r.left() + (t_arr - x_lo) * sx
            px_start = float(px_arr[0])
            px_end = float(px_arr[-1])
            for idx, ch in enumerate(active):
                y_base = r.bottom() - idx * row_h - 3.0
                y_high = y_base - max(6.0, row_h - 7.0)
                bits = (d_arr >> ch) & 1
                edges = np.flatnonzero(bits[1:] != bits[:-1]) + 1
                b0 = int(bits[0])
                if edges.size == 0:
                    y_flat = y_high if b0 else y_base
                    pen = QPen(self._colors[ch], 1.4)
                    pen.setCosmetic(True)
                    painter.setPen(pen)
                    painter.drawLine(QPointF(px_start, y_flat), QPointF(px_end, y_flat))
                else:
                    ex = np.repeat(px_arr[edges], 2)
                    b_prev = bits[edges - 1]
                    b_cur = bits[edges]
                    y_prev = np.where(b_prev != 0, y_high, y_base)
                    y_cur = np.where(b_cur != 0, y_high, y_base)
                    ey = np.empty(edges.size * 2, dtype=np.float64)
                    ey[0::2] = y_prev
                    ey[1::2] = y_cur
                    all_x = np.empty(ex.size + 2, dtype=np.float64)
                    all_y = np.empty(ey.size + 2, dtype=np.float64)
                    all_x[0] = px_start
                    all_y[0] = y_high if b0 else y_base
                    all_x[1:-1] = ex
                    all_y[1:-1] = ey
                    all_x[-1] = px_end
                    all_y[-1] = y_high if int(bits[-1]) else y_base
                    pen = QPen(self._colors[ch], 1.4)
                    pen.setCosmetic(True)
                    painter.setPen(pen)
                    painter.drawPolyline(QPolygonF(list(map(QPointF, all_x.tolist(), all_y.tolist()))))
            painter.restore()

        painter.setPen(QPen(self._border_color, 1.0))
        painter.drawRect(r)
        painter.end()


class LiveOverviewStrip(QWidget):
    """Immediate-mode QPainter full-capture overview minimap with draggable/resizable gray viewport box."""

    def __init__(self, palette: ThemePalette, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._palette = palette
        self._bg_color = QColor(palette.bg_plot)
        self._border_color = QColor(palette.border)
        self._line_color = QColor(palette.current_line)
        self._ov_fill = QColor(148, 163, 184, 72)
        self._ov_edge = QColor("#cbd5e1")
        self._accent_color = QColor(palette.accent)

        self._t_arr = np.empty(0, dtype=np.float64)
        self._y_arr = np.empty(0, dtype=np.float64)
        self._x_lo = 0.0
        self._x_hi = 1.0
        self._y_lo = 0.0
        self._y_hi = 1.0

        self._region = SelectionRegionProxy(self)  # type: ignore[arg-type]
        self._curve = _OverviewCurveProxy(self)

        self._drag_mode: Optional[str] = None  # None | "move" | "resize_lo" | "resize_hi"
        self._drag_start_x = 0.0
        self._drag_start_lo = 0.0
        self._drag_start_hi = 1.0
        self._hover_edge: Optional[str] = None

        self.setFixedHeight(56)
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setToolTip("Full capture overview — drag or resize the gray box to pan/zoom, or click to jump.")
        self.apply_theme(palette)

    @property
    def region(self) -> SelectionRegionProxy:
        return self._region

    @property
    def curve(self) -> _OverviewCurveProxy:
        return self._curve

    def apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self._bg_color = QColor(palette.bg_plot)
        self._border_color = QColor(palette.border)
        self._line_color = QColor(palette.current_line)
        self._accent_color = QColor(palette.accent)
        if palette.name == "dark":
            self._ov_fill = QColor(148, 163, 184, 72)
            self._ov_edge = QColor("#cbd5e1")
        else:
            self._ov_fill = QColor(100, 116, 139, 68)
            self._ov_edge = QColor("#64748b")
        self.update()

    def set_waveform(
        self,
        t_arr: np.ndarray,
        y_arr: np.ndarray,
        t_min: Optional[float] = None,
        t_max: Optional[float] = None,
    ) -> None:
        self._t_arr = t_arr
        self._y_arr = y_arr
        if t_arr.size:
            x0 = float(t_min) if t_min is not None else float(t_arr[0])
            x1 = float(t_max) if t_max is not None else float(t_arr[-1])
            self._x_lo = x0
            self._x_hi = max(x0 + 0.01, x1)
            finite = y_arr[np.isfinite(y_arr)]
            if finite.size:
                ymin = float(np.min(finite))
                ymax = float(np.max(finite))
                if ymin >= 0.0:
                    self._y_lo = 0.0
                    self._y_hi = max(ymax * 1.08, 1e-3)
                else:
                    span = max(ymax - ymin, 1e-3)
                    self._y_lo = ymin - 0.05 * span
                    self._y_hi = ymax + 0.05 * span
        else:
            self._x_lo, self._x_hi = 0.0, 1.0
            self._y_lo, self._y_hi = 0.0, 1.0
        self.update()

    def clear(self) -> None:
        self._t_arr = np.empty(0, dtype=np.float64)
        self._y_arr = np.empty(0, dtype=np.float64)
        self._x_lo, self._x_hi = 0.0, 1.0
        self._y_lo, self._y_hi = 0.0, 1.0
        self._region.setVisible(False)
        self.update()

    def _plot_rect(self) -> QRectF:
        return QRectF(1.0, 2.0, max(10.0, float(self.width() - 2)), max(10.0, float(self.height() - 4)))

    def _px_to_x(self, px: float, r: QRectF) -> float:
        return self._x_lo + ((px - r.left()) / max(1.0, r.width())) * (self._x_hi - self._x_lo)

    def _x_to_px(self, x: float, r: QRectF) -> float:
        return r.left() + ((x - self._x_lo) / max(1e-12, self._x_hi - self._x_lo)) * r.width()

    def _hit_test(self, px: float, r: QRectF) -> Optional[str]:
        if not self._region.isVisible():
            return None
        lo, hi = self._region.getRegion()
        lo_px = self._x_to_px(lo, r)
        hi_px = self._x_to_px(hi, r)
        if abs(px - lo_px) <= 6.0:
            return "resize_lo"
        if abs(px - hi_px) <= 6.0:
            return "resize_hi"
        if lo_px <= px <= hi_px:
            return "move"
        return None

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt API)
        if event.button() != Qt.MouseButton.LeftButton or self._t_arr.size == 0:
            return super().mousePressEvent(event)
        r = self._plot_rect()
        px = event.position().x()
        hit = self._hit_test(px, r)
        lo, hi = self._region.getRegion()
        if hit is not None:
            self._drag_mode = hit
            self._drag_start_x = self._px_to_x(px, r)
            self._drag_start_lo = lo
            self._drag_start_hi = hi
            event.accept()
            return
        # Click outside viewport box -> jump centered on click
        click_x = self._px_to_x(px, r)
        span = max(0.01, hi - lo)
        if span < (self._x_hi - self._x_lo):
            new_lo = max(self._x_lo, min(self._x_hi - span, click_x - span * 0.5))
            self._region.setRegion((new_lo, new_lo + span))
            event.accept()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt API)
        r = self._plot_rect()
        px = event.position().x()
        if self._drag_mode is not None:
            cur_x = self._px_to_x(px, r)
            if self._drag_mode == "move":
                span = self._drag_start_hi - self._drag_start_lo
                dx = cur_x - self._drag_start_x
                new_lo = max(self._x_lo, min(self._x_hi - span, self._drag_start_lo + dx))
                self._region.setRegion((new_lo, new_lo + span))
            elif self._drag_mode == "resize_lo":
                new_lo = max(self._x_lo, min(self._drag_start_hi - 1e-4, cur_x))
                self._region.setRegion((new_lo, self._drag_start_hi))
            elif self._drag_mode == "resize_hi":
                new_hi = min(self._x_hi, max(self._drag_start_lo + 1e-4, cur_x))
                self._region.setRegion((self._drag_start_lo, new_hi))
            event.accept()
            return
        hit = self._hit_test(px, r)
        if hit != self._hover_edge:
            self._hover_edge = hit
            if hit in ("resize_lo", "resize_hi"):
                self.setCursor(Qt.CursorShape.SizeHorCursor)
            elif hit == "move":
                self.setCursor(Qt.CursorShape.OpenHandCursor)
            else:
                self.unsetCursor()
            if self._region.isVisible():
                self.update()
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:  # noqa: N802 (Qt API)
        if event.button() == Qt.MouseButton.LeftButton and self._drag_mode is not None:
            self._drag_mode = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        w = self.width()
        h = self.height()
        painter.fillRect(0, 0, w, h, self._bg_color)
        r = self._plot_rect()

        t_arr = self._t_arr
        y_arr = self._y_arr
        x_lo, x_hi = self._x_lo, self._x_hi
        x_span = max(1e-12, x_hi - x_lo)
        y_span = max(1e-12, self._y_hi - self._y_lo)

        if t_arr.size >= 2 and y_arr.size == t_arr.size:
            painter.save()
            painter.setClipRect(r)
            px = r.left() + (t_arr - x_lo) * (r.width() / x_span)
            py = r.bottom() - (y_arr - self._y_lo) * (r.height() / y_span)
            pen = QPen(self._line_color, 1.0)
            pen.setCosmetic(True)
            painter.setPen(pen)
            if np.all(np.isfinite(py)):
                painter.drawPolyline(QPolygonF(list(map(QPointF, px.tolist(), py.tolist()))))
            else:
                valid = np.isfinite(px) & np.isfinite(py)
                if np.any(valid):
                    px_l = px.tolist()
                    py_l = np.where(valid, py, 0.0).tolist()
                    v_l = valid.tolist()
                    start: Optional[int] = None
                    for idx in range(len(v_l) + 1):
                        ok = v_l[idx] if idx < len(v_l) else False
                        if ok and start is None:
                            start = idx
                        elif not ok and start is not None:
                            if idx - start >= 2:
                                painter.drawPolyline(QPolygonF(list(map(QPointF, px_l[start:idx], py_l[start:idx]))))
                            start = None
            painter.restore()

        if self._region.isVisible():
            lo, hi = self._region.getRegion()
            s0 = max(r.left(), min(r.right(), self._x_to_px(lo, r)))
            s1 = max(r.left(), min(r.right(), self._x_to_px(hi, r)))
            if s1 < s0:
                s0, s1 = s1, s0
            painter.fillRect(QRectF(s0, r.top(), max(2.0, s1 - s0), r.height()), self._ov_fill)
            lo_c = self._accent_color if (self._hover_edge == "resize_lo" or self._drag_mode == "resize_lo") else self._ov_edge
            hi_c = self._accent_color if (self._hover_edge == "resize_hi" or self._drag_mode == "resize_hi") else self._ov_edge
            painter.setPen(QPen(lo_c, 1.2))
            painter.drawLine(QPointF(s0, r.top()), QPointF(s0, r.bottom()))
            painter.setPen(QPen(hi_c, 1.2))
            painter.drawLine(QPointF(s1, r.top()), QPointF(s1, r.bottom()))

        painter.setPen(QPen(self._border_color, 1.0))
        painter.drawRect(QRectF(0.5, 0.5, float(w - 1), float(h - 1)))
        painter.end()
