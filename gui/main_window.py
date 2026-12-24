"""Main application window connecting dashboard panels, PPK2 command log, worker, engine, and logger."""

from __future__ import annotations

import logging
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import (
    QCloseEvent,
    QColor,
    QDesktopServices,
    QGuiApplication,
    QIcon,
    QKeySequence,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
    QShortcut,
)
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSlider,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from app_logging import get_log_file_path
from battery.database import BatteryDatabase, UNAVAILABLE_PROFILE_MESSAGE
from battery.models import BatteryEntry, DischargeProfile
from battery.profile_manager import ProfileValidationError
from config.settings import (
    APP_NAME,
    APP_VERSION,
    PPK2_MAX_VOLTAGE_MV,
    PPK2_MIN_VOLTAGE_MV,
    AppSettings,
    save_settings,
)
from gui.battery_dialog import BatterySelectDialog, format_profile_tooltip
from gui.plots import TelemetryPlotsWidget
from gui.profile_dialog import ProfileManagerDialog
from gui.session_viewer import SessionViewerDialog
from gui.theme import ThemePalette, build_stylesheet, get_palette
from gui.widgets import (
    KpiCard,
    SectionCard,
    StatusBadge,
    ToggleSwitch,
    format_charge,
    format_current,
    format_duration,
)
from hardware.base import (
    HardwareStatus,
    MeasurementBatch,
    PowerSupplyController,
    SerialPortInfo,
    VoltageLimits,
    VoltageValidationError,
)
from hardware.mock_controller import MockPPK2Controller
from hardware.ppk2_controller import PPK2Controller
from hardware.worker import HardwareWorker
from simulation.battery_models import estimate_battery_life
from simulation.engine import SimulationEngine
from simulation.models import (
    DEFAULT_DURATION_PRESETS_SECONDS,
    SimulationConfig,
    SimulationMode,
)
from simulation.state_machine import SimulationState
from storage.session_logger import SessionLogger, SessionMetadata
from storage.session_store import SessionStore

logger = logging.getLogger(__name__)


