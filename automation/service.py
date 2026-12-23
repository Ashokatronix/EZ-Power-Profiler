"""Pure-Python headless automation service shared by cli.py and mcp_server.py.

IMPORTANT:
- Zero PySide6 / Qt imports allowed in this module.
- Reuses existing hardware, simulation, battery, and storage backend modules directly.
- Preserves all hardware safety interlocks (real hardware by default, DUT OFF on
  connect/error/cancel/exit, strict VoltageLimits with zero silent clamping,
  Ampere mode rejects power_on=True, exclusive serial lock).
"""

from __future__ import annotations

import csv
import json
import logging
import math
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import numpy as np

from battery.database import BatteryDatabase
from battery.models import BatteryEntry, DischargeProfile
from battery.profile_manager import ProfileManager, ProfileValidationError
from config.settings import (
    APP_VERSION,
    PPK2_MAX_VOLTAGE_MV,
    PPK2_MIN_VOLTAGE_MV,
    AppSettings,
    load_settings,
)
from hardware.base import (
    HardwareDisconnectedError,
    HardwareError,
    MeasurementBatch,
    PowerSupplyController,
    VoltageLimits,
    VoltageValidationError,
)
from hardware.mock_controller import MockPPK2Controller
from hardware.ppk2_controller import PPK2Controller
from simulation.battery_models import estimate_battery_life
from simulation.engine import SimulationEngine
from simulation.models import SimulationConfig, SimulationMode
from simulation.state_machine import SimulationState
from storage.session_logger import SessionLogger, SessionMetadata
from storage.session_store import SessionStore

logger = logging.getLogger(__name__)

# Process-wide exclusive lock guarding physical serial / active capture sessions.
_HARDWARE_LOCK = threading.Lock()

# Memory safety caps for long multi-minute captures (e.g. 300 s @ 100 kS/s = 30M samples).
_EXACT_P95_SAMPLE_LIMIT = 2_000_000
_RESERVOIR_MAX_SAMPLES = 250_000
_NPZ_MAX_SAMPLES = 2_000_000
_DEFAULT_FALLBACK_CAPACITY_MAH = 225.0


# --------------------------------------------------------------------------- Errors

class AutomationError(Exception):
    """Typed automation error mapping cleanly to structured JSON and CLI exit codes."""

    exit_code: int = 1

    def __init__(
        self,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
        exit_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)
        self.details: dict[str, Any] = dict(details) if details else {}
        if exit_code is not None:
            self.exit_code = int(exit_code)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": {
                "code": self.code,
                "message": self.message,
                "details": self.details,
            },
        }


class ValidationAutomationError(AutomationError):
    """Invalid input or safety interlock rejection (CLI exit code 2)."""

    exit_code = 2


class DeviceBusyOrMissingError(AutomationError):
    """Serial port missing, busy, or held by GUI/another process (CLI exit code 3)."""

    exit_code = 3


class RuntimeAutomationError(AutomationError):
    """Unexpected hardware/runtime failure (CLI exit code 1)."""

    exit_code = 1


# --------------------------------------------------------------------------- Helpers

def _ok(**fields: Any) -> dict[str, Any]:
    out: dict[str, Any] = {"ok": True}
    out.update(fields)
    return out


def _classify_connect_error(exc: Exception, port: str) -> AutomationError:
    msg = str(exc)
    low = msg.lower()
    busy_hints = (
        "could not open port",
        "access is denied",
        "permission",
        "resource busy",
        "device or resource busy",
        "no such file",
        "cannot find the file",
        "not found",
        "serialexception",
        "port is already open",
        "filenotfounderror",
    )
    if isinstance(exc, (PermissionError, FileNotFoundError)) or any(h in low for h in busy_hints):
        return DeviceBusyOrMissingError(
            "device_busy_or_missing",
            f"Port '{port}' is missing or busy (close the GUI or other serial tools, or use mock mode): {msg}",
            details={"port": port, "raw_error": msg},
        )
    return RuntimeAutomationError(
        "connect_failed",
        f"Failed to connect to '{port}': {msg}",
        details={"port": port, "raw_error": msg},
    )


def _create_controller(mock: bool) -> PowerSupplyController:
    return MockPPK2Controller() if mock else PPK2Controller()


def _safe_shutdown(controller: PowerSupplyController | None) -> None:
    """Best-effort fail-safe shutdown: DUT OFF -> stop measuring -> disconnect."""
    if controller is None:
        return
    try:
        controller.set_dut_power(False)
    except Exception:
        pass
    try:
        controller.stop_measuring()
    except Exception:
        pass
    try:
        controller.disconnect()
    except Exception:
        pass


def _resolve_limits(
    settings: AppSettings,
    min_mv: int | None = None,
    max_mv: int | None = None,
) -> VoltageLimits:
    lo = int(settings.dut_min_voltage_mv if min_mv is None else min_mv)
    hi = int(settings.dut_max_voltage_mv if max_mv is None else max_mv)
    if lo >= hi:
        raise ValidationAutomationError(
            "invalid_voltage_limits",
            f"Minimum DUT voltage ({lo} mV) must be less than maximum ({hi} mV).",
            details={"dut_min_mv": lo, "dut_max_mv": hi},
        )
    if lo < PPK2_MIN_VOLTAGE_MV or hi > PPK2_MAX_VOLTAGE_MV:
        raise ValidationAutomationError(
            "invalid_voltage_limits",
            f"DUT limits ({lo}–{hi} mV) must lie within PPK2 bounds ({PPK2_MIN_VOLTAGE_MV}–{PPK2_MAX_VOLTAGE_MV} mV).",
            details={
                "dut_min_mv": lo,
                "dut_max_mv": hi,
                "ppk2_min_mv": PPK2_MIN_VOLTAGE_MV,
                "ppk2_max_mv": PPK2_MAX_VOLTAGE_MV,
            },
        )
    return VoltageLimits(dut_min_mv=lo, dut_max_mv=hi)


