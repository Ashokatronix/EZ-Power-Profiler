"""Application constants, hardware limits, and persistent user settings."""

from __future__ import annotations

import json
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

APP_NAME = "Coin Cell Battery Simulator"
APP_VERSION = "1.0.0"

# Nordic PPK2 hardware specifications (Source Meter output range)
PPK2_MIN_VOLTAGE_MV = 800
PPK2_MAX_VOLTAGE_MV = 5000

# Conservative default DUT limits for typical 3V coin-cell IoT/BLE products
DEFAULT_DUT_MIN_VOLTAGE_MV = 1800
DEFAULT_DUT_MAX_VOLTAGE_MV = 3600

# Timing defaults
DEFAULT_UPDATE_INTERVAL_MS = 500
DEFAULT_LOGGING_INTERVAL_MS = 250
DEFAULT_PLOT_REFRESH_MS = 100
DEFAULT_STEP_MV = 50
MAX_GUI_PLOT_POINTS = 5000


def _resolve_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def _resolve_resource_root() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS)  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent


PROJECT_ROOT = _resolve_root()
RESOURCE_ROOT = _resolve_resource_root()
PROFILES_DIR = RESOURCE_ROOT / "profiles"
USER_DATA_DIR = PROJECT_ROOT / "data"
USER_PROFILES_DIR = USER_DATA_DIR / "user_profiles"
SESSIONS_DIR = USER_DATA_DIR / "sessions"
LOGS_DIR = USER_DATA_DIR / "logs"
CONFIG_FILE = USER_DATA_DIR / "settings.json"


@dataclass
class AppSettings:
    """User-configurable persistent settings."""

    theme: str = "dark"
    dut_min_voltage_mv: int = DEFAULT_DUT_MIN_VOLTAGE_MV
    dut_max_voltage_mv: int = DEFAULT_DUT_MAX_VOLTAGE_MV
    update_interval_ms: int = DEFAULT_UPDATE_INTERVAL_MS
    logging_interval_ms: int = DEFAULT_LOGGING_INTERVAL_MS
    manual_step_mv: int = DEFAULT_STEP_MV
    default_manual_voltage_mv: int = 3300
    last_serial_port: str = ""
    allow_extrapolation: bool = False
    use_mock_mode: bool = False
    disable_dut_on_stop: bool = True

    def validate(self) -> "AppSettings":
        """Clamp non-voltage UI settings and validate voltage limits safely."""
        if self.theme not in ("dark", "light"):
            self.theme = "dark"
        if not (PPK2_MIN_VOLTAGE_MV <= self.dut_min_voltage_mv <= PPK2_MAX_VOLTAGE_MV):
            self.dut_min_voltage_mv = DEFAULT_DUT_MIN_VOLTAGE_MV
        if not (PPK2_MIN_VOLTAGE_MV <= self.dut_max_voltage_mv <= PPK2_MAX_VOLTAGE_MV):
            self.dut_max_voltage_mv = DEFAULT_DUT_MAX_VOLTAGE_MV
        if self.dut_min_voltage_mv >= self.dut_max_voltage_mv:
            self.dut_min_voltage_mv = DEFAULT_DUT_MIN_VOLTAGE_MV
            self.dut_max_voltage_mv = DEFAULT_DUT_MAX_VOLTAGE_MV
        self.update_interval_ms = max(100, min(60000, int(self.update_interval_ms)))
        self.logging_interval_ms = max(50, min(60000, int(self.logging_interval_ms)))
        self.manual_step_mv = max(1, min(1000, int(self.manual_step_mv)))
        self.default_manual_voltage_mv = max(
            self.dut_min_voltage_mv,
            min(self.dut_max_voltage_mv, int(self.default_manual_voltage_mv)),
        )
        return self


def ensure_data_dirs() -> None:
    """Create runtime data directories if they do not exist."""
    for directory in (USER_DATA_DIR, USER_PROFILES_DIR, SESSIONS_DIR, LOGS_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def load_settings(path: Path | None = None) -> AppSettings:
    """Load persisted settings from JSON, falling back to safe defaults."""
    target = path or CONFIG_FILE
    if not target.exists():
        return AppSettings()
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return AppSettings()
        known = {k: v for k, v in raw.items() if k in AppSettings.__dataclass_fields__}
        return AppSettings(**known).validate()
    except (OSError, ValueError, TypeError):
        return AppSettings()


def save_settings(settings: AppSettings, path: Path | None = None) -> None:
    """Persist settings safely to JSON."""
    target = path or CONFIG_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(asdict(settings.validate()), indent=2), encoding="utf-8")
