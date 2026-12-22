"""Streaming session logger with unique session IDs, bounded buffer, and CSV/JSON export."""

from __future__ import annotations

import csv
import json
import logging
import time
import uuid
from collections import deque
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from config.settings import SESSIONS_DIR

logger = logging.getLogger(__name__)

LOG_COLUMNS: tuple[str, ...] = (
    "timestamp",
    "session_id",
    "manufacturer",
    "battery_model",
    "profile_id",
    "simulation_mode",
    "elapsed_simulation_s",
    "wall_clock_s",
    "configured_duration_s",
    "soc_percent",
    "voltage_setpoint_mv",
    "measured_current_ua",
    "consumed_capacity_mah",
    "dut_power_on",
    "simulation_state",
    "event",
)


@dataclass
class SessionMetadata:
    """Complete metadata stored alongside session measurement CSV."""

    session_id: str
    created_at_utc: str
    manufacturer: str
    battery_model: str
    profile_id: str
    profile_name: str
    simulation_mode: str
    configured_duration_s: float
    initial_soc_percent: float
    effective_capacity_mah: float
    nominal_capacity_mah: float
    cutoff_voltage_v: float
    voltage_update_interval_ms: int
    logging_interval_ms: int
    is_mock_hardware: bool
    profile_metadata: dict[str, object] = field(default_factory=dict)
    ended_at_utc: str = ""
    final_state: str = ""
    sample_count: int = 0
    avg_current_ua: float = 0.0
    peak_current_ua: float = 0.0
    total_consumed_capacity_mah: float = 0.0
    events: list[dict[str, str]] = field(default_factory=list)


