"""Reusable UI components: SectionCard, KPI cards, status badges, and smart unit formatters."""

from __future__ import annotations

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPainterPath
from PySide6.QtWidgets import (
    QAbstractButton,
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)


def format_duration(seconds: float | None) -> str:
    """Format seconds as HH:MM:SS."""
    if seconds is None or seconds < 0:
        return "--:--:--"
    total = int(round(seconds))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_current(current_ua: float, force_unit: str | None = None) -> str:
    """Format current in µA or mA.

    If `force_unit` is "mA" or "uA", uses that unit so KPIs stay consistent
    with the active graph Y-axis scale. Otherwise auto-scales at 1000 µA (1 mA).
    """
    if force_unit == "mA":
        return f"{current_ua / 1000.0:.3f} mA"
    if force_unit == "uA":
        return f"{current_ua:.1f} µA"
    if abs(current_ua) >= 1000.0:
        return f"{current_ua / 1000.0:.3f} mA"
    return f"{current_ua:.1f} µA"


def format_charge(charge_mah: float, force_unit: str | None = None) -> str:
    """Format consumed charge in µAh or mAh based on graph scale."""
    if force_unit == "uAh":
        return f"{charge_mah * 1000.0:.2f} µAh"
    if force_unit == "mAh":
        return f"{charge_mah:.4f} mAh"
    if abs(charge_mah) < 1.0:
        return f"{charge_mah * 1000.0:.2f} µAh"
    return f"{charge_mah:.4f} mAh"


class StatusBadge(QLabel):
    """Compact pill badge showing connection, power, or state-machine status."""

    def __init__(self, text: str = "IDLE", color: str = "#64748b", parent=None) -> None:
        super().__init__(text, parent)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.set_badge(text, color)

    def set_badge(self, text: str, bg_color: str, fg_color: str = "#ffffff") -> None:
        self.setText(text)
        self.setStyleSheet(
            f"background-color: {bg_color}; color: {fg_color}; "
            "border-radius: 10px; padding: 3px 10px; "
            "font-weight: 700; font-size: 11px;"
        )


class SectionCard(QFrame):
    """Clean bordered panel replacing QGroupBox so titles never clip half-light/half-dark."""

    def __init__(self, title: str, parent=None) -> None:
        super().__init__(parent)
        self.setProperty("role", "section_card")
        self.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Preferred)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        self._header = QFrame(self)
        self._header.setProperty("role", "section_header")
        self._header_layout = QHBoxLayout(self._header)
        self._header_layout.setContentsMargins(9, 4, 9, 4)
        self._header_layout.setSpacing(6)

        self._title_lbl = QLabel(title.upper(), self._header)
        self._title_lbl.setProperty("role", "section_title")
        self._header_layout.addWidget(self._title_lbl)
        self._header_layout.addStretch()

        self._body = QWidget(self)
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(8, 5, 8, 6)
        self._body_layout.setSpacing(4)

        outer.addWidget(self._header)
        outer.addWidget(self._body, stretch=1)

    @property
    def body_layout(self) -> QVBoxLayout:
        return self._body_layout

    def add_header_widget(self, widget: QWidget) -> None:
        self._header_layout.addWidget(widget)


class KpiCard(QFrame):
    """Compact high-density live-measurement readout card.

    NOTE: `_sub_lbl` is ALWAYS parented to this card and added to the layout so
    updating its visibility can never detach it into a stray top-level window.
    """

    def __init__(self, title: str, initial_value: str = "--", subtitle: str = "", parent=None) -> None:
        super().__init__(parent)
        self.setProperty("role", "kpi_card")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(7, 3, 7, 3)
        layout.setSpacing(0)

        self._title_lbl = QLabel(title.upper(), self)
        self._title_lbl.setProperty("role", "muted")
        self._title_lbl.setStyleSheet("font-size: 9px; font-weight: 600; letter-spacing: 0.3px;")

        self._value_lbl = QLabel(initial_value, self)
        self._value_lbl.setStyleSheet("font-size: 13px; font-weight: 700;")

        self._sub_lbl = QLabel(subtitle, self)
        self._sub_lbl.setProperty("role", "muted")
        self._sub_lbl.setStyleSheet("font-size: 9px;")

        layout.addWidget(self._title_lbl)
        layout.addWidget(self._value_lbl)
        layout.addWidget(self._sub_lbl)
        self._sub_lbl.setVisible(bool(subtitle))
        self._last_value: str = initial_value
        self._last_color: str | None = None
        self._last_subtitle: str = subtitle

    def set_value(self, value: str, subtitle: str | None = None, color: str | None = None) -> None:
        if value != self._last_value:
            self._last_value = value
            self._value_lbl.setText(value)
        if color != self._last_color:
            self._last_color = color
            if color:
                self._value_lbl.setStyleSheet(f"font-size: 13px; font-weight: 700; color: {color};")
            else:
                self._value_lbl.setStyleSheet("font-size: 13px; font-weight: 700;")
        if subtitle is not None and subtitle != self._last_subtitle:
            self._last_subtitle = subtitle
            self._sub_lbl.setText(subtitle)
            self._sub_lbl.setVisible(bool(subtitle))


class ToggleSwitch(QAbstractButton):
    """Sleek pill-shaped toggle switch matching nRF Power Profiler v4.4.1."""

    def __init__(
        self,
        parent=None,
        on_color: str = "#22c55e",
        off_color: str = "#475569",
        thumb_color: str = "#f8fafc",
    ) -> None:
        super().__init__(parent)
        self.setCheckable(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFixedSize(44, 22)
        self._on_color = QColor(on_color)
        self._off_color = QColor(off_color)
        self._thumb_color = QColor(thumb_color)
        self.toggled.connect(lambda _c: self.update())

    def set_colors(self, on_color: str, off_color: str, thumb_color: str = "#f8fafc") -> None:
        self._on_color = QColor(on_color)
        self._off_color = QColor(off_color)
        self._thumb_color = QColor(thumb_color)
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802 (Qt API)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w = float(self.width())
        h = float(self.height())
        radius = h / 2.0

        track_color = self._on_color if self.isChecked() else self._off_color
        if not self.isEnabled():
            track_color = QColor(track_color)
            track_color.setAlpha(110)

        track = QPainterPath()
        track.addRoundedRect(QRectF(1.0, 1.0, w - 2.0, h - 2.0), radius - 1.0, radius - 1.0)
        painter.fillPath(track, track_color)

        margin = 3.0
        thumb_d = h - 2.0 * margin
        thumb_x = (w - margin - thumb_d) if self.isChecked() else margin
        thumb_col = QColor(self._thumb_color)
        if not self.isEnabled():
            thumb_col.setAlpha(170)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(thumb_col)
        painter.drawEllipse(QRectF(thumb_x, margin, thumb_d, thumb_d))
        painter.end()
