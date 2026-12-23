"""Dark and Light engineering-tool themes for Qt widgets and PyQtGraph plots."""

from __future__ import annotations

from dataclasses import dataclass

from config.settings import RESOURCE_ROOT


@dataclass(frozen=True)
class ThemePalette:
    name: str
    bg_window: str
    bg_panel: str
    bg_header: str
    bg_card: str
    bg_input: str
    bg_plot: str
    border: str
    text_primary: str
    text_secondary: str
    accent: str
    accent_hover: str
    success: str
    warning: str
    danger: str
    danger_hover: str
    voltage_line: str
    ref_curve_line: str
    current_line: str
    soc_line: str
    capacity_line: str
    grid_alpha: float


DARK_PALETTE = ThemePalette(
    name="dark",
    bg_window="#0f172a",
    bg_panel="#1e293b",
    bg_header="#172133",
    bg_card="#162032",
    bg_input="#0b1220",
    bg_plot="#0b1220",
    border="#334155",
    text_primary="#f1f5f9",
    text_secondary="#94a3b8",
    accent="#38bdf8",
    accent_hover="#0ea5e9",
    success="#22c55e",
    warning="#f59e0b",
    danger="#ef4444",
    danger_hover="#dc2626",
    voltage_line="#38bdf8",
    ref_curve_line="#64748b",
    current_line="#f59e0b",
    soc_line="#22c55e",
    capacity_line="#a78bfa",
    grid_alpha=0.22,
)

LIGHT_PALETTE = ThemePalette(
    name="light",
    bg_window="#f1f5f9",
    bg_panel="#ffffff",
    bg_header="#e2e8f0",
    bg_card="#f8fafc",
    bg_input="#ffffff",
    bg_plot="#ffffff",
    border="#cbd5e1",
    text_primary="#0f172a",
    text_secondary="#475569",
    accent="#0284c7",
    accent_hover="#0369a1",
    success="#16a34a",
    warning="#d97706",
    danger="#dc2626",
    danger_hover="#b91c1c",
    voltage_line="#0284c7",
    ref_curve_line="#94a3b8",
    current_line="#d97706",
    soc_line="#16a34a",
    capacity_line="#7c3aed",
    grid_alpha=0.25,
)


def get_palette(theme_name: str) -> ThemePalette:
    return LIGHT_PALETTE if theme_name.lower() == "light" else DARK_PALETTE