class SessionLogger:
    """Records measurements efficiently without unbounded memory growth."""

    def __init__(
        self,
        sessions_dir: Path | None = None,
        logging_interval_ms: int = 250,
        max_buffer_rows: int = 5000,
    ) -> None:
        self._sessions_dir = sessions_dir or SESSIONS_DIR
        self._logging_interval_s = max(0.05, logging_interval_ms / 1000.0)
        self._buffer: deque[dict[str, object]] = deque(maxlen=max_buffer_rows)
        self._meta: Optional[SessionMetadata] = None
        self._session_dir: Optional[Path] = None
        self._csv_path: Optional[Path] = None
        self._meta_path: Optional[Path] = None
        self._csv_file = None
        self._csv_writer: Optional[csv.DictWriter] = None
        self._last_write_mono: float = 0.0
        self._sum_current_ua: float = 0.0
        self._peak_current_ua: float = 0.0
        self._row_count: int = 0
        self._last_consumed_mah: float = 0.0

    @property
    def active(self) -> bool:
        return self._csv_file is not None and self._meta is not None

    @property
    def session_id(self) -> str:
        return self._meta.session_id if self._meta else ""

    @property
    def csv_path(self) -> Optional[Path]:
        return self._csv_path

    @property
    def metadata_path(self) -> Optional[Path]:
        return self._meta_path

    @property
    def metadata(self) -> Optional[SessionMetadata]:
        return self._meta

    def set_logging_interval_ms(self, interval_ms: int) -> None:
        self._logging_interval_s = max(0.05, interval_ms / 1000.0)

    def start_session(self, meta: SessionMetadata) -> Path:
        """Open a new session directory with streaming CSV + JSON metadata."""
        if self.active:
            self.close("Superseded by new session")

        if not meta.session_id:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
            meta.session_id = f"sim_{stamp}_{uuid.uuid4().hex[:6]}"
        if not meta.created_at_utc:
            meta.created_at_utc = datetime.now(timezone.utc).isoformat()

        self._sessions_dir.mkdir(parents=True, exist_ok=True)
        self._session_dir = self._sessions_dir / meta.session_id
        self._session_dir.mkdir(parents=True, exist_ok=True)
        self._csv_path = self._session_dir / "measurements.csv"
        self._meta_path = self._session_dir / "session.json"

        self._meta = meta
        self._buffer.clear()
        self._sum_current_ua = 0.0
        self._peak_current_ua = 0.0
        self._row_count = 0
        self._last_consumed_mah = 0.0
        self._last_write_mono = 0.0

        self._csv_file = open(self._csv_path, "w", newline="", encoding="utf-8")
        self._csv_writer = csv.DictWriter(self._csv_file, fieldnames=LOG_COLUMNS)
        self._csv_writer.writeheader()
        self._csv_file.flush()
        self._write_metadata()

        logger.info("Started session logging: %s (%s)", meta.session_id, self._session_dir)
        return self._session_dir

    def log_row(
        self,
        *,
        elapsed_simulation_s: float,
        wall_clock_s: float,
        soc_percent: float,
        voltage_setpoint_mv: Optional[int],
        measured_current_ua: float,
        consumed_capacity_mah: float,
        dut_power_on: bool,
        simulation_state: str,
        event: str = "",
        force: bool = False,
        monotonic_now: float | None = None,
    ) -> bool:
        """Write a measurement row respecting the configured logging interval."""
        if not self.active or self._meta is None or self._csv_writer is None:
            return False

        now_mono = time.monotonic() if monotonic_now is None else monotonic_now
        if not force and not event and self._last_write_mono > 0.0:
            if (now_mono - self._last_write_mono) < self._logging_interval_s:
                return False

        ts = datetime.now(timezone.utc).isoformat()
        row = {
            "timestamp": ts,
            "session_id": self._meta.session_id,
            "manufacturer": self._meta.manufacturer,
            "battery_model": self._meta.battery_model,
            "profile_id": self._meta.profile_id,
            "simulation_mode": self._meta.simulation_mode,
            "elapsed_simulation_s": f"{elapsed_simulation_s:.4f}",
            "wall_clock_s": f"{wall_clock_s:.4f}",
            "configured_duration_s": f"{self._meta.configured_duration_s:.2f}",
            "soc_percent": f"{soc_percent:.4f}",
            "voltage_setpoint_mv": "" if voltage_setpoint_mv is None else int(voltage_setpoint_mv),
            "measured_current_ua": f"{measured_current_ua:.3f}",
            "consumed_capacity_mah": f"{consumed_capacity_mah:.6f}",
            "dut_power_on": str(bool(dut_power_on)).lower(),
            "simulation_state": simulation_state,
            "event": event,
        }
        self._csv_writer.writerow(row)
        if self._row_count % 20 == 0 or event or force:
            self._csv_file.flush()

        self._buffer.append(row)
        self._row_count += 1
        self._sum_current_ua += measured_current_ua
        self._peak_current_ua = max(self._peak_current_ua, measured_current_ua)
        self._last_consumed_mah = consumed_capacity_mah
        self._last_write_mono = now_mono

        if event:
            self._meta.events.append({"timestamp": ts, "event": event})
            self._write_metadata()
        return True

    def log_event(self, message: str) -> None:
        if not self._meta:
            return
        ts = datetime.now(timezone.utc).isoformat()
        self._meta.events.append({"timestamp": ts, "event": message})
        self._write_metadata()

    def close(self, final_state: str = "STOPPED") -> None:
        """Flush and close the active session CSV and update JSON summary."""
        if not self.active or self._meta is None:
            return
        self._meta.ended_at_utc = datetime.now(timezone.utc).isoformat()
        self._meta.final_state = final_state
        self._meta.sample_count = self._row_count
        self._meta.avg_current_ua = (
            self._sum_current_ua / self._row_count if self._row_count > 0 else 0.0
        )
        self._meta.peak_current_ua = self._peak_current_ua
        self._meta.total_consumed_capacity_mah = self._last_consumed_mah
        self._write_metadata()

        try:
            self._csv_file.flush()
            self._csv_file.close()
        except OSError as exc:
            logger.warning("Error closing session CSV: %s", exc)
        finally:
            self._csv_file = None
            self._csv_writer = None

        logger.info(
            "Closed session %s (state=%s, rows=%d)",
            self._meta.session_id,
            final_state,
            self._row_count,
        )

    def _write_metadata(self) -> None:
        if self._meta is None or self._meta_path is None:
            return
        self._meta_path.write_text(json.dumps(asdict(self._meta), indent=2), encoding="utf-8")

    def export_csv(self, destination: Path | str) -> Path:
        """Copy active session CSV to a user-chosen path."""
        if self._csv_path is None or not self._csv_path.exists():
            raise FileNotFoundError("No session measurement CSV is available to export.")
        dest = Path(destination)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self._csv_file is not None:
            self._csv_file.flush()
        dest.write_bytes(self._csv_path.read_bytes())
        return dest

    def export_json(self, destination: Path | str) -> Path:
        """Export full session metadata + measurements as a single JSON file."""
        if self._meta is None or self._csv_path is None or not self._csv_path.exists():
            raise FileNotFoundError("No session data is available to export.")
        if self._csv_file is not None:
            self._csv_file.flush()
        rows: list[dict[str, str]] = []
        with open(self._csv_path, "r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                rows.append(row)
        payload = {
            "metadata": asdict(self._meta),
            "measurements": rows,
        }
        dest = Path(destination)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        return dest
