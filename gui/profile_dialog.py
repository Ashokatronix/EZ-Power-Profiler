"""Dialog for importing, exporting, editing metadata, previewing, and comparing profiles."""

from __future__ import annotations

from pathlib import Path
from typing import Optional

import numpy as np
import pyqtgraph as pg
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from battery.database import BatteryDatabase
from battery.models import DischargeProfile, VerificationStatus
from battery.profile_manager import ProfileManager, ProfileValidationError
from gui.theme import ThemePalette

_COMPARE_COLORS = ("#38bdf8", "#f59e0b", "#22c55e", "#a78bfa", "#f43f5e", "#14b8a6")


class ProfileManagerDialog(QDialog):
    """Import/Export, metadata editor, single-profile plot, and multi-profile overlay comparator."""

    def __init__(self, database: BatteryDatabase, palette: ThemePalette, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Battery Discharge Profile Manager")
        self.resize(1040, 640)
        self._db = database
        self._palette = palette
        self._profiles: list[DischargeProfile] = []
        self._active_profile: Optional[DischargeProfile] = None

        root = QVBoxLayout(self)
        root.setSpacing(10)

        # Toolbar row
        top_bar = QHBoxLayout()
        self.import_btn = QPushButton("Import CSV / JSON...")
        self.import_btn.setProperty("role", "primary")
        self.export_btn = QPushButton("Export Selected...")
        self.save_meta_btn = QPushButton("Save Metadata")
        self.compare_btn = QPushButton("Compare Checked Curves")
        top_bar.addWidget(self.import_btn)
        top_bar.addWidget(self.export_btn)
        top_bar.addWidget(self.save_meta_btn)
        top_bar.addWidget(self.compare_btn)
        top_bar.addStretch()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        top_bar.addWidget(close_btn)
        root.addLayout(top_bar)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        # Left list with checkboxes for comparison
        left_panel = QWidget()
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(QLabel("Available Profiles (check to compare):"))
        self.profile_list = QListWidget()
        left_layout.addWidget(self.profile_list)
        splitter.addWidget(left_panel)

        # Center metadata editor
        meta_panel = QWidget()
        meta_layout = QFormLayout(meta_panel)
        self.name_edit = QLineEdit()
        self.mfr_edit = QLineEdit()
        self.model_edit = QLineEdit()
        self.chemistry_edit = QLineEdit()
        self.cap_spin = QDoubleSpinBox()
        self.cap_spin.setRange(1.0, 10000.0)
        self.cap_spin.setSuffix(" mAh")
        self.cutoff_spin = QDoubleSpinBox()
        self.cutoff_spin.setRange(0.8, 5.0)
        self.cutoff_spin.setDecimals(2)
        self.cutoff_spin.setSuffix(" V")
        self.temp_spin = QDoubleSpinBox()
        self.temp_spin.setRange(-60.0, 150.0)
        self.temp_spin.setSuffix(" °C")
        self.load_edit = QLineEdit()
        self.source_edit = QLineEdit()
        self.url_edit = QLineEdit()
        self.revision_edit = QLineEdit()
        self.status_combo = QComboBox()
        for st in VerificationStatus:
            if st != VerificationStatus.UNAVAILABLE:
                self.status_combo.addItem(st.value, st)
        self.conditions_edit = QTextEdit()
        self.conditions_edit.setMaximumHeight(68)
        self.notes_edit = QTextEdit()
        self.notes_edit.setMaximumHeight(68)
        self.info_label = QLabel("")
        self.info_label.setProperty("role", "muted")
        self.info_label.setWordWrap(True)

        meta_layout.addRow("Name:", self.name_edit)
        meta_layout.addRow("Manufacturer:", self.mfr_edit)
        meta_layout.addRow("Model:", self.model_edit)
        meta_layout.addRow("Chemistry:", self.chemistry_edit)
        meta_layout.addRow("Rated Capacity:", self.cap_spin)
        meta_layout.addRow("Cutoff Voltage:", self.cutoff_spin)
        meta_layout.addRow("Temperature:", self.temp_spin)
        meta_layout.addRow("Load Condition:", self.load_edit)
        meta_layout.addRow("Source:", self.source_edit)
        meta_layout.addRow("Datasheet URL:", self.url_edit)
        meta_layout.addRow("Revision:", self.revision_edit)
        meta_layout.addRow("Verification:", self.status_combo)
        meta_layout.addRow("Test Conditions:", self.conditions_edit)
        meta_layout.addRow("Notes:", self.notes_edit)
        meta_layout.addRow("Raw Data:", self.info_label)
        splitter.addWidget(meta_panel)

        # Right preview / comparison plot
        self.plot_widget = pg.PlotWidget(title="Discharge Curve Preview")
        self.plot_widget.setBackground(palette.bg_plot)
        self.plot_widget.showGrid(x=True, y=True, alpha=palette.grid_alpha)
        self.plot_widget.setLabel("left", "Voltage", units="V")
        self.plot_widget.setLabel("bottom", "Normalized Discharge Progress", units="%")
        self.plot_widget.addLegend(offset=(8, 8))
        splitter.addWidget(self.plot_widget)

        splitter.setSizes([280, 320, 440])
        root.addWidget(splitter, stretch=1)

        # Connect signals
        self.import_btn.clicked.connect(self._on_import)
        self.export_btn.clicked.connect(self._on_export)
        self.save_meta_btn.clicked.connect(self._on_save_metadata)
        self.compare_btn.clicked.connect(self._on_compare)
        self.profile_list.currentRowChanged.connect(self._on_select_row)

        self._refresh_list()

    def _refresh_list(self, select_id: str | None = None) -> None:
        self._profiles = self._db.get_all_profiles()
        self.profile_list.clear()
        target_row = 0 if self._profiles else -1
        for idx, prof in enumerate(self._profiles):
            item = QListWidgetItem(prof.display_label)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            item.setData(Qt.ItemDataRole.UserRole, prof.profile_id)
            self.profile_list.addItem(item)
            if select_id and prof.profile_id == select_id:
                target_row = idx
        if target_row >= 0:
            self.profile_list.setCurrentRow(target_row)

    def _on_select_row(self, row: int) -> None:
        if row < 0 or row >= len(self._profiles):
            self._active_profile = None
            return
        prof = self._profiles[row]
        self._active_profile = prof
        self.name_edit.setText(prof.name)
        self.mfr_edit.setText(prof.manufacturer)
        self.model_edit.setText(prof.battery_model)
        self.chemistry_edit.setText(prof.chemistry)
        self.cap_spin.setValue(prof.rated_capacity_mah)
        self.cutoff_spin.setValue(prof.cutoff_voltage_v)
        self.temp_spin.setValue(prof.temperature_c if prof.temperature_c is not None else 23.0)
        self.load_edit.setText(prof.load_description)
        self.source_edit.setText(prof.source)
        self.url_edit.setText(prof.source_url)
        self.revision_edit.setText(prof.revision)
        idx = self.status_combo.findData(prof.verification_status)
        if idx >= 0:
            self.status_combo.setCurrentIndex(idx)
        self.conditions_edit.setPlainText(prof.test_conditions)
        self.notes_edit.setPlainText(prof.notes)
        self.info_label.setText(
            f"{len(prof.raw_points)} points | axis={prof.axis_type.value} | "
            f"units=({prof.x_unit}, {prof.y_unit})"
        )
        self._plot_single(prof)

    def _plot_single(self, profile: DischargeProfile) -> None:
        self.plot_widget.clear()
        self.plot_widget.setTitle(f"{profile.name}")
        norm = ProfileManager.normalize(profile)
        x_pct = norm.progress * 100.0
        self.plot_widget.plot(
            x_pct,
            norm.voltage_v,
            name=f"{profile.battery_model} ({profile.axis_type.value})",
            pen=pg.mkPen(self._palette.voltage_line, width=2.4),
            symbol="o",
            symbolSize=5,
            symbolBrush=self._palette.accent,
        )

    def _on_compare(self) -> None:
        selected: list[DischargeProfile] = []
        for i in range(self.profile_list.count()):
            item = self.profile_list.item(i)
            if item.checkState() == Qt.CheckState.Checked:
                selected.append(self._profiles[i])
        if len(selected) < 2:
            QMessageBox.information(
                self,
                "Compare Profiles",
                "Check at least two profiles in the list to overlay-compare them.",
            )
            return
        comp = ProfileManager.compare_profiles(selected)
        self.plot_widget.clear()
        self.plot_widget.setTitle("Profile Comparison Overlay")
        progress_pct = np.asarray(comp["progress"]) * 100.0
        for idx, s in enumerate(comp["series"]):  # type: ignore[arg-type]
            color = _COMPARE_COLORS[idx % len(_COMPARE_COLORS)]
            self.plot_widget.plot(
                progress_pct,
                s["voltage_v"],
                name=str(s["label"]),
                pen=pg.mkPen(color, width=2.2),
            )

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
            QMessageBox.critical(self, "Invalid Profile File", str(exc))
            return
        QMessageBox.information(
            self,
            "Profile Imported",
            f"Imported '{imported.name}' ({len(imported.raw_points)} points) for "
            f"{imported.manufacturer} {imported.battery_model}.",
        )
        self._refresh_list(select_id=imported.profile_id)

    def _on_export(self) -> None:
        if self._active_profile is None:
            return
        default_name = f"{self._active_profile.profile_id}.json"
        path_str, _ = QFileDialog.getSaveFileName(
            self,
            "Export Discharge Profile",
            str(Path.home() / default_name),
            "JSON (*.json);;CSV (*.csv)",
        )
        if not path_str:
            return
        try:
            out = ProfileManager.export_profile(self._active_profile, path_str)
        except ProfileValidationError as exc:
            QMessageBox.critical(self, "Export Failed", str(exc))
            return
        QMessageBox.information(self, "Exported", f"Profile saved to:\n{out}")

    def _on_save_metadata(self) -> None:
        if self._active_profile is None:
            return
        prof = self._active_profile
        prof.name = self.name_edit.text().strip() or prof.name
        prof.manufacturer = self.mfr_edit.text().strip() or prof.manufacturer
        prof.battery_model = self.model_edit.text().strip() or prof.battery_model
        prof.chemistry = self.chemistry_edit.text().strip() or prof.chemistry
        prof.rated_capacity_mah = float(self.cap_spin.value())
        prof.cutoff_voltage_v = float(self.cutoff_spin.value())
        prof.temperature_c = float(self.temp_spin.value())
        prof.load_description = self.load_edit.text().strip()
        prof.source = self.source_edit.text().strip()
        prof.source_url = self.url_edit.text().strip()
        prof.revision = self.revision_edit.text().strip()
        st = self.status_combo.currentData()
        if isinstance(st, VerificationStatus):
            prof.verification_status = st
            prof.is_generic = st == VerificationStatus.ILLUSTRATIVE_GENERIC
        prof.test_conditions = self.conditions_edit.toPlainText().strip()
        prof.notes = self.notes_edit.toPlainText().strip()

        try:
            self._db.save_profile_metadata(prof)
        except ProfileValidationError as exc:
            QMessageBox.critical(self, "Validation Error", str(exc))
            return
        QMessageBox.information(self, "Saved", "Profile metadata updated and saved locally.")
        self._refresh_list(select_id=prof.profile_id)
