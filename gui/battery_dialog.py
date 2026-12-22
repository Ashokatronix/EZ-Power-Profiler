"""Popup dialog for selecting battery manufacturer/model/profile and inspecting its curve."""

from __future__ import annotations

import html
from pathlib import Path
from typing import Optional

import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from battery.database import BatteryDatabase, UNAVAILABLE_PROFILE_MESSAGE
from battery.models import BatteryEntry, CurveAxisType, DischargeProfile, VerificationStatus
from battery.profile_manager import ProfileManager, ProfileValidationError
from gui.profile_dialog import ProfileManagerDialog
from gui.theme import ThemePalette


def _when_to_use_hint(profile: DischargeProfile) -> str:
    """Return practical guidance explaining when to pick a given profile type."""
    if profile.axis_type == CurveAxisType.TIME_VS_VOLTAGE:
        hint = (
            "Best for <b>Time-Based Discharge</b> tests: compresses a full datasheet "
            "service-life curve (e.g., 1000 h) into a short test duration (1 min–24 h) "
            "to verify firmware brownout &amp; low-voltage behavior quickly."
        )
    elif profile.axis_type == CurveAxisType.CAPACITY_VS_VOLTAGE:
        hint = (
            "Best for <b>Capacity-Based Simulation</b> or comparing mAh curves: maps "
            "measured consumed charge (mAh) directly to voltage. Also works in Time-Based mode."
        )
    elif profile.axis_type == CurveAxisType.SOC_VS_VOLTAGE:
        hint = (
            "Best for <b>Capacity-Based Simulation</b> and starting at a custom SOC% "
            "(e.g., testing a half-depleted battery from 50% to 0%). Also works in Time-Based mode."
        )
    else:
        hint = "Select when matching your DUT test objective and load conditions."

    if profile.is_generic or profile.verification_status == VerificationStatus.ILLUSTRATIVE_GENERIC:
        hint += " <i>(Software/demo curve only — import real data for certification.)</i>"
    elif profile.verification_status == VerificationStatus.USER_MEASURED:
        hint += " <i>(Reflects your imported lab measurement conditions.)</i>"
    elif profile.verification_status == VerificationStatus.VERIFIED_DATASHEET:
        hint += " <i>(Matches official manufacturer datasheet test conditions.)</i>"
    return hint


def format_profile_tooltip(profile: DischargeProfile) -> str:
    """Build a crisp HTML tooltip summarizing a discharge profile and when to use it."""
    status = html.escape(profile.verification_status.value)
    temp_str = f"{profile.temperature_c:.1f} °C" if profile.temperature_c is not None else "Unspecified"
    notes = html.escape(profile.notes) if profile.notes else "—"
    cond = html.escape(profile.test_conditions) if profile.test_conditions else "—"
    when_to_use = _when_to_use_hint(profile)
    return (
        f"<b>{html.escape(profile.name)}</b><br>"
        f"<b>When to use:</b> {when_to_use}<br>"
        f"<hr>"
        f"<b>Battery:</b> {html.escape(profile.manufacturer)} {html.escape(profile.battery_model)} "
        f"({html.escape(profile.chemistry)})<br>"
        f"<b>Curve Type:</b> {html.escape(profile.axis_type.value)} "
        f"[{html.escape(profile.x_unit)} vs {html.escape(profile.y_unit)}]<br>"
        f"<b>Points:</b> {len(profile.raw_points)} &nbsp;|&nbsp; "
        f"<b>Nominal:</b> {profile.nominal_voltage_v:.2f} V &nbsp;|&nbsp; "
        f"<b>Cutoff:</b> {profile.cutoff_voltage_v:.2f} V<br>"
        f"<b>Rated Cap.:</b> {profile.rated_capacity_mah:.0f} mAh &nbsp;|&nbsp; "
        f"<b>Temp:</b> {temp_str}<br>"
        f"<b>Load:</b> {html.escape(profile.load_description)}<br>"
        f"<b>Status:</b> {status}<br>"
        f"<b>Source:</b> {html.escape(profile.source)}<br>"
        f"<b>Conditions:</b> {cond}<br>"
        f"<b>Notes:</b> {notes}"
    )