def build_stylesheet(palette: ThemePalette) -> str:
    """Return a clean cross-platform QSS stylesheet with zero clipped backgrounds."""
    chevron_file = "chevron_down_light.svg" if palette.name == "light" else "chevron_down_dark.svg"
    chevron_path = (RESOURCE_ROOT / "gui" / "assets" / chevron_file).as_posix()
    return f"""
    QMainWindow, QDialog {{
        background-color: {palette.bg_window};
        color: {palette.text_primary};
        font-family: "Segoe UI", "Inter", "Noto Sans", sans-serif;
        font-size: 12px;
    }}
    QWidget {{
        color: {palette.text_primary};
    }}
    QScrollArea, QScrollArea > QWidget, QScrollArea > QWidget > QWidget {{
        background-color: {palette.bg_window};
        border: none;
    }}
    QSplitter::handle {{
        background-color: {palette.border};
    }}
    QSplitter::handle:horizontal {{
        width: 4px;
    }}
    QSplitter::handle:vertical {{
        height: 4px;
    }}
    QFrame[role="section_card"] {{
        background-color: {palette.bg_panel};
        border: 1px solid {palette.border};
        border-radius: 8px;
    }}
    QFrame[role="section_header"] {{
        background-color: {palette.bg_header};
        border-bottom: 1px solid {palette.border};
        border-top-left-radius: 7px;
        border-top-right-radius: 7px;
    }}
    QLabel[role="section_title"] {{
        color: {palette.accent};
        font-size: 11px;
        font-weight: 700;
        letter-spacing: 0.6px;
        background: transparent;
    }}
    QLabel {{
        color: {palette.text_primary};
        background: transparent;
    }}
    QLabel[role="muted"] {{
        color: {palette.text_secondary};
        font-size: 11px;
    }}
    QLabel[role="warning_banner"] {{
        background-color: {palette.bg_card};
        border: 1px solid {palette.warning};
        border-radius: 5px;
        padding: 3px 6px;
        color: {palette.warning};
        font-size: 10px;
        font-weight: 600;
    }}
    QLabel[role="sim_banner"] {{
        background-color: {palette.bg_card};
        border: 1px solid {palette.accent};
        border-radius: 5px;
        padding: 2px 8px;
        color: {palette.accent};
        font-size: 10px;
        font-weight: 600;
    }}
    QFrame[role="kpi_card"] {{
        background-color: {palette.bg_card};
        border: 1px solid {palette.border};
        border-radius: 7px;
    }}
    QPlainTextEdit[role="cmd_log"] {{
        background-color: {palette.bg_input};
        border: none;
        border-bottom-left-radius: 7px;
        border-bottom-right-radius: 7px;
        color: {palette.text_primary};
        font-family: "Cascadia Mono", "Consolas", "JetBrains Mono", monospace;
        font-size: 11px;
        padding: 4px 6px;
    }}
    QToolTip {{
        background-color: {palette.bg_panel};
        color: {palette.text_primary};
        border: 1px solid {palette.accent};
        border-radius: 4px;
        padding: 6px;
        font-size: 11px;
    }}
    QComboBox, QSpinBox, QDoubleSpinBox, QLineEdit, QTextEdit {{
        background-color: {palette.bg_input};
        border: 1px solid {palette.border};
        border-radius: 4px;
        padding: 2px 5px;
        color: {palette.text_primary};
        min-height: 19px;
    }}
    QComboBox {{
        padding-right: 22px;
    }}
    QComboBox:focus, QSpinBox:focus, QDoubleSpinBox:focus, QLineEdit:focus, QTextEdit:focus {{
        border-color: {palette.accent};
    }}
    QComboBox::drop-down {{
        subcontrol-origin: padding;
        subcontrol-position: top right;
        width: 20px;
        border-left: 1px solid {palette.border};
        border-top-right-radius: 4px;
        border-bottom-right-radius: 4px;
        background-color: {palette.bg_card};
    }}
    QComboBox::drop-down:hover {{
        background-color: {palette.bg_header};
    }}
    QComboBox::down-arrow {{
        image: url("{chevron_path}");
        width: 11px;
        height: 11px;
    }}
    QComboBox QAbstractItemView {{
        background-color: {palette.bg_panel};
        color: {palette.text_primary};
        border: 1px solid {palette.border};
        selection-background-color: {palette.accent};
        selection-color: #ffffff;
        padding: 2px;
    }}
    QPushButton {{
        background-color: {palette.bg_card};
        border: 1px solid {palette.border};
        border-radius: 4px;
        padding: 2px 8px;
        color: {palette.text_primary};
        font-weight: 600;
        min-height: 20px;
    }}
    QPushButton:hover {{
        border-color: {palette.accent};
        color: {palette.accent};
    }}
    QPushButton:disabled {{
        color: {palette.text_secondary};
        border-color: {palette.border};
        background-color: {palette.bg_window};
    }}
    QPushButton[role="primary"] {{
        background-color: {palette.accent};
        border: 1px solid {palette.accent};
        color: #ffffff;
    }}
    QPushButton[role="primary"]:hover {{
        background-color: {palette.accent_hover};
        color: #ffffff;
    }}
    QPushButton[role="success"] {{
        background-color: {palette.success};
        border: 1px solid {palette.success};
        color: #052e16;
    }}
    QPushButton[role="warning"] {{
        background-color: {palette.warning};
        border: 1px solid {palette.warning};
        color: #0f172a;
    }}
    QPushButton[role="primary"]:disabled,
    QPushButton[role="success"]:disabled,
    QPushButton[role="warning"]:disabled {{
        background-color: {palette.bg_window};
        border: 1px solid {palette.border};
        color: {palette.text_secondary};
    }}
    QPushButton[role="emergency"] {{
        background-color: {palette.danger};
        border: 2px solid #fca5a5;
        color: #ffffff;
        font-weight: 700;
        font-size: 12px;
        padding: 5px 14px;
        letter-spacing: 0.4px;
    }}
    QPushButton[role="emergency"]:hover {{
        background-color: {palette.danger_hover};
        color: #ffffff;
    }}
    QPushButton[role="compact"] {{
        padding: 2px 8px;
        min-height: 20px;
        font-size: 11px;
    }}
    QProgressBar {{
        background-color: {palette.bg_input};
        border: 1px solid {palette.border};
        border-radius: 5px;
        text-align: center;
        color: {palette.text_primary};
        font-weight: 600;
        min-height: 18px;
    }}
    QProgressBar::chunk {{
        background-color: {palette.accent};
        border-radius: 4px;
    }}
    QSlider::groove:horizontal {{
        height: 6px;
        background: {palette.border};
        border-radius: 3px;
    }}
    QSlider::handle:horizontal {{
        background: {palette.accent};
        border: 2px solid {palette.bg_panel};
        width: 16px;
        margin: -5px 0;
        border-radius: 8px;
    }}
    QSlider::sub-page:horizontal {{
        background: {palette.accent};
        border-radius: 3px;
    }}
    QCheckBox {{
        spacing: 6px;
        background: transparent;
    }}
    QListWidget {{
        background-color: {palette.bg_input};
        border: 1px solid {palette.border};
        border-radius: 5px;
        color: {palette.text_primary};
    }}
    QScrollBar:vertical {{
        background: {palette.bg_window};
        width: 9px;
        margin: 0;
    }}
    QScrollBar::handle:vertical {{
        background: {palette.border};
        border-radius: 4px;
        min-height: 24px;
    }}
    QScrollBar::handle:vertical:hover {{
        background: {palette.accent};
    }}
    QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{
        height: 0;
    }}
    QTabWidget::pane {{
        border: none;
        background-color: transparent;
    }}
    QTabBar::tab {{
        background-color: {palette.bg_card};
        color: {palette.text_secondary};
        border: 1px solid {palette.border};
        border-bottom: none;
        border-top-left-radius: 5px;
        border-top-right-radius: 5px;
        padding: 5px 14px;
        margin-right: 4px;
        font-size: 11px;
        font-weight: 700;
        letter-spacing: 0.4px;
    }}
    QTabBar::tab:selected {{
        background-color: {palette.bg_panel};
        color: {palette.accent};
        border-color: {palette.accent};
    }}
    QTabBar::tab:hover {{
        color: {palette.text_primary};
    }}
    QStatusBar {{
        background-color: {palette.bg_panel};
        border-top: 1px solid {palette.border};
        color: {palette.text_secondary};
    }}
    """