class MainWindow(QMainWindow):
    """Coin Cell Battery Simulator desktop application window."""

    def __init__(self, settings: AppSettings, force_mock: bool = False) -> None:
        super().__init__()
        self._settings = settings
        # Always launch in real PPK2 mode unless --mock (force_mock=True) is explicitly passed
        self._settings.use_mock_mode = bool(force_mock)
        self._palette: ThemePalette = get_palette(self._settings.theme)

        self._db = BatteryDatabase()
        self._engine = SimulationEngine()
        self._logger = SessionLogger(logging_interval_ms=self._settings.logging_interval_ms)
        self._store = SessionStore()

        initial_controller = self._create_controller(self._settings.use_mock_mode)
        self._worker = HardwareWorker(initial_controller, self)

        self._last_hw_status = HardwareStatus(
            is_mock=initial_controller.is_mock,
            backend_name=initial_controller.backend_name,
        )
        self._last_applied_sim_mv: Optional[int] = None
        self._last_voltage_update_mono: float = 0.0
        self._live_capture_t0_mono: Optional[float] = None
        self._live_sample_origin_idx: Optional[int] = None
        self._sim_sample_origin_idx: Optional[int] = None
        self._sim_t_offset_s: float = 0.0
        self._dut_enable_delay_ms: int = 1000
        self._live_capture_enabled: bool = True
        self._manual_logging_active: bool = False
        self._last_idle_kpi_update_mono: float = 0.0
        self._last_live_current_ua: Optional[float] = None
        self._syncing_voltage_inputs = False
        self._include_generic_profiles = True
        self._active_entry: Optional[BatteryEntry] = None
        self._active_profile: Optional[DischargeProfile] = None

        self.setWindowTitle(f"{APP_NAME} v{APP_VERSION}")
        self.resize(1420, 880)
        self.setMinimumSize(1080, 700)

        self._build_ui()
        self._apply_theme(self._palette)
        self._connect_signals()
        self._init_default_battery()
        self._update_backend_badge(self._settings.use_mock_mode)
        self._update_controls_for_state()
        self._autoscroll_log = True
        self._append_cmd_log("SYS", f"Application started (backend={initial_controller.backend_name}, DUT power OFF)")
        self._recover_unclosed_sessions()

        # Global Alt+P keyboard shortcut to toggle DUT power safely (matches nRF Power Profiler v4.4.0)
        self._dut_power_shortcut = QShortcut(QKeySequence("Alt+P"), self)
        self._dut_power_shortcut.activated.connect(self._on_toggle_dut_power)

        # Start background hardware thread
        self._worker.start()
        self._worker.request_scan_ports()

        # Simulation step timer
        self._sim_timer = QTimer(self)
        self._sim_timer.setInterval(100)
        self._sim_timer.timeout.connect(self._on_sim_tick)
        self._sim_timer.start()

        # Non-overlapping display-synced plot refresh timer (true 60 FPS with QPainter live canvas)
        self._plot_timer = QTimer(self)
        self._plot_timer.setSingleShot(True)
        self._plot_fps = self._detect_plot_refresh_fps()
        self._plot_timer.setInterval(max(16, int(round(1000.0 / self._plot_fps))))
        self._plot_timer.timeout.connect(self._on_plot_refresh_tick)
        self._plot_timer.start()
        self._append_cmd_log(
            "SYS",
            f"Graph refresh synced to display ({self._plot_fps} FPS / {self._plot_timer.interval()} ms)",
        )

        # Pre-trigger timer: lets PPK2 capture settle before energizing DUT on simulation Start
        self._dut_enable_timer = QTimer(self)
        self._dut_enable_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._dut_enable_timer.setSingleShot(True)
        self._dut_enable_timer.timeout.connect(self._on_auto_enable_dut_power)

        # Debounce timer: auto-applies manual voltage edits smoothly without spamming serial writes
        self._manual_apply_timer = QTimer(self)
        self._manual_apply_timer.setSingleShot(True)
        self._manual_apply_timer.setInterval(120)
        self._manual_apply_timer.timeout.connect(self._apply_manual_voltage_now)

    def _detect_plot_refresh_fps(self) -> int:
        """Detect active display refresh rate and clamp to a smooth [30, 60] FPS."""
        screen = self.screen() or QGuiApplication.primaryScreen()
        raw_hz = float(screen.refreshRate()) if screen is not None else 60.0
        if raw_hz < 10.0 or raw_hz > 500.0:
            raw_hz = 60.0
        return max(30, min(60, int(round(raw_hz))))

    def _create_controller(self, use_mock: bool) -> PowerSupplyController:
        if use_mock:
            return MockPPK2Controller()
        return PPK2Controller()

    # ------------------------------------------------------------------ UI setup

    def _build_ui(self) -> None:
        central = QWidget(self)
        self.setCentralWidget(central)
        main_layout = QVBoxLayout(central)
        main_layout.setContentsMargins(8, 5, 8, 4)
        main_layout.setSpacing(4)

        # Compact Header bar
        header = QHBoxLayout()
        header.setSpacing(5)
        title_box = QVBoxLayout()
        title_box.setSpacing(0)
        title_lbl = QLabel(APP_NAME, central)
        title_lbl.setStyleSheet("font-size: 15px; font-weight: 800; letter-spacing: 0.2px;")
        sub_lbl = QLabel(
            "PPK2 Coin-Cell Simulator (Setpoint ≠ DUT terminal V)",
            central,
        )
        sub_lbl.setProperty("role", "muted")
        sub_lbl.setStyleSheet("font-size: 10px;")
        title_box.addWidget(title_lbl)
        title_box.addWidget(sub_lbl)
        header.addLayout(title_box)
        header.addStretch()

        self.backend_badge = StatusBadge("REAL PPK2", "#334155", central)
        self.state_badge = StatusBadge("DISCONNECTED", "#64748b", central)
        self.power_badge = StatusBadge("DUT POWER: OFF", "#475569", central)
        self.theme_btn = QPushButton("Light Theme" if self._palette.name == "dark" else "Dark Theme", central)
        self.sessions_btn = QPushButton("Saved Sessions", central)
        self.export_csv_btn = QPushButton("Export CSV", central)
        self.export_json_btn = QPushButton("Export JSON", central)
        self.emergency_btn = QPushButton("EMERGENCY POWER OFF", central)
        self.emergency_btn.setProperty("role", "emergency")
        self.emergency_btn.setMinimumHeight(28)

        for w in (
            self.backend_badge,
            self.state_badge,
            self.power_badge,
            self.theme_btn,
            self.sessions_btn,
            self.export_csv_btn,
            self.export_json_btn,
            self.emergency_btn,
        ):
            header.addWidget(w)
        main_layout.addLayout(header)

        # Simulated hardware banner
        self.mock_banner = QLabel(
            "SIMULATED HARDWARE MODE ACTIVE — Measurements are synthetic BLE load data, NOT real PPK2 readings.",
            central,
        )
        self.mock_banner.setProperty("role", "sim_banner")
        self.mock_banner.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.mock_banner.setVisible(self._settings.use_mock_mode)
        main_layout.addWidget(self.mock_banner)

        # Main horizontal splitter (freely resizable!)
        self.main_splitter = QSplitter(Qt.Orientation.Horizontal, central)

        # Left control rail — ordered by frequency of use!
        self.left_scroll = QScrollArea(self.main_splitter)
        self.left_scroll.setWidgetResizable(True)
        self.left_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.left_scroll.setMinimumWidth(340)

        left_container = QWidget(self.left_scroll)
        left_container.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        left_layout = QVBoxLayout(left_container)
        left_layout.setContentsMargins(0, 0, 4, 0)
        left_layout.setSpacing(5)

        left_layout.addWidget(self._build_panel_hardware(left_container))
        left_layout.addWidget(self._build_panel_simulation(left_container))
        left_layout.addWidget(self._build_panel_manual(left_container))
        left_layout.addWidget(self._build_panel_battery(left_container))
        left_layout.addStretch()

        self.left_scroll.setWidget(left_container)
        self.main_splitter.addWidget(self.left_scroll)

        # Right side: vertical splitter with Live Measurements + Graphs on top, PPK2 Command Log on bottom
        right_splitter = QSplitter(Qt.Orientation.Vertical, self.main_splitter)

        top_right = QWidget(right_splitter)
        top_right_layout = QVBoxLayout(top_right)
        top_right_layout.setContentsMargins(5, 0, 0, 0)
        top_right_layout.setSpacing(5)
        top_right_layout.addWidget(self._build_panel_measurements(top_right), stretch=0)
        top_right_layout.addWidget(self._build_panel_graphs(top_right), stretch=1)
        right_splitter.addWidget(top_right)

        self.cmd_log_wrapper = QWidget(right_splitter)
        cmd_log_layout = QVBoxLayout(self.cmd_log_wrapper)
        cmd_log_layout.setContentsMargins(6, 0, 0, 0)
        cmd_log_layout.setSpacing(0)
        cmd_log_layout.addWidget(self._build_panel_command_log(self.cmd_log_wrapper))
        right_splitter.addWidget(self.cmd_log_wrapper)
        right_splitter.setSizes([668, 95])

        self.main_splitter.addWidget(right_splitter)
        self.main_splitter.setSizes([400, 1020])
        self.main_splitter.setStretchFactor(0, 0)
        self.main_splitter.setStretchFactor(1, 1)

        main_layout.addWidget(self.main_splitter, stretch=1)

        # Minimal nRF PP v4.4.1-style bottom control bar (side panel + log drawer toggles)
        bottom_bar = QHBoxLayout()
        bottom_bar.setContentsMargins(0, 2, 0, 0)
        bottom_bar.setSpacing(6)
        self.toggle_side_btn = QPushButton("Hide Side Panel", central)
        self.toggle_side_btn.setCheckable(True)
        self.toggle_side_btn.setChecked(True)
        self.toggle_side_btn.setProperty("role", "compact")
        self.open_log_file_btn = QPushButton("Open Log File", central)
        self.open_log_file_btn.setProperty("role", "compact")
        self.autoscroll_btn = QPushButton("Autoscroll: ON", central)
        self.autoscroll_btn.setCheckable(True)
        self.autoscroll_btn.setChecked(True)
        self.autoscroll_btn.setProperty("role", "compact")
        self.toggle_log_btn = QPushButton("Hide Log", central)
        self.toggle_log_btn.setCheckable(True)
        self.toggle_log_btn.setChecked(True)
        self.toggle_log_btn.setProperty("role", "compact")
        self.shortcut_hint_lbl = QLabel("Shortcut: Alt+P toggles DUT power", central)
        self.shortcut_hint_lbl.setProperty("role", "muted")
        bottom_bar.addWidget(self.toggle_side_btn)
        bottom_bar.addWidget(self.open_log_file_btn)
        bottom_bar.addStretch()
        bottom_bar.addWidget(self.shortcut_hint_lbl)
        bottom_bar.addStretch()
        bottom_bar.addWidget(self.autoscroll_btn)
        bottom_bar.addWidget(self.toggle_log_btn)
        main_layout.addLayout(bottom_bar)

        self.statusBar().showMessage("Ready. DUT power is strictly OFF on startup.")

    def _make_compact_combo(self, parent: QWidget, min_chars: int = 12, popup_width: int = 420) -> QComboBox:
        combo = QComboBox(parent)
        combo.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        combo.setMinimumContentsLength(min_chars)
        combo.view().setMinimumWidth(popup_width)
        return combo

    def _build_panel_hardware(self, parent: QWidget) -> SectionCard:
        card = SectionCard("1. Hardware", parent)
        self.hw_conn_badge = StatusBadge("DISCONNECTED", "#64748b", card)
        card.add_header_widget(self.hw_conn_badge)

        body = card.body_layout

        form = QFormLayout()
        form.setSpacing(3)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        port_row = QHBoxLayout()
        port_row.setSpacing(4)
        self.port_combo = self._make_compact_combo(card, min_chars=8, popup_width=440)
        self.port_combo.setEditable(True)
        self.refresh_ports_btn = QPushButton("Scan", card)
        self.refresh_ports_btn.setProperty("role", "compact")
        port_row.addWidget(self.port_combo, stretch=1)
        port_row.addWidget(self.refresh_ports_btn)
        form.addRow("Port:", port_row)

        lim_row = QHBoxLayout()
        lim_row.setSpacing(3)
        self.dut_min_spin = QSpinBox(card)
        self.dut_min_spin.setRange(PPK2_MIN_VOLTAGE_MV, PPK2_MAX_VOLTAGE_MV - 100)
        self.dut_min_spin.setValue(self._settings.dut_min_voltage_mv)
        self.dut_min_spin.setSuffix(" mV")
        self.dut_max_spin = QSpinBox(card)
        self.dut_max_spin.setRange(PPK2_MIN_VOLTAGE_MV + 100, PPK2_MAX_VOLTAGE_MV)
        self.dut_max_spin.setValue(self._settings.dut_max_voltage_mv)
        self.dut_max_spin.setSuffix(" mV")
        lim_row.addWidget(self.dut_min_spin, stretch=1)
        lim_row.addWidget(QLabel("–", card))
        lim_row.addWidget(self.dut_max_spin, stretch=1)
        form.addRow("Limits:", lim_row)

        hw_mode_row = QHBoxLayout()
        hw_mode_row.setSpacing(4)
        self.src_meter_btn = QPushButton("Source Meter", card)
        self.src_meter_btn.setCheckable(True)
        self.src_meter_btn.setChecked(True)
        self.src_meter_btn.setProperty("role", "compact")
        self.src_meter_btn.setToolTip("PPK2 supplies regulated 800–5000 mV and measures current.")
        self.amp_meter_btn = QPushButton("Ampere Meter", card)
        self.amp_meter_btn.setCheckable(True)
        self.amp_meter_btn.setChecked(False)
        self.amp_meter_btn.setProperty("role", "compact")
        self.amp_meter_btn.setToolTip("External power supply powers DUT; PPK2 measures inline current.")
        hw_mode_row.addWidget(self.src_meter_btn, stretch=1)
        hw_mode_row.addWidget(self.amp_meter_btn, stretch=1)
        form.addRow("Mode:", hw_mode_row)
        self._hw_mode: str = "SOURCE_METER"
        self._style_hw_mode_buttons()
        body.addLayout(form)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(5)
        self.connect_btn = QPushButton("Connect", card)
        self.connect_btn.setProperty("role", "primary")
        self.disconnect_btn = QPushButton("Disconnect", card)
        btn_row.addWidget(self.connect_btn, stretch=1)
        btn_row.addWidget(self.disconnect_btn, stretch=1)
        body.addLayout(btn_row)

        # Single compact telemetry line (replaces verbose 2x4 label grid)
        info_row = QHBoxLayout()
        info_row.setSpacing(6)
        self.hw_conn_lbl = QLabel("Disconnected", card)
        self.hw_conn_lbl.setProperty("role", "muted")
        self.hw_conn_lbl.setStyleSheet("font-size: 10px;")
        self.hw_mode_lbl = QLabel("NONE", card)
        self.hw_mode_lbl.setStyleSheet("font-size: 10px; font-weight: 600;")
        self.hw_setpoint_lbl = QLabel("-- mV", card)
        self.hw_setpoint_lbl.setStyleSheet("font-size: 10px; font-weight: 600;")
        self.hw_meas_lbl = QLabel("STOPPED", card)
        self.hw_meas_lbl.setStyleSheet("font-size: 10px; font-weight: 600;")
        info_row.addWidget(self.hw_mode_lbl)
        info_row.addWidget(QLabel("|", card))
        info_row.addWidget(self.hw_setpoint_lbl)
        info_row.addWidget(QLabel("|", card))
        info_row.addWidget(self.hw_meas_lbl)
        info_row.addWidget(self.hw_conn_lbl, stretch=1)
        self.hw_conn_lbl.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.hw_conn_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        body.addLayout(info_row)
        return card

    def _build_panel_simulation(self, parent: QWidget) -> SectionCard:
        card = SectionCard("2. Simulation", parent)
        body = card.body_layout

        form = QFormLayout()
        form.setSpacing(3)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        mode_row = QHBoxLayout()
        mode_row.setContentsMargins(0, 0, 0, 0)
        self.mode_combo = self._make_compact_combo(card, min_chars=14, popup_width=280)
        self.mode_combo.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        for mode in SimulationMode:
            self.mode_combo.addItem(mode.value, mode)
        mode_row.addWidget(self.mode_combo, stretch=1)
        form.addRow("Mode:", mode_row)

        dur_row = QHBoxLayout()
        dur_row.setSpacing(4)
        self.duration_preset_combo = self._make_compact_combo(card, min_chars=8, popup_width=160)
        for label, secs in DEFAULT_DURATION_PRESETS_SECONDS:
            self.duration_preset_combo.addItem(label, secs)
        self.duration_preset_combo.addItem("Custom", -1.0)
        self.duration_preset_combo.setCurrentIndex(3)  # 30 minutes default
        self.custom_duration_spin = QDoubleSpinBox(card)
        self.custom_duration_spin.setRange(5.0, 7 * 24 * 3600.0)
        self.custom_duration_spin.setDecimals(0)
        self.custom_duration_spin.setValue(1800.0)
        self.custom_duration_spin.setSuffix(" s")
        dur_row.addWidget(self.duration_preset_combo, stretch=1)
        dur_row.addWidget(self.custom_duration_spin, stretch=1)
        form.addRow("Duration:", dur_row)

        soc_cap_row = QHBoxLayout()
        soc_cap_row.setSpacing(4)
        self.initial_soc_spin = QDoubleSpinBox(card)
        self.initial_soc_spin.setRange(1.0, 100.0)
        self.initial_soc_spin.setValue(100.0)
        self.initial_soc_spin.setSuffix(" %")
        self.eff_capacity_spin = QDoubleSpinBox(card)
        self.eff_capacity_spin.setRange(1.0, 10000.0)
        self.eff_capacity_spin.setValue(220.0)
        self.eff_capacity_spin.setSuffix(" mAh")
        self.eff_capacity_spin.setToolTip(
            "Estimated effective capacity (may differ from manufacturer nominal capacity depending on load & temp)."
        )
        soc_cap_row.addWidget(self.initial_soc_spin, stretch=1)
        soc_cap_row.addWidget(self.eff_capacity_spin, stretch=1)
        form.addRow("SOC / Cap.:", soc_cap_row)

        int_row = QHBoxLayout()
        int_row.setSpacing(4)
        self.update_interval_spin = QSpinBox(card)
        self.update_interval_spin.setRange(100, 60000)
        self.update_interval_spin.setValue(self._settings.update_interval_ms)
        self.update_interval_spin.setSuffix(" ms")
        self.update_interval_spin.setToolTip("PPK2 voltage update interval (ms)")
        self.log_interval_spin = QSpinBox(card)
        self.log_interval_spin.setRange(50, 60000)
        self.log_interval_spin.setValue(self._settings.logging_interval_ms)
        self.log_interval_spin.setSuffix(" ms")
        self.log_interval_spin.setToolTip("CSV logging interval (ms)")
        int_row.addWidget(self.update_interval_spin, stretch=1)
        int_row.addWidget(self.log_interval_spin, stretch=1)
        form.addRow("V / Log Int.:", int_row)
        body.addLayout(form)

        self.extrapolate_chk = QCheckBox("Allow extrapolation beyond profile bounds", card)
        self.extrapolate_chk.setChecked(self._settings.allow_extrapolation)
        body.addWidget(self.extrapolate_chk)

        self.mode_disclaimer_lbl = QLabel(
            "Accelerated profile test (not real battery lifetime).", card
        )
        self.mode_disclaimer_lbl.setProperty("role", "muted")
        self.mode_disclaimer_lbl.setStyleSheet("font-size: 10px;")
        self.mode_disclaimer_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.mode_disclaimer_lbl.setWordWrap(True)
        body.addWidget(self.mode_disclaimer_lbl)

        row1 = QHBoxLayout()
        row1.setSpacing(5)
        self.start_btn = QPushButton("Start", card)
        self.start_btn.setProperty("role", "success")
        self.pause_resume_btn = QPushButton("Pause", card)
        self.pause_resume_btn.setProperty("role", "warning")
        self.pause_resume_btn.setToolTip("Pause simulation and hold current voltage.")
        self._pause_resume_role = "warning"
        row1.addWidget(self.start_btn, stretch=1)
        row1.addWidget(self.pause_resume_btn, stretch=1)
        body.addLayout(row1)

        row2 = QHBoxLayout()
        row2.setSpacing(5)
        self.stop_btn = QPushButton("Stop", card)
        self.restart_btn = QPushButton("Restart", card)
        self.new_session_btn = QPushButton("New Session", card)
        self.new_session_btn.setToolTip(
            "Reset graphs & counters back to READY so you can update settings/battery and start a new session."
        )
        row2.addWidget(self.stop_btn, stretch=1)
        row2.addWidget(self.restart_btn, stretch=1)
        row2.addWidget(self.new_session_btn, stretch=1)
        body.addLayout(row2)
        return card

    def _build_panel_manual(self, parent: QWidget) -> SectionCard:
        card = SectionCard("3. Manual Voltage", parent)
        body = card.body_layout

        form = QFormLayout()
        form.setSpacing(3)
        form.setFieldGrowthPolicy(QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)

        mv_row = QHBoxLayout()
        mv_row.setSpacing(4)
        self.dec_v_btn = QPushButton("-", card)
        self.dec_v_btn.setMaximumWidth(30)
        self.manual_mv_spin = QSpinBox(card)
        self.manual_mv_spin.setRange(PPK2_MIN_VOLTAGE_MV, PPK2_MAX_VOLTAGE_MV)
        self.manual_mv_spin.setValue(self._settings.default_manual_voltage_mv)
        self.manual_mv_spin.setSuffix(" mV")
        self.inc_v_btn = QPushButton("+", card)
        self.inc_v_btn.setMaximumWidth(30)
        mv_row.addWidget(self.dec_v_btn)
        mv_row.addWidget(self.manual_mv_spin, stretch=1)
        mv_row.addWidget(self.inc_v_btn)
        form.addRow("Voltage:", mv_row)

        v_step_row = QHBoxLayout()
        v_step_row.setSpacing(4)
        self.manual_v_spin = QDoubleSpinBox(card)
        self.manual_v_spin.setRange(PPK2_MIN_VOLTAGE_MV / 1000.0, PPK2_MAX_VOLTAGE_MV / 1000.0)
        self.manual_v_spin.setDecimals(3)
        self.manual_v_spin.setSingleStep(0.05)
        self.manual_v_spin.setValue(self._settings.default_manual_voltage_mv / 1000.0)
        self.manual_v_spin.setSuffix(" V")
        self.step_mv_spin = QSpinBox(card)
        self.step_mv_spin.setRange(1, 1000)
        self.step_mv_spin.setValue(self._settings.manual_step_mv)
        self.step_mv_spin.setSuffix(" mV step")
        v_step_row.addWidget(self.manual_v_spin, stretch=1)
        v_step_row.addWidget(self.step_mv_spin, stretch=1)
        form.addRow("Volts / Step:", v_step_row)

        self.voltage_slider = QSlider(Qt.Orientation.Horizontal, card)
        self.voltage_slider.setRange(self._settings.dut_min_voltage_mv, self._settings.dut_max_voltage_mv)
        self.voltage_slider.setValue(self._settings.default_manual_voltage_mv)
        form.addRow("Slider:", self.voltage_slider)
        body.addLayout(form)

        self.manual_voltage_hint_lbl = QLabel("Voltage applies automatically while connected.", card)
        self.manual_voltage_hint_lbl.setProperty("role", "muted")
        self.manual_voltage_hint_lbl.setStyleSheet("font-size: 9px;")
        body.addWidget(self.manual_voltage_hint_lbl)

        pwr_row = QHBoxLayout()
        pwr_row.setContentsMargins(0, 2, 0, 2)
        pwr_row.setSpacing(6)
        pwr_lbl = QLabel("Enable power output", card)
        pwr_lbl.setStyleSheet("font-size: 11px; font-weight: 600;")
        pwr_lbl.setToolTip("Toggle PPK2 DUT power output (Shortcut: Alt+P). Does not start/stop graph logging.")
        self.dut_power_switch = ToggleSwitch(card, on_color=self._palette.success, off_color="#475569")
        self.dut_power_switch.setToolTip("Toggle PPK2 DUT power output (Shortcut: Alt+P).")
        pwr_row.addWidget(pwr_lbl)
        pwr_row.addStretch()
        pwr_row.addWidget(self.dut_power_switch)
        body.addLayout(pwr_row)

        self.capture_toggle_btn = QPushButton("  Start", card)
        self.capture_toggle_btn.setCheckable(True)
        self.capture_toggle_btn.setMinimumHeight(30)
        self.capture_toggle_btn.setIconSize(QSize(16, 16))
        self.capture_toggle_btn.setToolTip(
            "Start or stop live graph recording independently of DUT power output."
        )
        body.addWidget(self.capture_toggle_btn)
        self._style_capture_toggle_btn(False)
        return card

    def _build_panel_battery(self, parent: QWidget) -> SectionCard:
        card = SectionCard("4. Battery & Curve", parent)
        self.select_battery_btn = QPushButton("Select…", card)
        self.select_battery_btn.setProperty("role", "compact")
        self.select_battery_btn.setToolTip("Open Battery & Discharge Curve Selector popup")
        card.add_header_widget(self.select_battery_btn)

        body = card.body_layout
        self.bat_summary_lbl = QLabel("No battery selected", card)
        self.bat_summary_lbl.setStyleSheet("font-weight: 700; font-size: 11px;")
        self.bat_summary_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.bat_summary_lbl.setWordWrap(True)
        body.addWidget(self.bat_summary_lbl)

        self.bat_profile_lbl = QLabel("Curve: —", card)
        self.bat_profile_lbl.setProperty("role", "muted")
        self.bat_profile_lbl.setStyleSheet("font-size: 10px;")
        self.bat_profile_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.bat_profile_lbl.setWordWrap(True)
        body.addWidget(self.bat_profile_lbl)

        self.profile_warning_lbl = QLabel(UNAVAILABLE_PROFILE_MESSAGE, card)
        self.profile_warning_lbl.setProperty("role", "warning_banner")
        self.profile_warning_lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.profile_warning_lbl.setWordWrap(True)
        body.addWidget(self.profile_warning_lbl)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(5)
        self.import_profile_btn = QPushButton("Import…", card)
        self.import_profile_btn.setProperty("role", "compact")
        self.manage_profiles_btn = QPushButton("Manage", card)
        self.manage_profiles_btn.setProperty("role", "compact")
        btn_row.addWidget(self.import_profile_btn, stretch=1)
        btn_row.addWidget(self.manage_profiles_btn, stretch=1)
        body.addLayout(btn_row)
        return card

    def _build_panel_measurements(self, parent: QWidget) -> SectionCard:
        card = SectionCard("5. Live Measurements", parent)
        self.progress_bar = QProgressBar(card)
        self.progress_bar.setRange(0, 1000)
        self.progress_bar.setValue(0)
        self.progress_bar.setFixedWidth(180)
        self.progress_bar.setFixedHeight(15)
        self.progress_bar.setFormat("Progress: 0.0%")
        self.note_lbl = QLabel("Connect a PPK2 or enable Mock mode to begin.", card)
        self.note_lbl.setProperty("role", "muted")
        self.note_lbl.setStyleSheet("font-size: 10px;")
        card.add_header_widget(self.note_lbl)
        card.add_header_widget(self.progress_bar)

        body = card.body_layout
        row = QHBoxLayout()
        row.setSpacing(4)
        self.kpi_voltage = KpiCard("Voltage", "-- mV", "setpoint", card)
        self.kpi_current = KpiCard("Current", "-- µA", "live", card)
        self.kpi_avg_current = KpiCard("Avg I", "-- µA", "", card)
        self.kpi_peak_current = KpiCard("Peak I", "-- µA", "", card)
        self.kpi_consumed = KpiCard("Charge", "0.00 µAh", "", card)
        self.kpi_remaining_cap = KpiCard("Rem. Cap.", "-- mAh", "", card)
        self.kpi_elapsed = KpiCard("Elapsed", "00:00:00", "rem --:--:--", card)
        self.kpi_soc = KpiCard("SOC / Life", "100.0 %", "life --", card)

        for kpi in (
            self.kpi_voltage,
            self.kpi_current,
            self.kpi_avg_current,
            self.kpi_peak_current,
            self.kpi_consumed,
            self.kpi_remaining_cap,
            self.kpi_elapsed,
            self.kpi_soc,
        ):
            row.addWidget(kpi, stretch=1)
        body.addLayout(row)
        return card

    def _build_panel_graphs(self, parent: QWidget) -> SectionCard:
        card = SectionCard("6. Real-Time Graphs", parent)
        self.live_capture_btn = QPushButton("Live Capture: ON", card)
        self.live_capture_btn.setCheckable(True)
        self.live_capture_btn.setChecked(True)
        self.live_capture_btn.setProperty("role", "compact")
        self.live_capture_btn.setToolTip(
            "ON: stream live PPK2 readings onto graphs (works in Manual mode and during simulations).\n"
            "OFF: freeze graphs so you can zoom and inspect spikes while logging continues."
        )
        self.unit_info_lbl = QLabel("Scale: auto (µA / mA)", card)
        self.unit_info_lbl.setProperty("role", "muted")
        self.reset_graphs_btn = QPushButton("Reset / Fit Graphs", card)
        self.reset_graphs_btn.setProperty("role", "compact")
        card.add_header_widget(self.live_capture_btn)
        card.add_header_widget(self.unit_info_lbl)
        card.add_header_widget(self.reset_graphs_btn)

        self.plots = TelemetryPlotsWidget(self._palette, parent=card)
        card.body_layout.addWidget(self.plots, stretch=1)
        self._style_live_capture_btn(True)
        return card

    def _build_panel_command_log(self, parent: QWidget) -> SectionCard:
        card = SectionCard("PPK2 Command Log", parent)
        self.clear_log_btn = QPushButton("Clear", card)
        self.clear_log_btn.setProperty("role", "compact")
        card.add_header_widget(self.clear_log_btn)

        self.cmd_log_edit = QPlainTextEdit(card)
        self.cmd_log_edit.setProperty("role", "cmd_log")
        self.cmd_log_edit.setReadOnly(True)
        self.cmd_log_edit.setMaximumBlockCount(400)
        self.cmd_log_edit.setPlaceholderText("Commands sent to and responses from PPK2 will appear here...")
        card.body_layout.setContentsMargins(0, 0, 0, 0)
        card.body_layout.addWidget(self.cmd_log_edit)
        return card

    # ------------------------------------------------------------------ Signals

    def _connect_signals(self) -> None:
        # Header
        self.theme_btn.clicked.connect(self._toggle_theme)
        self.sessions_btn.clicked.connect(self._open_session_viewer)
        self.export_csv_btn.clicked.connect(self._export_current_csv)
        self.export_json_btn.clicked.connect(self._export_current_json)
        self.emergency_btn.clicked.connect(self._on_emergency_off)

        # Hardware
        self.refresh_ports_btn.clicked.connect(self._worker.request_scan_ports)
        self.connect_btn.clicked.connect(self._on_connect_clicked)
        self.disconnect_btn.clicked.connect(self._on_disconnect_clicked)
        self.dut_min_spin.valueChanged.connect(self._on_limits_changed)
        self.dut_max_spin.valueChanged.connect(self._on_limits_changed)

        # Battery popup & quick actions
        self.select_battery_btn.clicked.connect(self._open_battery_dialog)
        self.import_profile_btn.clicked.connect(self._on_quick_import_profile)
        self.manage_profiles_btn.clicked.connect(self._open_profile_manager)

        # Simulation
        self.mode_combo.currentIndexChanged.connect(self._on_mode_changed)
        self.duration_preset_combo.currentIndexChanged.connect(self._on_duration_preset_changed)
        self.custom_duration_spin.valueChanged.connect(self._on_config_value_changed)
        self.initial_soc_spin.valueChanged.connect(self._on_config_value_changed)
        self.eff_capacity_spin.valueChanged.connect(self._on_config_value_changed)
        self.update_interval_spin.valueChanged.connect(self._on_config_value_changed)
        self.log_interval_spin.valueChanged.connect(
            lambda v: self._logger.set_logging_interval_ms(int(v))
        )
        self.extrapolate_chk.toggled.connect(self._on_config_value_changed)
        self.start_btn.clicked.connect(self._on_start_clicked)
        self.pause_resume_btn.clicked.connect(self._on_pause_resume_clicked)
        self.stop_btn.clicked.connect(self._on_stop_clicked)
        self.restart_btn.clicked.connect(self._on_restart_clicked)
        self.new_session_btn.clicked.connect(self._on_new_session_clicked)

        # Manual
        self.manual_mv_spin.valueChanged.connect(self._on_manual_mv_changed)
        self.manual_v_spin.valueChanged.connect(self._on_manual_v_changed)
        self.voltage_slider.valueChanged.connect(self._on_slider_changed)
        self.inc_v_btn.clicked.connect(lambda: self._nudge_voltage(1))
        self.dec_v_btn.clicked.connect(lambda: self._nudge_voltage(-1))
        self.step_mv_spin.valueChanged.connect(self._on_step_changed)
        self.dut_power_switch.clicked.connect(self._on_dut_power_switch_clicked)
        self.capture_toggle_btn.toggled.connect(self._on_capture_toggle)

        # Graphs & Command Log
        self.src_meter_btn.clicked.connect(lambda: self._select_hw_mode("SOURCE_METER"))
        self.amp_meter_btn.clicked.connect(lambda: self._select_hw_mode("AMPERE_MODE"))
        self.live_capture_btn.toggled.connect(self._on_live_capture_toggled)
        self.reset_graphs_btn.clicked.connect(self._on_reset_graphs)
        self.clear_log_btn.clicked.connect(self.cmd_log_edit.clear)
        self.toggle_side_btn.toggled.connect(self._on_toggle_side_panel)
        self.toggle_log_btn.toggled.connect(self._on_toggle_log_panel)
        self.autoscroll_btn.toggled.connect(self._on_toggle_autoscroll)
        self.open_log_file_btn.clicked.connect(self._on_open_log_file)

        # Worker signals
        self._worker.ports_discovered.connect(self._on_ports_discovered)
        self._worker.status_changed.connect(self._on_hw_status_changed)
        self._worker.measurement_received.connect(self._on_measurement_received)
        self._worker.command_error.connect(self._on_hw_error)
        self._worker.voltage_applied.connect(self._on_voltage_applied)
        self._worker.device_disconnected.connect(self._on_device_disconnected)
        self._worker.connected_changed.connect(self._on_connected_changed)
        self._worker.command_logged.connect(self._append_cmd_log)

    # ------------------------------------------------------------------ Command Log & Graphs

    def _recover_unclosed_sessions(self) -> None:
        unclosed = self._store.find_unclosed_sessions()
        for sess in unclosed:
            self._store.recover_unclosed_session(sess)
            self._append_cmd_log(
                "SYS",
                f"Recovered unclosed session {sess.metadata.session_id} ({sess.metadata.sample_count} rows)",
            )

    def _on_toggle_side_panel(self, visible: bool) -> None:
        self.left_scroll.setVisible(visible)
        self.toggle_side_btn.setText("Hide Side Panel" if visible else "Show Side Panel")

    def _on_toggle_log_panel(self, visible: bool) -> None:
        self.cmd_log_wrapper.setVisible(visible)
        self.toggle_log_btn.setText("Hide Log" if visible else "Show Log")

    def _on_toggle_autoscroll(self, enabled: bool) -> None:
        self._autoscroll_log = bool(enabled)
        self.autoscroll_btn.setText("Autoscroll: ON" if enabled else "Autoscroll: OFF")

    def _on_open_log_file(self) -> None:
        path = get_log_file_path()
        if path.exists():
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def _style_hw_mode_buttons(self) -> None:
        is_src = self._hw_mode == "SOURCE_METER"
        active_ss = (
            f"background-color: {self._palette.accent}; color: #0f172a; "
            f"border: 1px solid {self._palette.accent}; border-radius: 5px; "
            "padding: 3px 8px; font-weight: 700; font-size: 11px; min-height: 22px;"
        )
        inactive_ss = (
            f"background-color: {self._palette.bg_window}; color: {self._palette.text_secondary}; "
            f"border: 1px solid {self._palette.border}; border-radius: 5px; "
            "padding: 3px 8px; font-weight: 600; font-size: 11px; min-height: 22px;"
        )
        self.src_meter_btn.blockSignals(True)
        self.amp_meter_btn.blockSignals(True)
        self.src_meter_btn.setChecked(is_src)
        self.amp_meter_btn.setChecked(not is_src)
        self.src_meter_btn.setStyleSheet(active_ss if is_src else inactive_ss)
        self.amp_meter_btn.setStyleSheet(inactive_ss if is_src else active_ss)
        self.src_meter_btn.blockSignals(False)
        self.amp_meter_btn.blockSignals(False)

    def _select_hw_mode(self, mode: str) -> None:
        if self._engine.state_machine.is_active:
            self._style_hw_mode_buttons()
            return
        self._hw_mode = "AMPERE_MODE" if mode == "AMPERE_MODE" else "SOURCE_METER"
        self._style_hw_mode_buttons()
        if self._last_hw_status.connected:
            self._worker.request_set_hw_mode(self._hw_mode)

    def _append_cmd_log(self, direction: str, message: str) -> None:
        stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        prefix = {"TX": "->", "RX": "<-", "ERR": "!!", "SYS": "**"}.get(direction, "  ")
        self.cmd_log_edit.appendPlainText(f"[{stamp}] {prefix} {message}")
        if self._autoscroll_log:
            scrollbar = self.cmd_log_edit.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())

    def _style_live_capture_btn(self, enabled: bool) -> None:
        if enabled:
            self.live_capture_btn.setText("Live Capture: ON")
            self.live_capture_btn.setStyleSheet(
                f"background-color: {self._palette.success}; color: #052e16; "
                "border: 1px solid transparent; border-radius: 5px; "
                "padding: 2px 10px; font-weight: 700; font-size: 11px; min-height: 20px;"
            )
        else:
            self.live_capture_btn.setText("Live Capture: OFF")
            self.live_capture_btn.setStyleSheet(
                f"background-color: {self._palette.bg_card}; color: {self._palette.text_secondary}; "
                f"border: 1px solid {self._palette.border}; border-radius: 5px; "
                "padding: 2px 10px; font-weight: 600; font-size: 11px; min-height: 20px;"
            )

    def _on_live_capture_toggled(self, checked: bool) -> None:
        self._live_capture_enabled = bool(checked)
        self._style_live_capture_btn(self._live_capture_enabled)
        if self._live_capture_enabled:
            self.plots.refresh()
            self.statusBar().showMessage("Live Capture ON — streaming real-time data to graphs.")
        else:
            self.statusBar().showMessage(
                "Live Capture OFF — graph view frozen for inspection (acquisition/logging continue)."
            )

    def _on_plot_refresh_tick(self) -> None:
        try:
            if self._live_capture_enabled:
                self.plots.refresh(respect_pacing=True)
        finally:
            # Re-arm AFTER refresh returns so paints can never pile up and freeze the UI
            self._plot_timer.start(max(16, int(round(1000.0 / self._plot_fps))))

    def _on_reset_graphs(self) -> None:
        self.plots.reset_view()
        self.statusBar().showMessage("Graphs reset to fit visible data.")

    # ------------------------------------------------------------------ Theme

    @staticmethod
    def _make_transport_icon(kind: str, ring_color: str, fill_color: str, size: int = 16) -> QIcon:
        pm = QPixmap(size, size)
        pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(ring_color), 1.4)
        p.setPen(pen)
        p.setBrush(QColor(ring_color))
        p.drawEllipse(QRectF(1.0, 1.0, size - 2.0, size - 2.0))
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(fill_color))
        if kind == "stop":
            sq = size * 0.36
            off = (size - sq) * 0.5
            p.drawRoundedRect(QRectF(off, off, sq, sq), 1.0, 1.0)
        else:
            # Crisp centered right-pointing Play triangle
            cx = size * 0.52
            cy = size * 0.5
            dx = size * 0.19
            dy = size * 0.22
            poly = QPolygonF([QPointF(cx - dx * 0.85, cy - dy), QPointF(cx + dx * 1.15, cy), QPointF(cx - dx * 0.85, cy + dy)])
            p.drawPolygon(poly)
        p.end()
        return QIcon(pm)

    def _style_capture_toggle_btn(self, active: bool) -> None:
        border = self._palette.danger if active else self._palette.border
        label = "  Stop" if active else "  Start"
        icon_kind = "stop" if active else "play"
        ring = self._palette.danger if active else self._palette.text_primary
        glyph = "#ffffff" if active else self._palette.bg_card
        self.capture_toggle_btn.setText(label)
        self.capture_toggle_btn.setIcon(self._make_transport_icon(icon_kind, ring, glyph, 16))
        self.capture_toggle_btn.setStyleSheet(
            "QPushButton {"
            f"  background-color: {self._palette.bg_card}; color: {self._palette.text_primary};"
            f"  border: 1.5px solid {border}; border-radius: 5px;"
            "  padding: 4px 12px; font-weight: 700; font-size: 12px;"
            "}"
            "QPushButton:disabled {"
            f"  background-color: {self._palette.bg_window}; color: {self._palette.text_secondary};"
            f"  border: 1px solid {self._palette.border};"
            "}"
        )

    def _on_capture_toggle(self, active: bool) -> None:
        if active:
            if not self._last_hw_status.connected or not self._engine.state_machine.can_manual_control:
                self.capture_toggle_btn.blockSignals(True)
                self.capture_toggle_btn.setChecked(False)
                self.capture_toggle_btn.blockSignals(False)
                self._style_capture_toggle_btn(False)
                return
            self._manual_logging_active = True
            self.plots.clear_live_data()
            self._live_capture_t0_mono = None
            self._live_sample_origin_idx = None
            if not self._live_capture_enabled:
                self.live_capture_btn.setChecked(True)
            if self._last_hw_status.voltage_setpoint_mv is None:
                # Apply current validated voltage so PPK2 streaming starts cleanly
                self._apply_manual_voltage_now()
            else:
                # Always queue START_MEASURING unconditionally so a rapid Stop -> Start
                # cannot skip restarting due to a stale status.measuring == True snapshot.
                self._worker.request_start_measuring()
            self._style_capture_toggle_btn(True)
            self._append_cmd_log("SYS", "Data Logger capture STARTED (manual mode)")
            self.statusBar().showMessage("Capturing live data — click Stop to freeze and inspect.")
        else:
            was_active = self._manual_logging_active
            self._manual_logging_active = False
            self._style_capture_toggle_btn(False)
            if was_active:
                # Always stop the PPK2 USB stream on Stop (never rely on possibly-stale status.measuring)
                if self._last_hw_status.connected:
                    self._worker.request_stop_measuring()
                self._append_cmd_log("SYS", "Data Logger capture STOPPED (graph frozen for inspection)")
                self.statusBar().showMessage("Capture stopped — graph frozen. Toggle DUT power freely.")

    def _apply_theme(self, palette: ThemePalette) -> None:
        self._palette = palette
        self.setStyleSheet(build_stylesheet(palette))
        self.plots.apply_theme(palette)
        self._style_live_capture_btn(self._live_capture_enabled)
        self._style_hw_mode_buttons()
        off_col = "#475569" if palette.name == "dark" else "#94a3b8"
        self.dut_power_switch.set_colors(on_color=palette.success, off_color=off_col)
        self._style_capture_toggle_btn(self._manual_logging_active)
        self.theme_btn.setText("Light Theme" if palette.name == "dark" else "Dark Theme")

    def _toggle_theme(self) -> None:
        next_theme = "light" if self._palette.name == "dark" else "dark"
        self._settings.theme = next_theme
        save_settings(self._settings)
        self._apply_theme(get_palette(next_theme))

    # ------------------------------------------------------------------ Hardware slots

    def _update_backend_badge(self, is_mock: bool) -> None:
        self.backend_badge.set_badge(
            "MOCK (SIMULATED)" if is_mock else "REAL PPK2",
            self._palette.accent if is_mock else "#334155",
            "#0f172a" if is_mock else "#f8fafc",
        )
        self.mock_banner.setVisible(is_mock)

    def _current_limits(self) -> VoltageLimits:
        return VoltageLimits(
            dut_min_mv=int(self.dut_min_spin.value()),
            dut_max_mv=int(self.dut_max_spin.value()),
        )

    def _on_ports_discovered(self, ports: list[SerialPortInfo]) -> None:
        current_text = self.port_combo.currentText()
        self.port_combo.clear()
        preferred_idx = 0
        for idx, info in enumerate(ports):
            self.port_combo.addItem(info.display_label(), info.port)
            self.port_combo.setItemData(
                idx,
                f"Port: {info.port}\n{info.description}\nHWID: {info.hwid}",
                Qt.ItemDataRole.ToolTipRole,
            )
            if info.is_ppk2:
                preferred_idx = idx
            elif self._settings.last_serial_port and info.port == self._settings.last_serial_port:
                preferred_idx = idx
        if ports:
            self.port_combo.setCurrentIndex(preferred_idx)
            self.port_combo.setToolTip(self.port_combo.itemData(preferred_idx, Qt.ItemDataRole.ToolTipRole) or "")
        elif current_text:
            self.port_combo.setEditText(current_text)

    def _selected_port(self) -> str:
        data = self.port_combo.currentData()
        if isinstance(data, str) and data:
            return data
        text = self.port_combo.currentText().strip()
        return text.split(" — ")[0].strip()

    def _on_connect_clicked(self) -> None:
        port = self._selected_port()
        if not port:
            QMessageBox.warning(self, "Serial Port Required", "Select or scan a serial port first.")
            return
        limits = self._current_limits()
        if limits.dut_min_mv >= limits.dut_max_mv:
            QMessageBox.critical(
                self,
                "Invalid DUT Limits",
                "DUT minimum voltage must be strictly less than maximum voltage.",
            )
            return
        self._settings.last_serial_port = port
        save_settings(self._settings)
        self.hw_conn_badge.set_badge("CONNECTING…", self._palette.warning, "#0f172a")
        self.hw_conn_lbl.setText("Connecting…")
        self._worker.request_connect(port, limits)
        self.statusBar().showMessage(f"Connecting to {port} (DUT power remains OFF)...")

    def _on_disconnect_clicked(self) -> None:
        if self._engine.state_machine.is_active:
            self._finalize_stop("Disconnected by user")
        self._worker.request_disconnect()

    def _on_limits_changed(self) -> None:
        lo = int(self.dut_min_spin.value())
        hi = int(self.dut_max_spin.value())
        if lo >= hi:
            return
        self._settings.dut_min_voltage_mv = lo
        self._settings.dut_max_voltage_mv = hi
        save_settings(self._settings)
        self.voltage_slider.setRange(lo, hi)
        self._worker.request_set_voltage_limits(self._current_limits())
        self._push_engine_config_if_idle()

    def _on_connected_changed(self, connected: bool, is_mock: bool) -> None:
        self._last_hw_status.connected = connected
        self._last_hw_status.is_mock = is_mock
        self._engine.set_connected(connected, is_mock=is_mock)
        self._update_backend_badge(is_mock)
        if connected:
            self._live_capture_t0_mono = None
            self._live_sample_origin_idx = None
            self._manual_logging_active = False
            self.capture_toggle_btn.blockSignals(True)
            self.capture_toggle_btn.setChecked(False)
            self.capture_toggle_btn.blockSignals(False)
            self._style_capture_toggle_btn(False)
            self.hw_conn_badge.set_badge("CONNECTED", self._palette.success, "#052e16")
            self.hw_conn_lbl.setText("Connected")
            self._push_engine_config_if_idle()
            self.statusBar().showMessage(
                "Connected in Source Meter mode. DUT power is OFF — click Start to record graphs."
            )
        else:
            self._manual_apply_timer.stop()
            self._manual_logging_active = False
            self._last_live_current_ua = None
            self.capture_toggle_btn.blockSignals(True)
            self.capture_toggle_btn.setChecked(False)
            self.capture_toggle_btn.blockSignals(False)
            self._style_capture_toggle_btn(False)
            self.hw_conn_badge.set_badge("DISCONNECTED", "#64748b", "#ffffff")
            self.hw_conn_lbl.setText("Disconnected")
            if self._logger.active:
                self._logger.close("DISCONNECTED")
            self.statusBar().showMessage("Disconnected.")
        self._update_controls_for_state()

    def _on_device_disconnected(self, reason: str) -> None:
        if self._engine.state_machine.is_active:
            self._engine.mark_error(f"USB Disconnected: {reason}")
        if self._logger.active:
            self._logger.log_event(f"Hardware disconnect: {reason}")
            self._logger.close("DISCONNECTED")
        self._last_hw_status.connected = False
        self._engine.set_connected(False, is_mock=self._last_hw_status.is_mock)
        self.hw_conn_badge.set_badge("DISCONNECTED", self._palette.danger, "#ffffff")
        self.hw_conn_lbl.setText("Disconnected")
        QMessageBox.critical(
            self,
            "Hardware Disconnected",
            f"Communication lost and simulation was safely stopped.\n\n{reason}",
        )
        self._update_controls_for_state()

    def _on_hw_error(self, cmd: str, message: str) -> None:
        if cmd == "connect":
            self.hw_conn_badge.set_badge("ERROR", self._palette.danger, "#ffffff")
            self.hw_conn_lbl.setText("Connect failed")
        self.statusBar().showMessage(f"Hardware error ({cmd}): {message}")
        if self._logger.active:
            self._logger.log_event(f"ERROR ({cmd}): {message}")
        if self._engine.state_machine.is_active and cmd in ("set_voltage", "set_dut_power", "read_measurements"):
            self._worker.request_emergency_power_off()
            self._engine.mark_error(f"Hardware error during {cmd}: {message}")
            if self._logger.active:
                self._logger.close("ERROR")
            self._update_controls_for_state()
        QMessageBox.warning(self, f"Hardware Command Error ({cmd})", message)

    def _on_voltage_applied(self, mv: int) -> None:
        self.hw_setpoint_lbl.setText(f"{mv} mV ({mv / 1000.0:.3f} V)")
        self.kpi_voltage.set_value(f"{mv} mV", f"{mv / 1000.0:.3f} V setpoint", color=self._palette.voltage_line)
        if self._engine.state_machine.can_manual_control:
            try:
                self._engine.record_manual_voltage(mv)
            except (RuntimeError, VoltageValidationError):
                pass

    def _on_hw_status_changed(self, status: HardwareStatus) -> None:
        self._last_hw_status = status
        if status.connected:
            self.hw_conn_badge.set_badge("CONNECTED", self._palette.success, "#052e16")
            self.hw_conn_lbl.setText(f"Connected ({status.port})")
        else:
            self.hw_conn_badge.set_badge("DISCONNECTED", "#64748b", "#ffffff")
            self.hw_conn_lbl.setText("Disconnected")

        self.hw_mode_lbl.setText(status.mode)
        self.hw_meas_lbl.setText("STREAMING" if status.measuring else "STOPPED")
        if status.voltage_setpoint_mv is not None:
            self.hw_setpoint_lbl.setText(
                f"{status.voltage_setpoint_mv} mV ({status.voltage_setpoint_mv / 1000.0:.3f} V)"
            )
        else:
            self.hw_setpoint_lbl.setText("-- mV")

        if status.dut_power_on:
            self.power_badge.set_badge("DUT POWER: ON", self._palette.success, "#052e16")
        else:
            self.power_badge.set_badge("DUT POWER: OFF", "#475569", "#f8fafc")
        self.dut_power_switch.blockSignals(True)
        self.dut_power_switch.setChecked(bool(status.dut_power_on))
        self.dut_power_switch.blockSignals(False)

    # ------------------------------------------------------------------ Battery & Profiles

    def _init_default_battery(self) -> None:
        entry = self._db.get_entry("Panasonic", "CR2032")
        if entry is None:
            mfrs = self._db.get_manufacturers()
            if mfrs:
                models = self._db.get_models(mfrs[0])
                entry = models[0] if models else None
        profile: Optional[DischargeProfile] = None
        if entry is not None:
            profiles = self._db.get_profiles_for_entry(entry, include_generic=self._include_generic_profiles)
            profile = profiles[0] if profiles else None
        self._apply_battery_selection(entry, profile)

    def _apply_battery_selection(
        self,
        entry: Optional[BatteryEntry],
        profile: Optional[DischargeProfile],
    ) -> None:
        if not self._engine.state_machine.can_change_battery:
            return
        self._active_entry = entry
        self._active_profile = profile

        if entry:
            self.bat_summary_lbl.setText(
                f"{entry.manufacturer} {entry.model} — {entry.rated_capacity_mah:.0f} mAh "
                f"| {entry.nominal_voltage_v:.2f} V ({entry.chemistry}) | Cutoff {entry.cutoff_voltage_v:.2f} V"
            )
            self.eff_capacity_spin.setValue(entry.rated_capacity_mah)
        else:
            self.bat_summary_lbl.setText("No battery selected")

        if profile:
            self.bat_profile_lbl.setText(f"Curve: {profile.display_label}")
            tip = format_profile_tooltip(profile)
            self.bat_profile_lbl.setToolTip(tip)
            self.bat_summary_lbl.setToolTip(tip)
        else:
            self.bat_profile_lbl.setText("Curve: None selected")
            self.bat_profile_lbl.setToolTip(UNAVAILABLE_PROFILE_MESSAGE)
            self.bat_summary_lbl.setToolTip(UNAVAILABLE_PROFILE_MESSAGE)

        if entry is not None and not entry.has_verified_profile:
            if profile is None:
                self.profile_warning_lbl.setText(UNAVAILABLE_PROFILE_MESSAGE)
                self.profile_warning_lbl.setVisible(True)
            elif profile.is_generic:
                self.profile_warning_lbl.setText(
                    f"{UNAVAILABLE_PROFILE_MESSAGE} Using generic ILLUSTRATIVE curve "
                    "(NOT manufacturer-certified data)."
                )
                self.profile_warning_lbl.setVisible(True)
            else:
                self.profile_warning_lbl.setVisible(False)
        else:
            self.profile_warning_lbl.setVisible(False)

        try:
            self._engine.set_profile(profile)
        except Exception as exc:
            QMessageBox.warning(self, "Profile Error", str(exc))
            self._active_profile = None

        self._update_reference_plot()
        self._update_controls_for_state()

    def _open_battery_dialog(self) -> None:
        if not self._engine.state_machine.can_change_battery:
            QMessageBox.information(
                self,
                "Simulation Active",
                "Stop the active simulation before changing the battery or discharge profile.",
            )
            return
        dlg = BatterySelectDialog(
            database=self._db,
            palette=self._palette,
            current_entry=self._active_entry,
            current_profile=self._active_profile,
            include_generic=self._include_generic_profiles,
            parent=self,
        )
        if dlg.exec() == BatterySelectDialog.DialogCode.Accepted:
            self._include_generic_profiles = dlg.include_generic
            self._apply_battery_selection(dlg.selected_entry, dlg.selected_profile)

    def _on_quick_import_profile(self) -> None:
        if not self._engine.state_machine.can_change_battery:
            return
        path_str, _ = QFileDialog.getOpenFileName(
            self,
            "Import Battery Discharge Curve",
            str(Path.home()),
            "Profile Files (*.json *.csv);;JSON (*.json);;CSV (*.csv)",
        )
        if not path_str:
            return
        try:
            imported = self._db.import_and_save_profile(path_str)
        except ProfileValidationError as exc:
            QMessageBox.critical(self, "Invalid Profile", str(exc))
            return
        entry = self._db.get_entry(imported.manufacturer, imported.battery_model) or self._active_entry
        self._apply_battery_selection(entry, imported)
        self.statusBar().showMessage(f"Imported profile: {imported.name}")

    def _open_profile_manager(self) -> None:
        dlg = ProfileManagerDialog(self._db, self._palette, self)
        dlg.exec()
        self._apply_battery_selection(self._active_entry, self._active_profile)

    # ------------------------------------------------------------------ Simulation

    def _current_mode(self) -> SimulationMode:
        mode = self.mode_combo.currentData()
        return mode if isinstance(mode, SimulationMode) else SimulationMode.TIME_BASED

    def _build_sim_config(self) -> SimulationConfig:
        cutoff = self._active_profile.cutoff_voltage_v if self._active_profile else (
            self._active_entry.cutoff_voltage_v if self._active_entry else 2.0
        )
        nominal = self._active_entry.rated_capacity_mah if self._active_entry else 220.0
        temp = (
            self._active_profile.temperature_c
            if (self._active_profile and self._active_profile.temperature_c is not None)
            else 23.0
        )
        return SimulationConfig(
            mode=self._current_mode(),
            duration_seconds=float(self.custom_duration_spin.value()),
            initial_soc_percent=float(self.initial_soc_spin.value()),
            effective_capacity_mah=float(self.eff_capacity_spin.value()),
            nominal_capacity_mah=float(nominal),
            cutoff_voltage_v=float(cutoff),
            voltage_update_interval_ms=int(self.update_interval_spin.value()),
            allow_extrapolation=self.extrapolate_chk.isChecked(),
            dut_min_voltage_mv=int(self.dut_min_spin.value()),
            dut_max_voltage_mv=int(self.dut_max_spin.value()),
            disable_dut_on_stop=self._settings.disable_dut_on_stop,
            temperature_c=float(temp),
        )

    def _push_engine_config_if_idle(self) -> None:
        if self._engine.state_machine.is_active:
            return
        try:
            self._engine.configure(self._build_sim_config())
        except (ValueError, VoltageValidationError):
            pass

    def _on_mode_changed(self) -> None:
        mode = self._current_mode()
        if mode == SimulationMode.TIME_BASED:
            self.mode_disclaimer_lbl.setText(
                "Accelerated voltage-profile test — not a prediction of real battery lifetime."
            )
        elif mode == SimulationMode.CAPACITY_BASED:
            self.mode_disclaimer_lbl.setText(
                "Approximation integrating measured I(t)dt against effective capacity (no R_internal sag yet)."
            )
        else:
            self.mode_disclaimer_lbl.setText(
                "Manual fixed-voltage mode — automatic discharge curve updates are stopped."
            )
        if not self._engine.state_machine.is_active:
            self._push_engine_config_if_idle()
        self._update_reference_plot()
        self._update_controls_for_state()

    def _on_duration_preset_changed(self) -> None:
        secs = self.duration_preset_combo.currentData()
        if isinstance(secs, (int, float)) and secs > 0:
            self.custom_duration_spin.blockSignals(True)
            self.custom_duration_spin.setValue(float(secs))
            self.custom_duration_spin.blockSignals(False)
        self._on_config_value_changed()

    def _on_config_value_changed(self) -> None:
        self._settings.update_interval_ms = int(self.update_interval_spin.value())
        self._settings.allow_extrapolation = self.extrapolate_chk.isChecked()
        self._push_engine_config_if_idle()
        self._update_reference_plot()

    def _update_reference_plot(self) -> None:
        if self._current_mode() == SimulationMode.TIME_BASED and self._engine.normalized_curve is not None:
            self.plots.set_reference_curve(
                self._engine.normalized_curve,
                duration_seconds=float(self.custom_duration_spin.value()),
                initial_soc_percent=float(self.initial_soc_spin.value()),
            )
        else:
            self.plots.set_reference_curve(None, 0.0)

    def _on_start_clicked(self) -> None:
        try:
            cfg = self._build_sim_config()
            self._engine.configure(cfg)
            initial_mv = self._engine.start()
        except Exception as exc:
            QMessageBox.warning(self, "Cannot Start Simulation", str(exc))
            return

        self.plots.clear_live_data()
        self._live_capture_t0_mono = None
        self._live_sample_origin_idx = None
        self._sim_sample_origin_idx = None
        self._sim_t_offset_s = 0.0
        self._dut_enable_timer.stop()
        self._manual_apply_timer.stop()
        self._manual_logging_active = False
        self.capture_toggle_btn.blockSignals(True)
        self.capture_toggle_btn.setChecked(False)
        self.capture_toggle_btn.blockSignals(False)
        self._style_capture_toggle_btn(False)
        self._update_reference_plot()
        self._last_applied_sim_mv = initial_mv
        self._last_voltage_update_mono = time.monotonic()

        prof = self._active_profile
        entry = self._active_entry
        meta = SessionMetadata(
            session_id="",
            created_at_utc="",
            manufacturer=entry.manufacturer if entry else (prof.manufacturer if prof else "Unknown"),
            battery_model=entry.model if entry else (prof.battery_model if prof else "Unknown"),
            profile_id=prof.profile_id if prof else "none",
            profile_name=prof.name if prof else "None",
            simulation_mode=cfg.mode.value,
            configured_duration_s=cfg.duration_seconds,
            initial_soc_percent=cfg.initial_soc_percent,
            effective_capacity_mah=cfg.effective_capacity_mah,
            nominal_capacity_mah=cfg.nominal_capacity_mah,
            cutoff_voltage_v=cfg.cutoff_voltage_v,
            voltage_update_interval_ms=cfg.voltage_update_interval_ms,
            logging_interval_ms=int(self.log_interval_spin.value()),
            is_mock_hardware=self._last_hw_status.is_mock,
            profile_metadata=prof.summary_dict() if prof else {},
        )
        self._logger.start_session(meta)
        self._logger.log_event(f"Simulation started (initial setpoint {initial_mv} mV)")
        self._append_cmd_log("SYS", f"Simulation STARTED ({cfg.mode.value}) — initial {initial_mv / 1000.0:.3f} V")

        self._worker.request_set_voltage(initial_mv)
        if self._hw_mode == "SOURCE_METER" and not self._last_hw_status.dut_power_on:
            delay_s = self._dut_enable_delay_ms / 1000.0
            self._dut_enable_timer.start(self._dut_enable_delay_ms)
            self._append_cmd_log(
                "SYS",
                f"Capture started — enabling DUT power in {delay_s:.1f} s to capture full startup sequence.",
            )
            self.statusBar().showMessage(
                f"Simulation RUNNING — setpoint {initial_mv} mV applied; DUT power will turn ON in {delay_s:.1f} s."
            )
        else:
            self.statusBar().showMessage(
                f"Simulation RUNNING — initial voltage {initial_mv} mV applied (DUT power ON)."
            )
        self._update_controls_for_state()

    def _on_auto_enable_dut_power(self) -> None:
        if (
            self._engine.state == SimulationState.RUNNING
            and self._last_hw_status.connected
            and self._hw_mode == "SOURCE_METER"
            and not self._last_hw_status.dut_power_on
        ):
            self._worker.request_set_dut_power(True)
            self._append_cmd_log("SYS", "Pre-trigger complete — auto-enabling DUT power ON.")
            self.statusBar().showMessage("Simulation RUNNING — DUT power ON.")

    def _on_pause_resume_clicked(self) -> None:
        if self._engine.state == SimulationState.PAUSED:
            self._on_resume_clicked()
        elif self._engine.state == SimulationState.RUNNING:
            self._on_pause_clicked()

    def _on_pause_clicked(self) -> None:
        try:
            self._engine.pause()
        except RuntimeError as exc:
            QMessageBox.warning(self, "Pause Error", str(exc))
            return
        self._logger.log_event("Simulation paused — voltage held, current monitoring active")
        self._append_cmd_log("SYS", "Simulation PAUSED (holding voltage)")
        self.statusBar().showMessage("Simulation PAUSED — voltage held, paused time excluded.")
        self._update_controls_for_state()

    def _on_resume_clicked(self) -> None:
        try:
            self._engine.resume()
        except RuntimeError as exc:
            QMessageBox.warning(self, "Resume Error", str(exc))
            return
        self._sim_t_offset_s = self._engine.snapshot().elapsed_active_s
        self._sim_sample_origin_idx = None
        self._logger.log_event("Simulation resumed")
        self._append_cmd_log("SYS", "Simulation RESUMED")
        self.statusBar().showMessage("Simulation RESUMED.")
        self._update_controls_for_state()

    def _on_stop_clicked(self) -> None:
        self._finalize_stop("Stopped by user")

    def _finalize_stop(self, reason: str) -> None:
        self._dut_enable_timer.stop()
        self._engine.stop(reason)
        if self._settings.disable_dut_on_stop and self._last_hw_status.connected:
            self._worker.request_set_dut_power(False)
        if self._logger.active:
            self._logger.log_event(reason)
            self._logger.close("STOPPED")
        self._append_cmd_log("SYS", f"Simulation STOPPED ({reason})")
        self.statusBar().showMessage(f"{reason}. DUT power disabled.")
        self._update_controls_for_state()

    def _on_restart_clicked(self) -> None:
        if self._engine.state_machine.is_active:
            self._finalize_stop("Restarting simulation")
        self._on_start_clicked()

    def _on_new_session_clicked(self) -> None:
        """Close any active run, clear live graphs/counters, and return to READY for editing."""
        if self._logger.active:
            self._logger.log_event("Reset for new session")
            self._logger.close("STOPPED")
        self._engine.reset_for_new_session()
        self.plots.clear_live_data()
        self._live_capture_t0_mono = None
        self._live_sample_origin_idx = None
        self._sim_sample_origin_idx = None
        self._sim_t_offset_s = 0.0
        self._dut_enable_timer.stop()
        self._last_applied_sim_mv = None
        self._update_reference_plot()
        self._append_cmd_log("SYS", "Session reset to READY — update settings and click Start")
        self.statusBar().showMessage("Ready for a new session. Update parameters or battery, then click Start.")
        self._update_controls_for_state()

    def _on_emergency_off(self) -> None:
        """Immediately request DUT power-off regardless of active mode."""
        self._dut_enable_timer.stop()
        self._worker.request_emergency_power_off()
        if self._engine.state_machine.is_active:
            self._engine.stop("EMERGENCY POWER OFF")
        if self._logger.active:
            self._logger.log_event("EMERGENCY POWER OFF triggered")
            self._logger.close("STOPPED")
        self.statusBar().showMessage("EMERGENCY POWER OFF requested — DUT output disabled.")
        self._update_controls_for_state()

    def _on_sim_tick(self) -> None:
        snap = self._engine.snapshot()
        if self._engine.state == SimulationState.RUNNING:
            new_mv = self._engine.step()
            snap = self._engine.snapshot()
            now = time.monotonic()
            interval_s = self._engine.config.voltage_update_interval_ms / 1000.0
            if new_mv is not None and (
                self._last_applied_sim_mv is None
                or (new_mv != self._last_applied_sim_mv and (now - self._last_voltage_update_mono) >= interval_s)
                or self._engine.state == SimulationState.COMPLETED
            ):
                self._last_applied_sim_mv = new_mv
                self._last_voltage_update_mono = now
                self._worker.request_set_voltage(new_mv)

            if self._engine.state == SimulationState.COMPLETED:
                self._logger.log_event("Simulation completed")
                self._logger.close("COMPLETED")
                self._append_cmd_log("SYS", "Simulation COMPLETED")
                if self._settings.disable_dut_on_stop:
                    self._worker.request_set_dut_power(False)
                self.statusBar().showMessage("Simulation COMPLETED. DUT power disabled.")
                self._update_controls_for_state()

        self._render_snapshot(snap)

    def _on_measurement_received(self, batch: MeasurementBatch) -> None:
        state = self._engine.state
        # Only accumulate session avg / peak / Est. life when a load is actively being profiled
        # (never let Source Meter DUT-OFF idle floor noise distort Est. life or avg current).
        should_ingest = (
            state in (SimulationState.RUNNING, SimulationState.PAUSED)
            or (self._manual_logging_active and (batch.dut_power_on or self._hw_mode == "AMPERE_METER"))
        )
        if should_ingest:
            self._engine.ingest_measurement(batch.mean_current_ua, batch.timestamp_monotonic)
        snap = self._engine.snapshot()

        if batch.sample_rate_hz > 0:
            self.plots.set_sample_rate(batch.sample_rate_hz)

        batch_dt_s = (
            batch.sample_count / batch.sample_rate_hz
            if batch.sample_rate_hz > 0 and batch.sample_count > 0
            else 0.02
        )

        samples_payload = batch.samples_ua_np if batch.samples_ua_np is not None else batch.samples_ua
        digital_payload = batch.digital_samples_np if batch.digital_samples_np is not None else batch.digital_samples

        if state == SimulationState.RUNNING:
            v_v = (snap.target_voltage_mv / 1000.0) if snap.target_voltage_mv is not None else None
            if self._live_capture_enabled:
                t_start_override: Optional[float] = None
                if batch.sample_start_index is not None and batch.sample_rate_hz > 0:
                    if (
                        self._sim_sample_origin_idx is None
                        or batch.sample_start_index < self._sim_sample_origin_idx
                    ):
                        self._sim_sample_origin_idx = batch.sample_start_index
                    t_start_override = self._sim_t_offset_s + max(
                        0.0, (batch.sample_start_index - self._sim_sample_origin_idx) / batch.sample_rate_hz
                    )
                    elapsed_plot_end = t_start_override + batch_dt_s
                else:
                    elapsed_plot_end = (
                        snap.elapsed_active_s if snap.mode == SimulationMode.TIME_BASED else snap.wall_elapsed_s
                    )
                self.plots.append_batch(
                    elapsed_end_s=elapsed_plot_end,
                    voltage_v=v_v,
                    samples_ua=samples_payload,
                    mean_current_ua=batch.mean_current_ua,
                    max_current_ua=batch.max_current_ua,
                    soc_percent=snap.soc_percent,
                    consumed_mah=snap.consumed_capacity_mah,
                    digital_samples=digital_payload,
                    batch_dt_s=batch_dt_s,
                    t_start_override=t_start_override,
                )
            self._logger.log_row(
                elapsed_simulation_s=snap.elapsed_active_s,
                wall_clock_s=snap.wall_elapsed_s,
                soc_percent=snap.soc_percent,
                voltage_setpoint_mv=snap.target_voltage_mv,
                measured_current_ua=batch.mean_current_ua,
                consumed_capacity_mah=snap.consumed_capacity_mah,
                dut_power_on=batch.dut_power_on,
                simulation_state=snap.state.value,
                monotonic_now=batch.timestamp_monotonic,
            )
        elif state == SimulationState.PAUSED:
            # Keep logging current during pause, but do NOT stack duplicate points onto the
            # frozen active-time graph axis (prevents vertical scratch lines on Time-Based plots).
            self._logger.log_row(
                elapsed_simulation_s=snap.elapsed_active_s,
                wall_clock_s=snap.wall_elapsed_s,
                soc_percent=snap.soc_percent,
                voltage_setpoint_mv=snap.target_voltage_mv,
                measured_current_ua=batch.mean_current_ua,
                consumed_capacity_mah=snap.consumed_capacity_mah,
                dut_power_on=batch.dut_power_on,
                simulation_state=snap.state.value,
                monotonic_now=batch.timestamp_monotonic,
            )
        elif state in (SimulationState.STOPPED, SimulationState.COMPLETED, SimulationState.ERROR):
            # PRESERVE finished/stopped simulation graphs — never overwrite them with post-stop idle data!
            # Live KPI current readout continues updating so real hardware draw stays visible.
            return
        else:
            if self._manual_logging_active and self._live_capture_enabled and self._last_hw_status.connected:
                t_start_override: Optional[float] = None
                if batch.sample_start_index is not None and batch.sample_rate_hz > 0:
                    if self._live_sample_origin_idx is None:
                        self._live_sample_origin_idx = batch.sample_start_index
                    elif batch.sample_start_index < self._live_sample_origin_idx:
                        # Hardware crystal sample counter reset after a fresh START_MEASURING:
                        # discard any stale tail sample from the previous run and restart from t=0.
                        self.plots.clear_live_data()
                        self._live_sample_origin_idx = batch.sample_start_index
                    t_start_override = max(
                        0.0, (batch.sample_start_index - self._live_sample_origin_idx) / batch.sample_rate_hz
                    )
                    elapsed_live = t_start_override + batch_dt_s
                else:
                    if self._live_capture_t0_mono is None:
                        self._live_capture_t0_mono = batch.timestamp_monotonic
                    elapsed_live = max(0.0, batch.timestamp_monotonic - self._live_capture_t0_mono)
                v_v = (
                    batch.voltage_setpoint_mv / 1000.0
                    if batch.voltage_setpoint_mv is not None
                    else None
                )
                self.plots.append_batch(
                    elapsed_end_s=elapsed_live,
                    voltage_v=v_v,
                    samples_ua=samples_payload,
                    mean_current_ua=batch.mean_current_ua,
                    max_current_ua=batch.max_current_ua,
                    soc_percent=snap.soc_percent,
                    consumed_mah=snap.consumed_capacity_mah,
                    digital_samples=digital_payload,
                    batch_dt_s=batch_dt_s,
                    t_start_override=t_start_override,
                )
            self._last_live_current_ua = float(batch.mean_current_ua)
            now_kpi = batch.timestamp_monotonic
            if now_kpi - self._last_idle_kpi_update_mono >= 0.1:
                self._last_idle_kpi_update_mono = now_kpi
                sim_tag = " (SIMULATED)" if batch.is_simulated else ""
                if not batch.dut_power_on and self._hw_mode == "SOURCE_METER":
                    sub_txt = f"Live (DUT OFF){sim_tag}"
                    kpi_col = self._palette.text_secondary
                else:
                    sub_txt = f"Live{sim_tag}"
                    kpi_col = self._palette.current_line
                self.kpi_current.set_value(
                    format_current(batch.mean_current_ua),
                    sub_txt,
                    color=kpi_col,
                )

    def _render_snapshot(self, snap) -> None:
        # Format each KPI in its own best unit (0.3 µA stays µA, 176 mA stays mA)
        i_unit = self.plots.current_unit
        q_unit = self.plots.charge_unit
        self.unit_info_lbl.setText(
            f"Scale: {'mA' if (i_unit == 'mA') else 'µA'} | {'mAh' if (q_unit == 'mAh') else 'µAh'}"
        )

        connected = self._last_hw_status.connected
        if snap.target_voltage_mv is not None:
            self.kpi_voltage.set_value(
                f"{snap.target_voltage_mv} mV",
                f"{snap.target_voltage_mv / 1000.0:.3f} V setpoint",
                color=self._palette.voltage_line,
            )
        else:
            default_mv = int(self.manual_mv_spin.value())
            self.kpi_voltage.set_value(
                f"{default_mv} mV",
                "default (not sent)" if connected else "default (offline)",
                color=self._palette.text_secondary,
            )

        if not connected and snap.state == SimulationState.DISCONNECTED:
            self.kpi_current.set_value("-- µA", "offline", color=self._palette.text_secondary)
            self.kpi_avg_current.set_value("--")
            self.kpi_peak_current.set_value("--")
            self.kpi_consumed.set_value("--")
            life_sub = "Est: -- (offline)"
        else:
            sim_tag = " (SIMULATED)" if snap.is_simulated_hardware else ""
            if snap.state == SimulationState.READY:
                dut_off_source = (not self._last_hw_status.dut_power_on) and (self._hw_mode == "SOURCE_METER")
                live_val = (
                    self._last_live_current_ua
                    if self._last_live_current_ua is not None
                    else snap.measured_current_ua
                )
                if dut_off_source:
                    self.kpi_current.set_value(
                        format_current(live_val) if self._last_live_current_ua is not None else "-- µA",
                        f"Live (DUT OFF){sim_tag}",
                        color=self._palette.text_secondary,
                    )
                else:
                    self.kpi_current.set_value(
                        format_current(live_val),
                        f"Live{sim_tag}",
                        color=self._palette.current_line,
                    )
            else:
                self.kpi_current.set_value(
                    format_current(snap.measured_current_ua),
                    f"Live{sim_tag}",
                    color=self._palette.current_line,
                )
            self.kpi_avg_current.set_value(format_current(snap.avg_current_ua))
            self.kpi_peak_current.set_value(format_current(snap.peak_current_ua))
            self.kpi_consumed.set_value(format_charge(snap.consumed_capacity_mah))
            if (
                snap.avg_current_ua <= 0.0
                or (
                    snap.state == SimulationState.READY
                    and not self._last_hw_status.dut_power_on
                    and self._hw_mode == "SOURCE_METER"
                    and not self._manual_logging_active
                )
            ):
                life_sub = "Est: -- (DUT OFF)" if not self._last_hw_status.dut_power_on and self._hw_mode == "SOURCE_METER" else "Est: --"
            else:
                life = estimate_battery_life(snap.effective_capacity_mah, snap.avg_current_ua)
                life_short = life.format_human().replace(" years", " y").replace(" year", " y").replace(" days", " d").replace(" day", " d")
                life_sub = f"Est: {life_short}"
                if snap.target_voltage_mv is not None and snap.avg_current_ua > 0:
                    power_mw = (snap.target_voltage_mv / 1000.0) * (snap.avg_current_ua / 1000.0)
                    pwr_txt = f"{power_mw:.2f} mW" if power_mw >= 1.0 else f"{power_mw * 1000.0:.1f} µW"
                    life_sub += f" | {pwr_txt}"

        self.kpi_remaining_cap.set_value(
            f"{snap.remaining_capacity_mah:.2f} mAh",
            f"of {snap.effective_capacity_mah:.0f} mAh eff.",
        )
        rem_txt = format_duration(snap.remaining_s) if snap.remaining_s is not None else "N/A"
        self.kpi_elapsed.set_value(
            format_duration(snap.elapsed_active_s),
            f"Remaining: {rem_txt}",
        )
        self.kpi_soc.set_value(
            f"{snap.soc_percent:.1f} %",
            life_sub,
            color=self._palette.soc_line if snap.soc_percent > 20.0 else self._palette.warning,
        )
        self.progress_bar.setValue(int(round(snap.progress_percent * 10)))
        self.progress_bar.setFormat(f"Progress: {snap.progress_percent:.1f}%")
        if snap.status_note:
            self.note_lbl.setText(snap.status_note)

    # ------------------------------------------------------------------ Manual Control

    def _on_manual_mv_changed(self, value_mv: int) -> None:
        if self._syncing_voltage_inputs:
            return
        self._syncing_voltage_inputs = True
        self.manual_v_spin.setValue(value_mv / 1000.0)
        lo, hi = self.voltage_slider.minimum(), self.voltage_slider.maximum()
        self.voltage_slider.setValue(max(lo, min(hi, value_mv)))
        self._syncing_voltage_inputs = False
        self._schedule_manual_voltage_apply()

    def _on_manual_v_changed(self, value_v: float) -> None:
        if self._syncing_voltage_inputs:
            return
        self._syncing_voltage_inputs = True
        mv = int(round(value_v * 1000.0))
        self.manual_mv_spin.setValue(mv)
        lo, hi = self.voltage_slider.minimum(), self.voltage_slider.maximum()
        self.voltage_slider.setValue(max(lo, min(hi, mv)))
        self._syncing_voltage_inputs = False
        self._schedule_manual_voltage_apply()

    def _on_slider_changed(self, value_mv: int) -> None:
        if self._syncing_voltage_inputs:
            return
        self._syncing_voltage_inputs = True
        self.manual_mv_spin.setValue(value_mv)
        self.manual_v_spin.setValue(value_mv / 1000.0)
        self._syncing_voltage_inputs = False
        self._schedule_manual_voltage_apply()

    def _schedule_manual_voltage_apply(self) -> None:
        if self._last_hw_status.connected and self._engine.state_machine.can_manual_control:
            self._manual_apply_timer.start()

    def _on_step_changed(self, step_mv: int) -> None:
        self._settings.manual_step_mv = int(step_mv)
        self.manual_mv_spin.setSingleStep(int(step_mv))
        self.manual_v_spin.setSingleStep(step_mv / 1000.0)

    def _nudge_voltage(self, direction: int) -> None:
        step = int(self.step_mv_spin.value())
        new_mv = self.manual_mv_spin.value() + direction * step
        new_mv = max(PPK2_MIN_VOLTAGE_MV, min(PPK2_MAX_VOLTAGE_MV, new_mv))
        self.manual_mv_spin.setValue(new_mv)

    def _apply_manual_voltage_now(self) -> None:
        if not self._last_hw_status.connected or not self._engine.state_machine.can_manual_control:
            return
        mv = int(self.manual_mv_spin.value())
        try:
            validated = self._current_limits().validate(mv)
        except VoltageValidationError as exc:
            self.manual_mv_spin.setStyleSheet(f"border: 1.5px solid {self._palette.danger};")
            self.manual_voltage_hint_lbl.setText(str(exc))
            self._append_cmd_log("ERR", f"Unsafe Voltage Rejected: {exc}")
            self.statusBar().showMessage(f"Unsafe Voltage Rejected: {exc}")
            return
        self.manual_mv_spin.setStyleSheet("")
        self.manual_voltage_hint_lbl.setText(f"Auto-applied: {validated} mV ({validated / 1000.0:.3f} V)")
        self._settings.default_manual_voltage_mv = validated
        save_settings(self._settings)
        self._worker.request_set_voltage(validated)
        self.statusBar().showMessage(f"Applied voltage setpoint: {validated} mV (graphs stay stopped until Start)")

    def _on_dut_power_switch_clicked(self, target: bool) -> None:
        if not self._last_hw_status.connected:
            self.dut_power_switch.blockSignals(True)
            self.dut_power_switch.setChecked(False)
            self.dut_power_switch.blockSignals(False)
            return
        if target and self._last_hw_status.voltage_setpoint_mv is None:
            # Auto-validate & apply current voltage first if valid, otherwise reject safely
            mv = int(self.manual_mv_spin.value())
            try:
                validated = self._current_limits().validate(mv)
            except VoltageValidationError as exc:
                self.dut_power_switch.blockSignals(True)
                self.dut_power_switch.setChecked(False)
                self.dut_power_switch.blockSignals(False)
                self._append_cmd_log("ERR", f"Unsafe Voltage Rejected: {exc}")
                QMessageBox.warning(self, "Unsafe Voltage Rejected", str(exc))
                return
            self._worker.request_set_voltage(validated)
        self._worker.request_set_dut_power(bool(target))

    def _on_toggle_dut_power(self) -> None:
        if not self._last_hw_status.connected:
            return
        target = not self._last_hw_status.dut_power_on
        self._on_dut_power_switch_clicked(target)

    # ------------------------------------------------------------------ State gating

    def _update_controls_for_state(self) -> None:
        fsm = self._engine.state_machine
        st = fsm.state

        state_colors = {
            SimulationState.DISCONNECTED: "#64748b",
            SimulationState.IDLE: "#475569",
            SimulationState.READY: self._palette.accent,
            SimulationState.RUNNING: self._palette.success,
            SimulationState.PAUSED: self._palette.warning,
            SimulationState.COMPLETED: "#0ea5e9",
            SimulationState.STOPPED: "#64748b",
            SimulationState.ERROR: self._palette.danger,
        }
        fg = "#0f172a" if st in (SimulationState.PAUSED, SimulationState.RUNNING) else "#ffffff"
        self.state_badge.set_badge(st.value, state_colors[st], fg)

        connected = fsm.is_connected
        is_manual = self._current_mode() == SimulationMode.MANUAL
        self.connect_btn.setEnabled(not connected)
        self.disconnect_btn.setEnabled(connected)
        self.port_combo.setEnabled(not connected)
        self.refresh_ports_btn.setEnabled(not connected)

        # Lock battery & profile while active
        can_cfg = fsm.can_change_battery
        self.src_meter_btn.setEnabled(can_cfg)
        self.amp_meter_btn.setEnabled(can_cfg)
        self.select_battery_btn.setEnabled(can_cfg)
        self.import_profile_btn.setEnabled(can_cfg)
        self.mode_combo.setEnabled(can_cfg)
        self.duration_preset_combo.setEnabled(can_cfg and self._current_mode() == SimulationMode.TIME_BASED)
        self.custom_duration_spin.setEnabled(can_cfg and self._current_mode() == SimulationMode.TIME_BASED)
        self.initial_soc_spin.setEnabled(can_cfg and not is_manual)
        self.eff_capacity_spin.setEnabled(can_cfg and not is_manual)
        self.extrapolate_chk.setEnabled(can_cfg and not is_manual)
        self.dut_min_spin.setEnabled(can_cfg)
        self.dut_max_spin.setEnabled(can_cfg)

        # Simulation transport controls
        can_start_now = fsm.can_start and not is_manual
        self.start_btn.setEnabled(can_start_now)
        self.start_btn.setText(
            "Start New" if st in (SimulationState.COMPLETED, SimulationState.STOPPED) else "Start"
        )
        if fsm.can_resume:
            target_role = "primary"
            self.pause_resume_btn.setText("Resume")
            self.pause_resume_btn.setToolTip("Resume simulation from paused position.")
            self.pause_resume_btn.setEnabled(True)
        else:
            target_role = "warning"
            self.pause_resume_btn.setText("Pause")
            self.pause_resume_btn.setToolTip("Pause simulation and hold current voltage.")
            self.pause_resume_btn.setEnabled(fsm.can_pause)
        if target_role != self._pause_resume_role:
            self._pause_resume_role = target_role
            self.pause_resume_btn.setProperty("role", target_role)
            self.pause_resume_btn.style().unpolish(self.pause_resume_btn)
            self.pause_resume_btn.style().polish(self.pause_resume_btn)
        self.stop_btn.setEnabled(fsm.can_stop)
        self.restart_btn.setEnabled(fsm.can_restart and not is_manual)
        self.new_session_btn.setEnabled(
            connected and st in (SimulationState.COMPLETED, SimulationState.STOPPED, SimulationState.ERROR)
        )

        # Manual controls blocked during active automatic simulation
        allow_manual = connected and fsm.can_manual_control
        self.manual_mv_spin.setEnabled(not fsm.is_active)
        self.manual_v_spin.setEnabled(not fsm.is_active)
        self.voltage_slider.setEnabled(not fsm.is_active)
        self.inc_v_btn.setEnabled(not fsm.is_active)
        self.dec_v_btn.setEnabled(not fsm.is_active)
        self.dut_power_switch.setEnabled(connected)
        self.capture_toggle_btn.setEnabled(allow_manual)

        # Emergency off ALWAYS accessible
        self.emergency_btn.setEnabled(True)

        has_log = self._logger.csv_path is not None and self._logger.csv_path.exists()
        self.export_csv_btn.setEnabled(has_log)
        self.export_json_btn.setEnabled(has_log)

    # ------------------------------------------------------------------ Sessions & Export

    def _open_session_viewer(self) -> None:
        dlg = SessionViewerDialog(self._store, self._palette, self)
        dlg.exec()

    def _export_current_csv(self) -> None:
        if not self._logger.csv_path:
            return
        dest, _ = QFileDialog.getSaveFileName(
            self,
            "Export Simulation CSV",
            str(Path.home() / f"{self._logger.session_id or 'simulation'}.csv"),
            "CSV Files (*.csv)",
        )
        if not dest:
            return
        try:
            self._logger.export_csv(dest)
            QMessageBox.information(self, "Exported", f"CSV exported to:\n{dest}")
        except Exception as exc:
            QMessageBox.critical(self, "Export Error", str(exc))

    def _export_current_json(self) -> None:
        if not self._logger.csv_path:
            return
        dest, _ = QFileDialog.getSaveFileName(
            self,
            "Export Simulation JSON",
            str(Path.home() / f"{self._logger.session_id or 'simulation'}.json"),
            "JSON Files (*.json)",
        )
        if not dest:
            return
        try:
            self._logger.export_json(dest)
            QMessageBox.information(self, "Exported", f"JSON exported to:\n{dest}")
        except Exception as exc:
            QMessageBox.critical(self, "Export Error", str(exc))

    # ------------------------------------------------------------------ Cleanup

    def closeEvent(self, event: QCloseEvent) -> None:
        logger.info("Application shutting down — performing safe hardware cleanup")
        self._sim_timer.stop()
        self._plot_timer.stop()
        if self._logger.active:
            self._logger.log_event("Application closing")
            self._logger.close("STOPPED")
        save_settings(self._settings)
        self._worker.shutdown()
        event.accept()