def _validate_voltage(mv: Any, limits: VoltageLimits) -> int:
    try:
        return limits.validate(mv)
    except VoltageValidationError as exc:
        raise ValidationAutomationError(
            "voltage_out_of_range",
            str(exc),
            details={
                "requested_mv": mv,
                "dut_min_mv": limits.dut_min_mv,
                "dut_max_mv": limits.dut_max_mv,
                "ppk2_min_mv": limits.hw_min_mv,
                "ppk2_max_mv": limits.hw_max_mv,
            },
        ) from exc


def _resolve_battery_entry(
    db: BatteryDatabase,
    battery_spec: str | None,
) -> tuple[Optional[BatteryEntry], Optional[DischargeProfile]]:
    if not battery_spec:
        entry = db.get_entry("Panasonic", "CR2032")
        if entry is None:
            return None, None
        profs = db.get_profiles_for_entry(entry, include_generic=True)
        return entry, (profs[0] if profs else None)

    raw = battery_spec.strip()
    if ":" not in raw:
        raise ValidationAutomationError(
            "invalid_battery_spec",
            f"Battery must be formatted as 'Manufacturer:Model', got '{battery_spec}'.",
            details={"battery": battery_spec},
        )
    mfr_q, model_q = (part.strip() for part in raw.split(":", 1))
    matched_entry: Optional[BatteryEntry] = None
    for mfr in db.get_manufacturers():
        if mfr.lower() == mfr_q.lower():
            for ent in db.get_models(mfr):
                if ent.model.lower() == model_q.lower():
                    matched_entry = ent
                    break
            if matched_entry is not None:
                break
    if matched_entry is None:
        raise ValidationAutomationError(
            "battery_not_found",
            f"Battery '{battery_spec}' not found in catalog. Call profiles list to inspect available options.",
            details={"battery": battery_spec},
        )
    profiles = db.get_profiles_for_entry(matched_entry, include_generic=True)
    return matched_entry, (profiles[0] if profiles else None)


