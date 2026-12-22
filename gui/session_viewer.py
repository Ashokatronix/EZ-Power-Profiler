"""Dialog for browsing, inspecting, and exporting previously recorded sessions."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import numpy as np
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QMessageBox,
    QPushButton,
    QSplitter,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from gui.plots import TelemetryPlotsWidget
from gui.theme import ThemePalette
from storage.session_store import SessionStore, StoredSession


class SessionViewerDialog(QDialog):
    """Reopen previous simulation sessions and view recorded graphs & metadata."""

    def __init__(self, store: SessionStore, palette: ThemePalette, parent=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Saved Simulation Sessions")
        self.resize(1120, 680)
        self._store = store
        self._palette = palette
        self._sessions: list[StoredSession] = []
        self._selected: Optional[StoredSession] = None

        root = QVBoxLayout(self)
        top_bar = QHBoxLayout()
        self.refresh_btn = QPushButton("Refresh")
        self.export_csv_btn = QPushButton("Export CSV...")
        self.export_json_btn = QPushButton("Export JSON Bundle...")
        top_bar.addWidget(self.refresh_btn)
        top_bar.addWidget(self.export_csv_btn)
        top_bar.addWidget(self.export_json_btn)
        top_bar.addStretch()
        close_btn = QPushButton("Close")
        close_btn.clicked.connect(self.accept)
        top_bar.addWidget(close_btn)
        root.addLayout(top_bar)

        splitter = QSplitter(Qt.Orientation.Horizontal)

        left_widget = QWidget()
        left_layout = QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(QLabel("Recorded Sessions:"))
        self.session_list = QListWidget()
        left_layout.addWidget(self.session_list, stretch=2)
        left_layout.addWidget(QLabel("Session Metadata & Events:"))
        self.meta_text = QTextEdit()
        self.meta_text.setReadOnly(True)
        left_layout.addWidget(self.meta_text, stretch=1)
        splitter.addWidget(left_widget)

        self.plots = TelemetryPlotsWidget(palette)
        splitter.addWidget(self.plots)
        splitter.setSizes([320, 800])
        root.addWidget(splitter, stretch=1)

        self.refresh_btn.clicked.connect(self._reload)
        self.export_csv_btn.clicked.connect(self._export_csv)
        self.export_json_btn.clicked.connect(self._export_json)
        self.session_list.currentRowChanged.connect(self._on_select_row)

        self._reload()

    def _reload(self) -> None:
        self._sessions = self._store.list_sessions()
        self.session_list.clear()
        for sess in self._sessions:
            m = sess.metadata
            mock_tag = " [MOCK]" if m.is_mock_hardware else ""
            self.session_list.addItem(
                f"{m.session_id}{mock_tag}\n{m.manufacturer} {m.battery_model} | {m.final_state or 'OPEN'}"
            )
        if self._sessions:
            self.session_list.setCurrentRow(0)
        else:
            self.meta_text.setPlainText("No saved sessions found yet.")

    def _on_select_row(self, row: int) -> None:
        if row < 0 or row >= len(self._sessions):
            self._selected = None
            return
        sess = self._sessions[row]
        self._selected = sess
        m = sess.metadata
        lines = [
            f"Session ID: {m.session_id}",
            f"Battery: {m.manufacturer} {m.battery_model}",
            f"Profile: {m.profile_name} ({m.profile_id})",
            f"Mode: {m.simulation_mode}",
            f"Hardware: {'MOCK (SIMULATED)' if m.is_mock_hardware else 'Real Nordic PPK2'}",
            f"Duration (cfg): {m.configured_duration_s:.1f} s",
            f"Effective / Nominal Cap: {m.effective_capacity_mah:.1f} / {m.nominal_capacity_mah:.1f} mAh",
            f"Avg Current: {m.avg_current_ua:.2f} µA | Peak: {m.peak_current_ua:.2f} µA",
            f"Consumed Charge: {m.total_consumed_capacity_mah:.5f} mAh",
            f"Samples: {m.sample_count} | Final State: {m.final_state}",
        ]
        if m.events:
            lines.append("\nEvents:")
            for ev in m.events[-15:]:
                lines.append(f"  - {ev.get('timestamp', '')}: {ev.get('event', '')}")
        self.meta_text.setPlainText("\n".join(lines))

        try:
            df = sess.load_dataframe()
        except Exception as exc:
            QMessageBox.warning(self, "Load Error", f"Failed to load CSV measurements:\n{exc}")
            return
        if df.empty:
            self.plots.clear_live_data()
            return
        t_arr = df["elapsed_simulation_s"].to_numpy(dtype=np.float64)
        v_arr = df["voltage_setpoint_mv"].to_numpy(dtype=np.float64) / 1000.0
        i_arr = df["measured_current_ua"].to_numpy(dtype=np.float64)
        s_arr = df["soc_percent"].to_numpy(dtype=np.float64)
        c_arr = df["consumed_capacity_mah"].to_numpy(dtype=np.float64)
        self.plots.load_series(t_arr, v_arr, i_arr, s_arr, c_arr)

    def _export_csv(self) -> None:
        if self._selected is None:
            return
        dest, _ = QFileDialog.getSaveFileName(
            self,
            "Export Session CSV",
            str(Path.home() / f"{self._selected.metadata.session_id}.csv"),
            "CSV Files (*.csv)",
        )
        if not dest:
            return
        Path(dest).write_bytes(self._selected.csv_path.read_bytes())
        QMessageBox.information(self, "Exported", f"Session CSV exported to:\n{dest}")

    def _export_json(self) -> None:
        if self._selected is None:
            return
        dest, _ = QFileDialog.getSaveFileName(
            self,
            "Export Session JSON Bundle",
            str(Path.home() / f"{self._selected.metadata.session_id}.json"),
            "JSON Files (*.json)",
        )
        if not dest:
            return
        df = self._selected.load_dataframe()
        meta_raw = json.loads(self._selected.meta_path.read_text(encoding="utf-8"))
        bundle = {"metadata": meta_raw, "measurements": df.to_dict(orient="records")}
        Path(dest).write_text(json.dumps(bundle, indent=2), encoding="utf-8")
        QMessageBox.information(self, "Exported", f"Session JSON exported to:\n{dest}")