class BatterySelectDialog(QDialog):
    """Popup window to choose manufacturer, model, discharge profile, and view the curve."""

    def __init__(
        self,
        database: BatteryDatabase,
        palette: ThemePalette,
        current_entry: Optional[BatteryEntry] = None,
        current_profile: Optional[DischargeProfile] = None,
        include_generic: bool = True,
        parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Select Battery & Discharge Profile")
        self.resize(980, 560)
        self._db = database
        self._palette = palette
        self.selected_entry: Optional[BatteryEntry] = current_entry
        self.selected_profile: Optional[DischargeProfile] = current_profile
        self.include_generic: bool = include_generic

        root = QVBoxLayout(self)
        root.setSpacing(10)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left column: Selection & Metadata
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 6, 0)
        form = QFormLayout()
        form.setSpacing(8)

        self.mfr_combo = QComboBox()
        self.model_combo = QComboBox()
        self.show_generic_chk = QCheckBox("Include generic illustrative curves")
        self.show_generic_chk.setChecked(include_generic)
        self.profile_combo = QComboBox()
        self.profile_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.profile_combo.setMinimumContentsLength(22)

        form.addRow("Manufacturer:", self.mfr_combo)
        form.addRow("Model:", self.model_combo)
        form.addRow("", self.show_generic_chk)
        form.addRow("Profile:", self.profile_combo)
        left_layout.addLayout(form)

        self.warning_lbl = QLabel(UNAVAILABLE_PROFILE_MESSAGE)
        self.warning_lbl.setProperty("role", "warning_banner")
        self.warning_lbl.setWordWrap(True)
        left_layout.addWidget(self.warning_lbl)

        left_layout.addWidget(QLabel("Battery & Profile Details:"))
        self.details_text = QTextEdit()
        self.details_text.setReadOnly(True)
        left_layout.addWidget(self.details_text, stretch=1)

        tool_row = QHBoxLayout()
        self.import_btn = QPushButton("Import CSV / JSON...")
        self.manage_btn = QPushButton("Manage / Compare...")
        tool_row.addWidget(self.import_btn)
        tool_row.addWidget(self.manage_btn)
        left_layout.addLayout(tool_row)

        splitter.addWidget(left)

        # Right column: Live Curve Preview
        self.plot_widget = pg.PlotWidget(title="Discharge Curve Preview")
        self.plot_widget.setBackground(palette.bg_plot)
        self.plot_widget.showGrid(x=True, y=True, alpha=palette.grid_alpha)
        self.plot_widget.setLabel("left", "Voltage", units="V")
        self.plot_widget.setLabel("bottom", "Normalized Discharge Progress", units="%")
        for axis_name in ("left", "bottom"):
            axis = self.plot_widget.getAxis(axis_name)
            axis.setTextPen(pg.mkPen(palette.text_secondary))
            axis.setPen(pg.mkPen(palette.border))
        title_item = self.plot_widget.getPlotItem().titleLabel
        if title_item is not None:
            title_item.setAttr("color", palette.text_primary)
        splitter.addWidget(self.plot_widget)

        splitter.setSizes([420, 560])
        root.addWidget(splitter, stretch=1)

        # Bottom OK / Cancel
        bottom = QHBoxLayout()
        bottom.addStretch()
        self.cancel_btn = QPushButton("Cancel")
        self.apply_btn = QPushButton("Use Selected Battery")
        self.apply_btn.setProperty("role", "primary")
        bottom.addWidget(self.cancel_btn)
        bottom.addWidget(self.apply_btn)
        root.addLayout(bottom)

        # Signals
        self.mfr_combo.currentTextChanged.connect(self._on_mfr_changed)
        self.model_combo.currentIndexChanged.connect(self._on_model_changed)
        self.show_generic_chk.toggled.connect(lambda _checked: self._populate_profiles())
        self.profile_combo.currentIndexChanged.connect(self._on_profile_changed)
        self.import_btn.clicked.connect(self._on_import)
        self.manage_btn.clicked.connect(self._on_manage)
        self.cancel_btn.clicked.connect(self.reject)
        self.apply_btn.clicked.connect(self._on_apply)

        # Populate initial values
        self._populate_manufacturers(current_entry, current_profile)

    def _populate_manufacturers(
        self,
        entry: Optional[BatteryEntry],
        profile: Optional[DischargeProfile],
    ) -> None:
        self.mfr_combo.blockSignals(True)
        self.mfr_combo.clear()
        for mfr in self._db.get_manufacturers():
            self.mfr_combo.addItem(mfr)
        if entry:
            idx = self.mfr_combo.findText(entry.manufacturer)
            if idx >= 0:
                self.mfr_combo.setCurrentIndex(idx)
        self.mfr_combo.blockSignals(False)
        self._on_mfr_changed(self.mfr_combo.currentText(), entry, profile)

    def _on_mfr_changed(
        self,
        manufacturer: str,
        target_entry: Optional[BatteryEntry] = None,
        target_profile: Optional[DischargeProfile] = None,
    ) -> None:
        self.model_combo.blockSignals(True)
        self.model_combo.clear()
        for entry in self._db.get_models(manufacturer):
            self.model_combo.addItem(entry.model, entry)
        if target_entry and target_entry.manufacturer == manufacturer:
            idx = self.model_combo.findText(target_entry.model)
            if idx >= 0:
                self.model_combo.setCurrentIndex(idx)
        else:
            cr2032 = self.model_combo.findText("CR2032")
            if cr2032 >= 0:
                self.model_combo.setCurrentIndex(cr2032)
        self.model_combo.blockSignals(False)
        self._on_model_changed(self.model_combo.currentIndex(), target_profile)

    def _on_model_changed(
        self,
        index: int,
        target_profile: Optional[DischargeProfile] = None,
    ) -> None:
        entry = self.model_combo.itemData(index)
        self.selected_entry = entry if isinstance(entry, BatteryEntry) else None
        self._populate_profiles(target_profile)

    def _populate_profiles(self, target_profile: Optional[DischargeProfile] = None) -> None:
        if self.selected_entry is None:
            return
        self.include_generic = self.show_generic_chk.isChecked()
        profiles = self._db.get_profiles_for_entry(
            self.selected_entry,
            include_generic=self.include_generic,
        )
        self.profile_combo.blockSignals(True)
        self.profile_combo.clear()
        selected_idx = 0
        for idx, p in enumerate(profiles):
            self.profile_combo.addItem(p.display_label, p)
            self.profile_combo.setItemData(idx, format_profile_tooltip(p), Qt.ItemDataRole.ToolTipRole)
            if target_profile and p.profile_id == target_profile.profile_id:
                selected_idx = idx
        if profiles:
            self.profile_combo.setCurrentIndex(selected_idx)
        self.profile_combo.view().setMinimumWidth(520)
        self.profile_combo.blockSignals(False)
        self._on_profile_changed(self.profile_combo.currentIndex())

    def _on_profile_changed(self, index: int) -> None:
        prof = self.profile_combo.itemData(index) if index >= 0 else None
        self.selected_profile = prof if isinstance(prof, DischargeProfile) else None
        entry = self.selected_entry

        if prof is not None:
            self.profile_combo.setToolTip(format_profile_tooltip(prof))
        else:
            self.profile_combo.setToolTip(UNAVAILABLE_PROFILE_MESSAGE)

        # Warning banner
        if entry and not entry.has_verified_profile:
            if prof is None:
                self.warning_lbl.setText(UNAVAILABLE_PROFILE_MESSAGE)
            elif prof.is_generic:
                self.warning_lbl.setText(
                    f"{UNAVAILABLE_PROFILE_MESSAGE} Previewing generic ILLUSTRATIVE curve "
                    "(NOT manufacturer-certified data)."
                )
            else:
                self.warning_lbl.setVisible(False)
                self._render_details_and_plot(entry, prof)
                return
            self.warning_lbl.setVisible(True)
        else:
            self.warning_lbl.setVisible(False)

        self._render_details_and_plot(entry, prof)

    def _render_details_and_plot(
        self,
        entry: Optional[BatteryEntry],
        prof: Optional[DischargeProfile],
    ) -> None:
        lines: list[str] = []
        if entry:
            lines.extend([
                f"Manufacturer: {entry.manufacturer}",
                f"Model: {entry.model} ({entry.chemistry})",
                f"Nominal Voltage: {entry.nominal_voltage_v:.2f} V",
                f"Rated Capacity: {entry.rated_capacity_mah:.0f} mAh",
                f"Cutoff Voltage: {entry.cutoff_voltage_v:.2f} V",
                f"Datasheet Load: {entry.load_description}",
                f"Test Conditions: {entry.discharge_test_conditions}",
            ])
            if entry.datasheet_url:
                lines.append(f"Datasheet URL: {entry.datasheet_url}")
        if prof:
            lines.extend([
                "",
                f"Active Curve: {prof.name}",
                f"Axis Type: {prof.axis_type.value} ({prof.x_unit} vs {prof.y_unit})",
                f"Data Points: {len(prof.raw_points)}",
                f"Verification: {prof.verification_status.value}",
                f"Source: {prof.source}",
                f"Notes: {prof.notes or '—'}",
            ])
        self.details_text.setPlainText("\n".join(lines))

        self.plot_widget.clear()
        if prof is None:
            self.plot_widget.setTitle("No Discharge Curve Selected")
            return
        norm = ProfileManager.normalize(prof)
        self.plot_widget.setTitle(f"{prof.name} ({prof.x_unit} → normalized %)")
        self.plot_widget.plot(
            norm.progress * 100.0,
            norm.voltage_v,
            pen=pg.mkPen(self._palette.voltage_line, width=2.5),
            symbol="o",
            symbolSize=6,
            symbolBrush=self._palette.accent,
        )
        self.plot_widget.autoRange()

    def _on_import(self) -> None:
        path_str, _ = QFileDialog.getOpenFileName(
            self,
            "Import Battery Discharge Profile",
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
        self._populate_profiles(target_profile=imported)

    def _on_manage(self) -> None:
        dlg = ProfileManagerDialog(self._db, self._palette, self)
        dlg.exec()
        self._populate_profiles(target_profile=self.selected_profile)

    def _on_apply(self) -> None:
        self.include_generic = self.show_generic_chk.isChecked()
        self.accept()