def _downsample_peak_envelope(
    t_arr: np.ndarray,
    y_arr: np.ndarray,
    dig_arr: np.ndarray | None,
    max_points: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    """Chronological peak-preserving min/max envelope downsampling (pure NumPy, no Qt)."""
    n = int(t_arr.size)
    if n <= max_points or max_points < 4:
        return t_arr, y_arr, dig_arr
    buckets = max_points // 2
    step = n // buckets
    if step < 2:
        return t_arr, y_arr, dig_arr
    usable = buckets * step
    t_trim = t_arr[:usable].reshape(buckets, step)
    y_trim = y_arr[:usable].reshape(buckets, step)
    rows = np.arange(buckets)
    if np.all(np.isfinite(y_trim)):
        idx_min = np.argmin(y_trim, axis=1)
        idx_max = np.argmax(y_trim, axis=1)
    else:
        safe_min = np.where(np.isfinite(y_trim), y_trim, np.inf)
        safe_max = np.where(np.isfinite(y_trim), y_trim, -np.inf)
        idx_min = np.argmin(safe_min, axis=1)
        idx_max = np.argmax(safe_max, axis=1)
    min_first = idx_min <= idx_max
    t_out = np.empty(buckets * 2, dtype=np.float64)
    y_out = np.empty(buckets * 2, dtype=np.float64)
    t_min = t_trim[rows, idx_min]
    t_max = t_trim[rows, idx_max]
    v_min = y_trim[rows, idx_min]
    v_max = y_trim[rows, idx_max]
    t_out[0::2] = np.where(min_first, t_min, t_max)
    t_out[1::2] = np.where(min_first, t_max, t_min)
    y_out[0::2] = np.where(min_first, v_min, v_max)
    y_out[1::2] = np.where(min_first, v_max, v_min)
    d_out: np.ndarray | None = None
    if dig_arr is not None and dig_arr.size >= usable:
        d_trim = dig_arr[:usable].reshape(buckets, step)
        d_out = np.repeat(np.bitwise_or.reduce(d_trim, axis=1), 2)
    return t_out, y_out, d_out


def _extract_batch_arrays(batch: MeasurementBatch) -> tuple[np.ndarray, np.ndarray]:
    if batch.samples_ua_np is not None:
        i_arr = np.asarray(batch.samples_ua_np, dtype=np.float64)
    elif batch.samples_ua:
        i_arr = np.asarray(batch.samples_ua, dtype=np.float64)
    else:
        i_arr = np.array([float(batch.mean_current_ua)], dtype=np.float64)

    if batch.digital_samples_np is not None and int(np.asarray(batch.digital_samples_np).size) == i_arr.size:
        d_arr = np.asarray(batch.digital_samples_np, dtype=np.uint8)
    elif len(batch.digital_samples) == i_arr.size:
        d_arr = np.asarray(batch.digital_samples, dtype=np.uint8)
    else:
        mask = 0
        if batch.digital_samples_np is not None and int(np.asarray(batch.digital_samples_np).size):
            mask = int(np.bitwise_or.reduce(np.asarray(batch.digital_samples_np, dtype=np.uint8)))
        elif batch.digital_samples:
            for b in batch.digital_samples:
                mask |= int(b)
        d_arr = np.full(i_arr.size, mask & 0xFF, dtype=np.uint8)
    return i_arr, d_arr


def _acquire_hardware_lock() -> None:
    if not _HARDWARE_LOCK.acquire(blocking=False):
        raise DeviceBusyOrMissingError(
            "device_busy_or_missing",
            "Another hardware capture or simulation is currently active in this process.",
            details={"reason": "hardware_lock_held"},
        )


def _compute_est_life_days(capacity_mah: float | None, avg_ua: float) -> float | None:
    if capacity_mah is None or capacity_mah <= 0.0 or avg_ua <= 0.0:
        return None
    est = estimate_battery_life(capacity_mah, avg_ua)
    return round(est.days, 4) if est.days is not None else None


# --------------------------------------------------------------------------- Public API

def list_ports(mock: bool = False) -> dict[str, Any]:
    """List available serial ports (real OS scan by default; synthetic port if mock=True)."""
    ctrl = _create_controller(mock=bool(mock))
    ports = ctrl.list_serial_ports()
    return _ok(
        is_simulated=bool(mock),
        backend=ctrl.backend_name,
        ports=[
            {
                "port": p.port,
                "description": p.description,
                "hwid": p.hwid,
                "is_ppk2": bool(p.is_ppk2),
                "display_label": p.display_label(),
            }
            for p in ports
        ],
    )


def get_status() -> dict[str, Any]:
    """Return app version, active settings/limits, profile counts, and latest session (no hardware lock)."""
    settings = load_settings()
    db = BatteryDatabase()
    store = SessionStore()
    sessions = store.list_sessions()
    latest = sessions[0] if sessions else None
    latest_info: dict[str, Any] | None = None
    if latest is not None:
        m = latest.metadata
        latest_info = {
            "session_id": m.session_id,
            "created_at_utc": m.created_at_utc,
            "final_state": m.final_state,
            "manufacturer": m.manufacturer,
            "battery_model": m.battery_model,
            "simulation_mode": m.simulation_mode,
            "sample_count": m.sample_count,
            "avg_current_ua": m.avg_current_ua,
            "peak_current_ua": m.peak_current_ua,
            "total_consumed_capacity_mah": m.total_consumed_capacity_mah,
        }
    return _ok(
        app_version=APP_VERSION,
        settings={
            "theme": settings.theme,
            "dut_min_voltage_mv": settings.dut_min_voltage_mv,
            "dut_max_voltage_mv": settings.dut_max_voltage_mv,
            "ppk2_min_voltage_mv": PPK2_MIN_VOLTAGE_MV,
            "ppk2_max_voltage_mv": PPK2_MAX_VOLTAGE_MV,
            "default_manual_voltage_mv": settings.default_manual_voltage_mv,
            "last_serial_port": settings.last_serial_port,
            "disable_dut_on_stop": settings.disable_dut_on_stop,
        },
        battery_catalog={
            "manufacturer_count": len(db.get_manufacturers()),
            "profile_count": len(db.get_all_profiles()),
            "generic_profile_count": len(db.get_generic_profiles()),
        },
        session_count=len(sessions),
        latest_session=latest_info,
        hardware_busy=_HARDWARE_LOCK.locked(),
    )


def check_voltage(
    mv: int,
    min_mv: int | None = None,
    max_mv: int | None = None,
) -> dict[str, Any]:
    """Validate a voltage setpoint against PPK2 bounds and DUT limits without connecting."""
    settings = load_settings()
    limits = _resolve_limits(settings, min_mv=min_mv, max_mv=max_mv)
    validated = _validate_voltage(mv, limits)
    return _ok(
        valid=True,
        voltage_mv=validated,
        voltage_v=round(validated / 1000.0, 4),
        dut_min_mv=limits.dut_min_mv,
        dut_max_mv=limits.dut_max_mv,
        ppk2_min_mv=limits.hw_min_mv,
        ppk2_max_mv=limits.hw_max_mv,
    )


def list_profiles() -> dict[str, Any]:
    """List bundled/user battery entries and discharge profiles."""
    db = BatteryDatabase()
    entries = []
    for mfr in db.get_manufacturers():
        for ent in db.get_models(mfr):
            entries.append(
                {
                    "id": f"{ent.manufacturer}:{ent.model}",
                    "manufacturer": ent.manufacturer,
                    "model": ent.model,
                    "nominal_voltage_v": ent.nominal_voltage_v,
                    "rated_capacity_mah": ent.rated_capacity_mah,
                    "cutoff_voltage_v": ent.cutoff_voltage_v,
                    "verification_status": ent.verification_status.value,
                    "profile_count": len(ent.profiles),
                }
            )
    profiles = [
        {
            "profile_id": p.profile_id,
            "name": p.name,
            "manufacturer": p.manufacturer,
            "battery_model": p.battery_model,
            "axis_type": p.axis_type.value,
            "verification_status": p.verification_status.value,
            "is_generic": bool(p.is_generic),
            "point_count": len(p.raw_points),
            "source_file": p.source_file,
        }
        for p in db.get_all_profiles()
    ]
    return _ok(
        batteries=entries,
        profiles=profiles,
        battery_count=len(entries),
        profile_count=len(profiles),
    )


def validate_profile(path: str) -> dict[str, Any]:
    """Validate a CSV or JSON battery discharge curve file."""
    target = Path(path)
    if not target.exists():
        raise ValidationAutomationError(
            "profile_file_not_found",
            f"Profile file not found: {path}",
            details={"path": str(path)},
        )
    try:
        profile = ProfileManager.load_profile(target)
        curve = ProfileManager.normalize(profile)
    except (ProfileValidationError, ValueError, OSError) as exc:
        raise ValidationAutomationError(
            "invalid_profile",
            str(exc),
            details={"path": str(path)},
        ) from exc
    return _ok(
        valid=True,
        path=str(target.resolve()),
        profile_id=profile.profile_id,
        name=profile.name,
        manufacturer=profile.manufacturer,
        battery_model=profile.battery_model,
        axis_type=profile.axis_type.value,
        verification_status=profile.verification_status.value,
        point_count=len(profile.raw_points),
        min_voltage_v=round(curve.min_voltage_v, 4),
        max_voltage_v=round(curve.max_voltage_v, 4),
        x_min=curve.x_min,
        x_max=curve.x_max,
        raw_x_unit=curve.raw_x_unit,
    )


def list_sessions(limit: int = 20) -> dict[str, Any]:
    """Return metadata for the most recent saved sessions."""
    if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
        raise ValidationAutomationError(
            "invalid_limit",
            f"limit must be a positive integer, got {limit!r}.",
            details={"limit": limit},
        )
    store = SessionStore()
    all_sessions = store.list_sessions()
    items = []
    for s in all_sessions[:limit]:
        m = s.metadata
        items.append(
            {
                "session_id": m.session_id,
                "created_at_utc": m.created_at_utc,
                "ended_at_utc": m.ended_at_utc,
                "final_state": m.final_state,
                "manufacturer": m.manufacturer,
                "battery_model": m.battery_model,
                "simulation_mode": m.simulation_mode,
                "is_mock_hardware": bool(m.is_mock_hardware),
                "sample_count": m.sample_count,
                "avg_current_ua": m.avg_current_ua,
                "peak_current_ua": m.peak_current_ua,
                "total_consumed_capacity_mah": m.total_consumed_capacity_mah,
                "session_dir": str(s.session_dir),
                "csv_path": str(s.csv_path),
            }
        )
    return _ok(sessions=items, total_count=len(all_sessions), returned_count=len(items))


def get_session_stats(
    session_id: str,
    t_start_s: float | None = None,
    t_end_s: float | None = None,
) -> dict[str, Any]:
    """Compute full-run or time-sliced statistics from a saved session CSV on disk."""
    if not session_id or "/" in session_id or "\\" in session_id or ".." in session_id:
        raise ValidationAutomationError(
            "invalid_session_id",
            f"Invalid session_id: '{session_id}'.",
            details={"session_id": session_id},
        )
    if t_start_s is not None and not math.isfinite(float(t_start_s)):
        raise ValidationAutomationError("invalid_slice_bounds", "t_start_s must be finite.")
    if t_end_s is not None and not math.isfinite(float(t_end_s)):
        raise ValidationAutomationError("invalid_slice_bounds", "t_end_s must be finite.")
    if t_start_s is not None and t_end_s is not None and float(t_start_s) >= float(t_end_s):
        raise ValidationAutomationError(
            "invalid_slice_bounds",
            f"t_start_s ({t_start_s}) must be strictly less than t_end_s ({t_end_s}).",
            details={"t_start_s": t_start_s, "t_end_s": t_end_s},
        )

    store = SessionStore()
    matched = None
    for s in store.list_sessions():
        if s.metadata.session_id == session_id:
            matched = s
            break
    if matched is None:
        raise ValidationAutomationError(
            "session_not_found",
            f"Session '{session_id}' not found.",
            details={"session_id": session_id},
        )

    df = matched.load_dataframe()
    if df.empty or "measured_current_ua" not in df.columns:
        raise RuntimeAutomationError(
            "session_empty",
            f"Session '{session_id}' has no measurement rows.",
            details={"session_id": session_id},
        )

    t_col = "elapsed_simulation_s" if "elapsed_simulation_s" in df.columns else "wall_clock_s"
    t_arr = df[t_col].to_numpy(dtype=np.float64)
    i_arr = df["measured_current_ua"].to_numpy(dtype=np.float64)
    if "voltage_setpoint_mv" in df.columns:
        v_mv = df["voltage_setpoint_mv"].to_numpy(dtype=np.float64)
    else:
        v_mv = np.full(i_arr.size, 3000.0, dtype=np.float64)

    mask = np.isfinite(t_arr) & np.isfinite(i_arr)
    if t_start_s is not None:
        mask &= t_arr >= float(t_start_s)
    if t_end_s is not None:
        mask &= t_arr <= float(t_end_s)

    t_s = t_arr[mask]
    i_s = i_arr[mask]
    v_s = v_mv[mask]
    if t_s.size == 0:
        raise ValidationAutomationError(
            "empty_slice",
            f"No rows in session '{session_id}' fall within requested window.",
            details={"session_id": session_id, "t_start_s": t_start_s, "t_end_s": t_end_s},
        )

    duration_s = float(max(0.0, t_s[-1] - t_s[0])) if t_s.size >= 2 else 0.0
    if t_s.size >= 2 and duration_s > 0.0:
        charge_uah = float(np.trapezoid(np.maximum(0.0, i_s), t_s / 3600.0))
        v_clean_v = np.where(np.isfinite(v_s), v_s / 1000.0, 3.0)
        energy_uwh = float(np.trapezoid(np.maximum(0.0, i_s) * v_clean_v, t_s / 3600.0))
    else:
        charge_uah = 0.0
        energy_uwh = 0.0

    return _ok(
        session_id=session_id,
        time_column=t_col,
        t_start_s=float(t_s[0]),
        t_end_s=float(t_s[-1]),
        row_count=int(t_s.size),
        duration_s=round(duration_s, 6),
        avg_ua=round(float(np.mean(i_s)), 4),
        max_ua=round(float(np.max(i_s)), 4),
        min_ua=round(float(np.min(i_s)), 4),
        p95_ua=round(float(np.percentile(i_s, 95)), 4),
        charge_uah=round(charge_uah, 6),
        energy_uwh=round(energy_uwh, 6),
        is_mock_hardware=bool(matched.metadata.is_mock_hardware),
    )


def run_capture(
    *,
    port: str | None = None,
    mock: bool = False,
    duration_s: float,
    voltage_mv: int | None = None,
    mode: str = "source",
    power_on: bool = False,
    pretrigger_s: float = 1.0,
    battery: str | None = None,
    capacity_mah: float | None = None,
    out_csv: str | None = None,
    out_summary: str | None = None,
    raw_npz: str | None = None,
    max_waveform_points: int = 0,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Run a headless PPK2/mock current capture with strict safety interlocks.

    Semantics:
    - `pretrigger_s` is a settling/warmup discard window executed AFTER power-on
      (if enabled) and BEFORE the `duration_s` measurement window begins, so
      inrush does not skew steady-state statistics.
    - DUT power is always disabled and serial closed in `finally`.
    """
    settings = load_settings()
    mode_norm = str(mode).strip().lower()
    if mode_norm not in ("source", "ampere"):
        raise ValidationAutomationError(
            "invalid_mode",
            f"mode must be 'source' or 'ampere', got '{mode}'.",
            details={"mode": mode},
        )
    if mode_norm == "ampere" and bool(power_on):
        raise ValidationAutomationError(
            "invalid_power_mode_combination",
            "Ampere Meter mode cannot enable DUT power output (dut_power_on must remain False).",
            details={"mode": mode_norm, "power_on": True},
        )
    if not isinstance(duration_s, (int, float)) or isinstance(duration_s, bool) or not math.isfinite(duration_s) or duration_s <= 0.0:
        raise ValidationAutomationError(
            "invalid_duration",
            f"duration_s must be a positive finite number, got {duration_s!r}.",
            details={"duration_s": duration_s},
        )
    if not isinstance(pretrigger_s, (int, float)) or isinstance(pretrigger_s, bool) or not math.isfinite(pretrigger_s) or pretrigger_s < 0.0:
        raise ValidationAutomationError(
            "invalid_pretrigger",
            f"pretrigger_s must be >= 0 and finite, got {pretrigger_s!r}.",
            details={"pretrigger_s": pretrigger_s},
        )
    if not isinstance(max_waveform_points, int) or isinstance(max_waveform_points, bool) or max_waveform_points < 0:
        raise ValidationAutomationError(
            "invalid_waveform_points",
            f"max_waveform_points must be an integer >= 0, got {max_waveform_points!r}.",
            details={"max_waveform_points": max_waveform_points},
        )
    if not mock and not port:
        raise ValidationAutomationError(
            "missing_port",
            "Specify --port <COMx> for real PPK2 hardware, or pass --mock for synthetic testing.",
        )

    limits = _resolve_limits(settings)
    target_mv: int | None = None
    if mode_norm == "source":
        req_mv = settings.default_manual_voltage_mv if voltage_mv is None else voltage_mv
        target_mv = _validate_voltage(req_mv, limits)
    elif voltage_mv is not None:
        # Validate even if unused so unsafe values are never silently ignored
        _validate_voltage(voltage_mv, limits)

    # Resolve battery capacity for est_life_days calculation
    est_cap_mah: float | None = None
    if capacity_mah is not None:
        if not math.isfinite(capacity_mah) or capacity_mah <= 0.0:
            raise ValidationAutomationError(
                "invalid_capacity",
                f"capacity_mah must be > 0, got {capacity_mah!r}.",
                details={"capacity_mah": capacity_mah},
            )
        est_cap_mah = float(capacity_mah)
    else:
        db = BatteryDatabase()
        entry, _ = _resolve_battery_entry(db, battery)
        est_cap_mah = entry.rated_capacity_mah if entry is not None else _DEFAULT_FALLBACK_CAPACITY_MAH

    cancel = cancel_event or threading.Event()
    port_name = "MOCK://PPK2-SIM" if mock else str(port)
    _acquire_hardware_lock()
    ctrl: PowerSupplyController | None = None
    csv_fh = None
    try:
        ctrl = _create_controller(mock=bool(mock))
        try:
            ctrl.connect(port_name, limits)
        except Exception as exc:
            raise _classify_connect_error(exc, port_name) from exc

        if mode_norm == "source":
            ctrl.use_source_meter()
            assert target_mv is not None
            ctrl.set_source_voltage(target_mv)
            if power_on:
                ctrl.set_dut_power(True)
        else:
            ctrl.use_ampere_meter()
            # Double-guarantee DUT power stays OFF in Ampere mode
            ctrl.set_dut_power(False)

        ctrl.start_measuring()

        # Phase A: pretrigger_s settling/warmup discard window (drain batches so USB RX stays clear)
        warmup_end = time.monotonic() + float(pretrigger_s)
        while pretrigger_s > 0.0 and time.monotonic() < warmup_end:
            if cancel.is_set():
                raise RuntimeAutomationError("cancelled", "Capture cancelled during pre-trigger settling.")
            ctrl.read_measurements()
            time.sleep(0.005)

        # Open streaming CSV writer if requested
        output_files: dict[str, str] = {}
        csv_writer = None
        if out_csv:
            csv_path = Path(out_csv)
            csv_path.parent.mkdir(parents=True, exist_ok=True)
            csv_fh = open(csv_path, "w", newline="", encoding="utf-8")
            csv_writer = csv.writer(csv_fh)
            csv_writer.writerow(["t_s", "current_ua", "digital_mask", "voltage_mv", "dut_power_on"])
            output_files["csv"] = str(csv_path.resolve())

        # Phase B: active measurement window
        measure_start_mono = time.monotonic()
        measure_end_mono = measure_start_mono + float(duration_s)

        total_count = 0
        sum_ua = 0.0
        min_ua = math.inf
        max_ua = -math.inf
        dig_activity_mask = 0
        charge_uAs = 0.0  # µA * s -> /3600 = µAh
        last_rate_hz = 0.0
        origin_sample_idx: int | None = None
        captured_elapsed_s = 0.0
        v_set_for_energy = (target_mv / 1000.0) if target_mv is not None else 3.0

        # Bounded buffers for p95, optional waveform envelope, and optional NPZ
        p95_chunks: list[np.ndarray] = []
        p95_stored = 0
        reservoir = np.empty(_RESERVOIR_MAX_SAMPLES, dtype=np.float64) if duration_s > 15.0 else None
        rng = np.random.default_rng(0)

        wf_t_chunks: list[np.ndarray] = []
        wf_i_chunks: list[np.ndarray] = []
        wf_d_chunks: list[np.ndarray] = []
        wf_target_per_batch = 16

        npz_t_chunks: list[np.ndarray] = []
        npz_i_chunks: list[np.ndarray] = []
        npz_d_chunks: list[np.ndarray] = []
        npz_stored = 0

        cancelled = False
        while True:
            if cancel.is_set():
                cancelled = True
                break
            now = time.monotonic()
            if now >= measure_end_mono:
                break
            batch = ctrl.read_measurements()
            if batch is None:
                time.sleep(0.004)
                continue

            i_arr, d_arr = _extract_batch_arrays(batch)
            if i_arr.size == 0:
                continue

            if batch.sample_rate_hz > 0:
                last_rate_hz = float(batch.sample_rate_hz)

            if batch.sample_start_index is not None and last_rate_hz > 0.0:
                if origin_sample_idx is None:
                    origin_sample_idx = batch.sample_start_index
                t0 = max(0.0, (batch.sample_start_index - origin_sample_idx) / last_rate_hz)
                dt_batch = i_arr.size / last_rate_hz
                t1 = t0 + dt_batch
            else:
                t1 = max(captured_elapsed_s, now - measure_start_mono)
                dt_batch = max(1e-6, t1 - captured_elapsed_s)
                t0 = max(0.0, t1 - dt_batch)
            captured_elapsed_s = max(captured_elapsed_s, t1)

            finite_mask = np.isfinite(i_arr)
            if not np.any(finite_mask):
                continue
            i_fin = i_arr if np.all(finite_mask) else i_arr[finite_mask]
            n_b = int(i_fin.size)
            total_count += n_b
            sum_ua += float(np.sum(i_fin))
            b_min = float(np.min(i_fin))
            b_max = float(np.max(i_fin))
            if b_min < min_ua:
                min_ua = b_min
            if b_max > max_ua:
                max_ua = b_max
            if d_arr.size:
                dig_activity_mask |= int(np.bitwise_or.reduce(d_arr))

            # Integrate charge in µA·s (clamped non-negative)
            dt_per_sample = dt_batch / max(1, i_arr.size)
            charge_uAs += float(np.sum(np.maximum(0.0, i_fin))) * dt_per_sample

            # p95 tracking (exact up to 2M samples; deterministic reservoir fallback for huge runs)
            if p95_stored + n_b <= _EXACT_P95_SAMPLE_LIMIT:
                p95_chunks.append(i_fin.copy())
                p95_stored += n_b
            elif reservoir is not None:
                take = min(n_b, max(1, _RESERVOIR_MAX_SAMPLES // 200))
                pick_idx = rng.integers(0, n_b, size=take)
                dst_idx = rng.integers(0, _RESERVOIR_MAX_SAMPLES, size=take)
                reservoir[dst_idx] = i_fin[pick_idx]

            t_arr_batch = np.linspace(t0, t1, i_arr.size, dtype=np.float64)

            if csv_writer is not None:
                # Write concise batch-level envelope or full samples if small capture
                if i_arr.size <= 200 and duration_s <= 2.0:
                    rows = zip(
                        np.round(t_arr_batch, 6).tolist(),
                        np.round(i_arr, 3).tolist(),
                        d_arr.tolist(),
                    )
                    v_str = "" if target_mv is None else target_mv
                    p_str = "true" if batch.dut_power_on else "false"
                    csv_writer.writerows([(ts, iv, dv, v_str, p_str) for ts, iv, dv in rows])
                else:
                    env_t, env_i, env_d = _downsample_peak_envelope(t_arr_batch, i_arr, d_arr, 40)
                    ed_list = env_d.tolist() if env_d is not None else [0] * int(env_t.size)
                    v_str = "" if target_mv is None else target_mv
                    p_str = "true" if batch.dut_power_on else "false"
                    csv_writer.writerows(
                        [
                            (round(ts, 6), round(iv, 3), dv, v_str, p_str)
                            for ts, iv, dv in zip(env_t.tolist(), env_i.tolist(), ed_list)
                        ]
                    )

            if max_waveform_points > 0:
                wt, wi, wd = _downsample_peak_envelope(t_arr_batch, i_arr, d_arr, wf_target_per_batch)
                wf_t_chunks.append(wt)
                wf_i_chunks.append(wi)
                wf_d_chunks.append(wd if wd is not None else np.zeros(wt.size, dtype=np.uint8))

            if raw_npz and npz_stored < _NPZ_MAX_SAMPLES:
                room = _NPZ_MAX_SAMPLES - npz_stored
                if i_arr.size <= room:
                    npz_t_chunks.append(t_arr_batch)
                    npz_i_chunks.append(i_arr.copy())
                    npz_d_chunks.append(d_arr.copy())
                    npz_stored += i_arr.size
                else:
                    npz_t_chunks.append(t_arr_batch[:room])
                    npz_i_chunks.append(i_arr[:room].copy())
                    npz_d_chunks.append(d_arr[:room].copy())
                    npz_stored += room

        if cancelled:
            raise RuntimeAutomationError("cancelled", "Capture cancelled by signal or client disconnect.")

        if total_count == 0:
            raise RuntimeAutomationError(
                "no_samples_received",
                f"No measurement samples received from '{port_name}' during {duration_s:.2f}s window.",
                details={"port": port_name, "duration_s": duration_s},
            )

        avg_ua = sum_ua / total_count
        if p95_chunks:
            all_p95 = np.concatenate(p95_chunks)
            p95_ua = float(np.percentile(all_p95, 95))
            p95_method = "exact"
        elif reservoir is not None:
            p95_ua = float(np.percentile(reservoir, 95))
            p95_method = "reservoir_estimate"
        else:
            p95_ua = avg_ua
            p95_method = "mean_fallback"

        actual_duration_s = max(captured_elapsed_s, float(duration_s)) if origin_sample_idx is None else max(captured_elapsed_s, 1e-6)
        charge_uah = charge_uAs / 3600.0
        energy_uwh = charge_uah * v_set_for_energy
        est_life_days = _compute_est_life_days(est_cap_mah, avg_ua)

        if raw_npz and npz_t_chunks:
            npz_path = Path(raw_npz)
            npz_path.parent.mkdir(parents=True, exist_ok=True)
            np.savez_compressed(
                npz_path,
                t_s=np.concatenate(npz_t_chunks),
                i_ua=np.concatenate(npz_i_chunks),
                dig=np.concatenate(npz_d_chunks),
            )
            output_files["raw_npz"] = str(npz_path.resolve())

        result: dict[str, Any] = _ok(
            port=port_name,
            mode=mode_norm,
            voltage_mv=target_mv,
            power_on=bool(power_on and mode_norm == "source"),
            is_simulated=bool(mock),
            duration_s=round(actual_duration_s, 6),
            requested_duration_s=float(duration_s),
            pretrigger_s=float(pretrigger_s),
            sample_count=int(total_count),
            sample_rate_hz=round(last_rate_hz, 2),
            avg_ua=round(avg_ua, 4),
            max_ua=round(max_ua, 4),
            min_ua=round(min_ua, 4),
            p95_ua=round(p95_ua, 4),
            p95_method=p95_method,
            charge_uah=round(charge_uah, 6),
            energy_uwh=round(energy_uwh, 6),
            est_life_days=est_life_days,
            capacity_mah_used=est_cap_mah,
            digital_activity_mask=int(dig_activity_mask),
            output_files=output_files,
        )

        if max_waveform_points > 0 and wf_t_chunks:
            wt_all = np.concatenate(wf_t_chunks)
            wi_all = np.concatenate(wf_i_chunks)
            wd_all = np.concatenate(wf_d_chunks)
            wt_out, wi_out, wd_out = _downsample_peak_envelope(wt_all, wi_all, wd_all, max_waveform_points)
            result["waveform"] = {
                "t_s": np.round(wt_out, 6).tolist(),
                "i_ua": np.round(wi_out, 3).tolist(),
                "dig": wd_out.tolist() if wd_out is not None else [],
            }

        if out_summary:
            sum_path = Path(out_summary)
            sum_path.parent.mkdir(parents=True, exist_ok=True)
            result["output_files"]["summary"] = str(sum_path.resolve())
            sum_path.write_text(json.dumps(result, indent=2), encoding="utf-8")

        return result
    except AutomationError:
        raise
    except HardwareDisconnectedError as exc:
        raise DeviceBusyOrMissingError(
            "device_disconnected",
            f"Hardware disconnected during capture: {exc}",
            details={"port": port_name},
        ) from exc
    except HardwareError as exc:
        raise RuntimeAutomationError("hardware_error", str(exc), details={"port": port_name}) from exc
    finally:
        if csv_fh is not None:
            try:
                csv_fh.close()
            except Exception:
                pass
        _safe_shutdown(ctrl)
        _HARDWARE_LOCK.release()


def run_simulation(
    *,
    mode: str,
    battery: str,
    duration_s: float | None = None,
    max_duration_s: float | None = None,
    initial_soc_pct: float = 100.0,
    effective_capacity_mah: float | None = None,
    port: str | None = None,
    mock: bool = False,
    power_on: bool = False,
    out_dir: str | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    """Run a headless automated battery discharge simulation with strict safety interlocks."""
    mode_norm = str(mode).strip().lower()
    if mode_norm == "time":
        sim_mode = SimulationMode.TIME_BASED
    elif mode_norm == "capacity":
        sim_mode = SimulationMode.CAPACITY_BASED
    else:
        raise ValidationAutomationError(
            "invalid_mode",
            f"Simulation mode must be 'time' or 'capacity', got '{mode}'.",
            details={"mode": mode},
        )
    if sim_mode == SimulationMode.TIME_BASED:
        if duration_s is None or not math.isfinite(duration_s) or duration_s <= 0.0:
            raise ValidationAutomationError(
                "invalid_duration",
                "time mode requires duration_s > 0.",
                details={"duration_s": duration_s},
            )
    if max_duration_s is not None and (not math.isfinite(max_duration_s) or max_duration_s <= 0.0):
        raise ValidationAutomationError(
            "invalid_max_duration",
            f"max_duration_s must be > 0, got {max_duration_s!r}.",
            details={"max_duration_s": max_duration_s},
        )
    if not (0.0 < float(initial_soc_pct) <= 100.0):
        raise ValidationAutomationError(
            "invalid_soc",
            f"initial_soc_pct must be in (0, 100], got {initial_soc_pct!r}.",
            details={"initial_soc_pct": initial_soc_pct},
        )
    if not mock and not port:
        raise ValidationAutomationError(
            "missing_port",
            "Specify --port <COMx> for real PPK2 hardware, or pass --mock for synthetic testing.",
        )

    settings = load_settings()
    limits = _resolve_limits(settings)
    db = BatteryDatabase()
    entry, profile = _resolve_battery_entry(db, battery)
    if entry is None or profile is None:
        raise ValidationAutomationError(
            "profile_unavailable",
            f"No usable discharge profile found for '{battery}'.",
            details={"battery": battery},
        )

    eff_cap = float(effective_capacity_mah) if effective_capacity_mah is not None else float(entry.rated_capacity_mah)
    if eff_cap <= 0.0:
        raise ValidationAutomationError("invalid_capacity", "effective_capacity_mah must be > 0.")

    cfg = SimulationConfig(
        mode=sim_mode,
        duration_seconds=float(duration_s) if duration_s is not None else 3600.0,
        initial_soc_percent=float(initial_soc_pct),
        effective_capacity_mah=eff_cap,
        nominal_capacity_mah=float(entry.rated_capacity_mah),
        cutoff_voltage_v=float(entry.cutoff_voltage_v),
        voltage_update_interval_ms=int(settings.update_interval_ms),
        allow_extrapolation=bool(settings.allow_extrapolation),
        dut_min_voltage_mv=limits.dut_min_mv,
        dut_max_voltage_mv=limits.dut_max_mv,
        disable_dut_on_stop=True,
    )

    engine = SimulationEngine()
    engine.configure(cfg)
    engine.set_profile(profile)

    cancel = cancel_event or threading.Event()
    port_name = "MOCK://PPK2-SIM" if mock else str(port)
    sessions_dir = Path(out_dir) if out_dir else None
    sim_logger = SessionLogger(sessions_dir=sessions_dir, logging_interval_ms=int(settings.logging_interval_ms))

    _acquire_hardware_lock()
    ctrl: PowerSupplyController | None = None
    try:
        ctrl = _create_controller(mock=bool(mock))
        try:
            ctrl.connect(port_name, limits)
        except Exception as exc:
            raise _classify_connect_error(exc, port_name) from exc

        ctrl.use_source_meter()
        engine.set_connected(True, is_mock=bool(mock))

        try:
            initial_mv = engine.start()
        except VoltageValidationError as exc:
            raise ValidationAutomationError("voltage_out_of_range", str(exc)) from exc

        ctrl.set_source_voltage(initial_mv)
        if power_on:
            ctrl.set_dut_power(True)
        ctrl.start_measuring()

        meta = SessionMetadata(
            session_id="",
            created_at_utc=datetime.now(timezone.utc).isoformat(),
            manufacturer=entry.manufacturer,
            battery_model=entry.model,
            profile_id=profile.profile_id,
            profile_name=profile.name,
            simulation_mode=sim_mode.value,
            configured_duration_s=cfg.duration_seconds,
            initial_soc_percent=cfg.initial_soc_percent,
            effective_capacity_mah=cfg.effective_capacity_mah,
            nominal_capacity_mah=cfg.nominal_capacity_mah,
            cutoff_voltage_v=cfg.cutoff_voltage_v,
            voltage_update_interval_ms=cfg.voltage_update_interval_ms,
            logging_interval_ms=int(settings.logging_interval_ms),
            is_mock_hardware=bool(mock),
        )
        session_dir = sim_logger.start_session(meta)

        started_mono = time.monotonic()
        last_applied_mv = initial_mv
        last_v_mono = started_mono
        update_interval_s = cfg.voltage_update_interval_ms / 1000.0
        timed_out_by_cap = False

        while engine.state == SimulationState.RUNNING:
            if cancel.is_set():
                engine.stop("Cancelled by signal or client disconnect")
                break
            now = time.monotonic()
            if max_duration_s is not None and (now - started_mono) >= float(max_duration_s):
                timed_out_by_cap = True
                engine.stop(f"Reached max_duration_s ({max_duration_s} s)")
                break

            batch = ctrl.read_measurements()
            if batch is not None:
                engine.ingest_measurement(batch.mean_current_ua, batch.timestamp_monotonic)
                snap_m = engine.snapshot()
                sim_logger.log_row(
                    elapsed_simulation_s=snap_m.elapsed_active_s,
                    wall_clock_s=snap_m.wall_elapsed_s,
                    soc_percent=snap_m.soc_percent,
                    voltage_setpoint_mv=snap_m.target_voltage_mv,
                    measured_current_ua=batch.mean_current_ua,
                    consumed_capacity_mah=snap_m.consumed_capacity_mah,
                    dut_power_on=batch.dut_power_on,
                    simulation_state=snap_m.state.value,
                    monotonic_now=batch.timestamp_monotonic,
                )

            new_mv = engine.step()
            if new_mv is not None and new_mv != last_applied_mv and (now - last_v_mono) >= update_interval_s:
                ctrl.set_source_voltage(new_mv)
                last_applied_mv = new_mv
                last_v_mono = now

            if engine.state == SimulationState.RUNNING:
                time.sleep(0.01)

        snap = engine.snapshot()
        final_state = snap.state.value
        sim_logger.close(final_state)
        est_life_days = _compute_est_life_days(cfg.effective_capacity_mah, snap.avg_current_ua)

        return _ok(
            session_id=sim_logger.session_id,
            session_dir=str(session_dir.resolve()),
            csv_path=str(sim_logger.csv_path.resolve()) if sim_logger.csv_path else None,
            metadata_path=str(sim_logger.metadata_path.resolve()) if sim_logger.metadata_path else None,
            mode=mode_norm,
            battery=f"{entry.manufacturer}:{entry.model}",
            profile_id=profile.profile_id,
            final_state=final_state,
            stopped_at_max_duration=timed_out_by_cap,
            is_simulated=bool(mock),
            power_on=bool(power_on),
            elapsed_active_s=round(snap.elapsed_active_s, 4),
            wall_elapsed_s=round(snap.wall_elapsed_s, 4),
            final_soc_percent=round(snap.soc_percent, 4),
            final_voltage_mv=snap.target_voltage_mv,
            avg_ua=round(snap.avg_current_ua, 4),
            peak_ua=round(snap.peak_current_ua, 4),
            consumed_capacity_mah=round(snap.consumed_capacity_mah, 6),
            remaining_capacity_mah=round(snap.remaining_capacity_mah, 6),
            est_life_days=est_life_days,
            cutoff_reached=bool(snap.cutoff_reached),
        )
    except AutomationError:
        if sim_logger.active:
            sim_logger.close("ERROR")
        raise
    except HardwareDisconnectedError as exc:
        if sim_logger.active:
            sim_logger.close("DISCONNECTED")
        raise DeviceBusyOrMissingError("device_disconnected", str(exc), details={"port": port_name}) from exc
    except HardwareError as exc:
        if sim_logger.active:
            sim_logger.close("ERROR")
        raise RuntimeAutomationError("hardware_error", str(exc), details={"port": port_name}) from exc
    finally:
        if sim_logger.active:
            sim_logger.close("STOPPED")
        _safe_shutdown(ctrl)
        _HARDWARE_LOCK.release()
