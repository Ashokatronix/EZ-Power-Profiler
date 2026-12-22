"""Battery discharge profile import, export, validation, interpolation, and comparison."""

from __future__ import annotations

import csv
import json
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional

import numpy as np

from battery.models import CurveAxisType, CurvePoint, DischargeProfile, VerificationStatus


class ProfileValidationError(ValueError):
    """Raised when a battery profile file or data structure is invalid or malformed."""


class ProfileExtrapolationError(ValueError):
    """Raised when requesting interpolation outside a profile's verified range."""


_TIME_UNIT_TO_SECONDS = {
    "s": 1.0,
    "sec": 1.0,
    "second": 1.0,
    "seconds": 1.0,
    "min": 60.0,
    "mins": 60.0,
    "minute": 60.0,
    "minutes": 60.0,
    "h": 3600.0,
    "hr": 3600.0,
    "hrs": 3600.0,
    "hour": 3600.0,
    "hours": 3600.0,
    "d": 86400.0,
    "day": 86400.0,
    "days": 86400.0,
}

_CAP_UNIT_TO_MAH = {
    "mah": 1.0,
    "ah": 1000.0,
    "uah": 0.001,
    "µah": 0.001,
}

_SOC_UNIT_TO_PERCENT = {
    "%": 1.0,
    "percent": 1.0,
    "pct": 1.0,
    "fraction": 100.0,
    "ratio": 100.0,
}

_VOLT_UNIT_TO_V = {
    "v": 1.0,
    "volt": 1.0,
    "volts": 1.0,
    "mv": 0.001,
    "millivolt": 0.001,
    "millivolts": 0.001,
}


def _slugify(value: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", value.strip().lower()).strip("_")
    return cleaned or "profile"


def _parse_float(raw: object, field_name: str, row_idx: Optional[int] = None) -> float:
    loc = f" at row {row_idx}" if row_idx is not None else ""
    if raw is None or (isinstance(raw, str) and raw.strip() == ""):
        raise ProfileValidationError(f"Missing value for '{field_name}'{loc}.")
    try:
        val = float(raw)
    except (TypeError, ValueError) as exc:
        raise ProfileValidationError(
            f"Non-numeric value '{raw}' for '{field_name}'{loc}."
        ) from exc
    if not math.isfinite(val):
        raise ProfileValidationError(
            f"Non-finite value '{raw}' for '{field_name}'{loc}."
        )
    return val


@dataclass(frozen=True)
class NormalizedCurve:
    """Normalized NumPy arrays derived separately from original imported points.

    - `progress`: monotonically increasing array in [0.0, 1.0] (0 = full/start, 1 = depleted/end)
    - `voltage_v`: corresponding terminal/OCV voltages in Volts
    - `soc_percent`: corresponding SOC values in [0.0, 100.0] (descending 100 -> 0)
    - `raw_x`: original X-axis values sorted in curve order
    - `raw_x_unit`: original X-axis unit
    """

    progress: np.ndarray
    voltage_v: np.ndarray
    soc_percent: np.ndarray
    raw_x: np.ndarray
    raw_x_unit: str
    axis_type: CurveAxisType
    x_min: float
    x_max: float

    @property
    def min_voltage_v(self) -> float:
        return float(np.min(self.voltage_v))

    @property
    def max_voltage_v(self) -> float:
        return float(np.max(self.voltage_v))

    def voltage_at_progress(
        self,
        progress: float,
        allow_extrapolation: bool = False,
    ) -> float:
        """Interpolate voltage (V) for normalized discharge progress in [0.0, 1.0]."""
        p = float(progress)
        if not math.isfinite(p):
            raise ProfileValidationError(f"Progress must be finite, got {progress}.")
        p_min = float(self.progress[0])
        p_max = float(self.progress[-1])
        if (p < p_min - 1e-9 or p > p_max + 1e-9) and not allow_extrapolation:
            raise ProfileExtrapolationError(
                f"Progress {p:.4f} is outside profile verified range [{p_min:.4f}, {p_max:.4f}]. "
                "Enable explicit extrapolation to evaluate beyond profile bounds."
            )
        if allow_extrapolation and len(self.progress) >= 2:
            if p < p_min:
                slope = (self.voltage_v[1] - self.voltage_v[0]) / (self.progress[1] - self.progress[0])
                return float(self.voltage_v[0] + slope * (p - p_min))
            if p > p_max:
                slope = (self.voltage_v[-1] - self.voltage_v[-2]) / (self.progress[-1] - self.progress[-2])
                return float(self.voltage_v[-1] + slope * (p - p_max))
        return float(np.interp(p, self.progress, self.voltage_v))

    def voltage_at_soc(
        self,
        soc_percent: float,
        allow_extrapolation: bool = False,
    ) -> float:
        """Interpolate voltage (V) for a given remaining State of Charge (%)."""
        soc = float(soc_percent)
        if not math.isfinite(soc):
            raise ProfileValidationError(f"SOC must be finite, got {soc_percent}.")
        # soc_percent array runs descending (e.g. 100 -> 0); reverse for np.interp
        soc_asc = self.soc_percent[::-1]
        v_asc = self.voltage_v[::-1]
        s_min = float(soc_asc[0])
        s_max = float(soc_asc[-1])
        if (soc < s_min - 1e-6 or soc > s_max + 1e-6) and not allow_extrapolation:
            raise ProfileExtrapolationError(
                f"SOC {soc:.2f}% is outside profile verified range [{s_min:.2f}%, {s_max:.2f}%]. "
                "Enable explicit extrapolation to evaluate beyond profile bounds."
            )
        if allow_extrapolation and len(soc_asc) >= 2:
            if soc < s_min:
                slope = (v_asc[1] - v_asc[0]) / (soc_asc[1] - soc_asc[0])
                return float(v_asc[0] + slope * (soc - s_min))
            if soc > s_max:
                slope = (v_asc[-1] - v_asc[-2]) / (soc_asc[-1] - soc_asc[-2])
                return float(v_asc[-1] + slope * (soc - s_max))
        return float(np.interp(soc, soc_asc, v_asc))

    def voltage_at_progress_array(self, progress_array: np.ndarray) -> np.ndarray:
        """Vectorized voltage lookup for plotting reference curves."""
        return np.interp(progress_array, self.progress, self.voltage_v)

    def voltage_at_soc_array(self, soc_array: np.ndarray) -> np.ndarray:
        """Vectorized voltage lookup for SOC arrays (ascending or descending)."""
        soc_asc = self.soc_percent[::-1]
        v_asc = self.voltage_v[::-1]
        return np.interp(soc_array, soc_asc, v_asc)


class ProfileManager:
    """Handles validation, normalization, import, export, and comparison of profiles."""

    @staticmethod
    def validate_profile(profile: DischargeProfile) -> None:
        """Validate profile metadata, units, point count, missing values, and monotonicity."""
        if not profile.name.strip():
            raise ProfileValidationError("Profile name must not be empty.")
        if not profile.raw_points or len(profile.raw_points) < 2:
            raise ProfileValidationError("Profile must contain at least 2 data points.")

        y_unit_norm = profile.y_unit.strip().lower()
        if y_unit_norm not in _VOLT_UNIT_TO_V:
            raise ProfileValidationError(
                f"Unsupported voltage unit '{profile.y_unit}'. Expected one of: V, mV."
            )
        v_scale = _VOLT_UNIT_TO_V[y_unit_norm]

        x_unit_norm = profile.x_unit.strip().lower()
        if profile.axis_type == CurveAxisType.TIME_VS_VOLTAGE:
            if x_unit_norm not in _TIME_UNIT_TO_SECONDS:
                raise ProfileValidationError(
                    f"Unsupported time unit '{profile.x_unit}'. Expected s, min, h, or d."
                )
        elif profile.axis_type == CurveAxisType.CAPACITY_VS_VOLTAGE:
            if x_unit_norm not in _CAP_UNIT_TO_MAH:
                raise ProfileValidationError(
                    f"Unsupported capacity unit '{profile.x_unit}'. Expected mAh, Ah, or uAh."
                )
        elif profile.axis_type == CurveAxisType.SOC_VS_VOLTAGE:
            if x_unit_norm not in _SOC_UNIT_TO_PERCENT:
                raise ProfileValidationError(
                    f"Unsupported SOC unit '{profile.x_unit}'. Expected %, percent, or fraction."
                )
        else:
            raise ProfileValidationError(f"Unsupported axis type '{profile.axis_type}'.")

        xs: list[float] = []
        vs: list[float] = []
        for idx, pt in enumerate(profile.raw_points):
            x = _parse_float(pt.x, "x", idx)
            v = _parse_float(pt.voltage_v, "voltage", idx) * v_scale
            if v <= 0.0 or v > 10.0:
                raise ProfileValidationError(
                    f"Voltage {v:.3f} V at row {idx} is implausible for a coin cell (expected 0 < V <= 10)."
                )
            if x < 0.0:
                raise ProfileValidationError(
                    f"X-axis value {x} at row {idx} cannot be negative."
                )
            if profile.axis_type == CurveAxisType.SOC_VS_VOLTAGE:
                soc_pct = x * _SOC_UNIT_TO_PERCENT[x_unit_norm]
                if soc_pct < 0.0 or soc_pct > 100.0:
                    raise ProfileValidationError(
                        f"SOC value {soc_pct:.2f}% at row {idx} must be within 0–100%."
                    )
            xs.append(x)
            vs.append(v)

        # Ensure unique X values (allow ascending or descending for SOC)
        unique_x = set(xs)
        if len(unique_x) != len(xs):
            raise ProfileValidationError("Duplicate X-axis values detected in discharge curve.")

        if profile.axis_type in (CurveAxisType.TIME_VS_VOLTAGE, CurveAxisType.CAPACITY_VS_VOLTAGE):
            if any(xs[i] >= xs[i + 1] for i in range(len(xs) - 1)):
                raise ProfileValidationError(
                    "X-axis values must be strictly increasing for time/capacity discharge curves."
                )
        else:
            asc = all(xs[i] < xs[i + 1] for i in range(len(xs) - 1))
            desc = all(xs[i] > xs[i + 1] for i in range(len(xs) - 1))
            if not (asc or desc):
                raise ProfileValidationError(
                    "SOC values must be strictly monotonic (all ascending or all descending)."
                )

    @classmethod
    def normalize(cls, profile: DischargeProfile) -> NormalizedCurve:
        """Build normalized NumPy arrays separately from original raw points."""
        cls.validate_profile(profile)
        v_scale = _VOLT_UNIT_TO_V[profile.y_unit.strip().lower()]
        x_unit_norm = profile.x_unit.strip().lower()

        raw_x = np.array([pt.x for pt in profile.raw_points], dtype=np.float64)
        voltages = np.array([pt.voltage_v * v_scale for pt in profile.raw_points], dtype=np.float64)

        if profile.axis_type == CurveAxisType.TIME_VS_VOLTAGE:
            scale = _TIME_UNIT_TO_SECONDS[x_unit_norm]
            x_sec = raw_x * scale
            span = x_sec[-1] - x_sec[0]
            if span <= 0:
                raise ProfileValidationError("Time span must be greater than zero.")
            progress = (x_sec - x_sec[0]) / span
            soc = (1.0 - progress) * 100.0
            return NormalizedCurve(
                progress=progress,
                voltage_v=voltages,
                soc_percent=soc,
                raw_x=raw_x,
                raw_x_unit=profile.x_unit,
                axis_type=profile.axis_type,
                x_min=float(raw_x[0]),
                x_max=float(raw_x[-1]),
            )

        if profile.axis_type == CurveAxisType.CAPACITY_VS_VOLTAGE:
            scale = _CAP_UNIT_TO_MAH[x_unit_norm]
            q_mah = raw_x * scale
            span = q_mah[-1] - q_mah[0]
            if span <= 0:
                raise ProfileValidationError("Capacity span must be greater than zero.")
            # Preserve absolute fraction relative to rated capacity if provided and larger
            denom = span
            progress = (q_mah - q_mah[0]) / denom
            soc = (1.0 - progress) * 100.0
            return NormalizedCurve(
                progress=progress,
                voltage_v=voltages,
                soc_percent=soc,
                raw_x=raw_x,
                raw_x_unit=profile.x_unit,
                axis_type=profile.axis_type,
                x_min=float(raw_x[0]),
                x_max=float(raw_x[-1]),
            )

        # SOC vs Voltage: normalize internally so progress goes 0.0 -> 1.0 and SOC goes descending
        soc_raw = raw_x * _SOC_UNIT_TO_PERCENT[x_unit_norm]
        if soc_raw[0] < soc_raw[-1]:
            soc_raw = soc_raw[::-1]
            voltages = voltages[::-1]
            raw_x = raw_x[::-1]
        progress = 1.0 - (soc_raw / 100.0)
        return NormalizedCurve(
            progress=progress,
            voltage_v=voltages,
            soc_percent=soc_raw,
            raw_x=raw_x,
            raw_x_unit=profile.x_unit,
            axis_type=profile.axis_type,
            x_min=float(np.min(raw_x)),
            x_max=float(np.max(raw_x)),
        )

    @classmethod
    def load_profile(cls, path: Path | str) -> DischargeProfile:
        """Load and validate a profile from a JSON or CSV file."""
        file_path = Path(path)
        if not file_path.exists():
            raise ProfileValidationError(f"Profile file not found: {file_path}")
        suffix = file_path.suffix.lower()
        if suffix == ".json":
            profile = cls._load_json(file_path)
        elif suffix == ".csv":
            profile = cls._load_csv(file_path)
        else:
            raise ProfileValidationError(
                f"Unsupported profile format '{suffix}'. Supported formats: .json, .csv."
            )
        cls.validate_profile(profile)
        return profile

    @classmethod
    def _load_json(cls, file_path: Path) -> DischargeProfile:
        try:
            data = json.loads(file_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ProfileValidationError(f"Malformed JSON profile '{file_path.name}': {exc}") from exc

        if not isinstance(data, dict):
            raise ProfileValidationError("JSON profile root must be an object.")

        if "points" not in data or not isinstance(data["points"], list):
            raise ProfileValidationError("JSON profile must contain a 'points' list.")

        axis_raw = str(data.get("axis_type", "")).strip()
        try:
            axis_type = CurveAxisType(axis_raw)
        except ValueError as exc:
            raise ProfileValidationError(
                f"Invalid axis_type '{axis_raw}'. Expected one of: "
                + ", ".join(a.value for a in CurveAxisType)
            ) from exc

        raw_points: list[CurvePoint] = []
        for idx, item in enumerate(data["points"]):
            if not isinstance(item, dict):
                raise ProfileValidationError(f"Point at index {idx} must be an object with 'x' and 'voltage'.")
            if "x" not in item:
                raise ProfileValidationError(f"Missing 'x' field at point index {idx}.")
            v_key = "voltage" if "voltage" in item else ("voltage_v" if "voltage_v" in item else "")
            if not v_key:
                raise ProfileValidationError(f"Missing 'voltage' field at point index {idx}.")
            raw_points.append(
                CurvePoint(
                    x=_parse_float(item["x"], "x", idx),
                    voltage_v=_parse_float(item[v_key], v_key, idx),
                )
            )

        status_raw = str(data.get("verification_status", VerificationStatus.USER_MEASURED.value))
        try:
            status = VerificationStatus(status_raw)
        except ValueError:
            status = VerificationStatus.USER_MEASURED

        name = str(data.get("name") or file_path.stem).strip()
        manufacturer = str(data.get("manufacturer") or "Custom").strip()
        model = str(data.get("battery_model") or "Custom").strip()
        profile_id = str(data.get("profile_id") or f"{_slugify(manufacturer)}_{_slugify(model)}_{_slugify(name)}")

        return DischargeProfile(
            profile_id=profile_id,
            name=name,
            manufacturer=manufacturer,
            battery_model=model,
            axis_type=axis_type,
            x_unit=str(data.get("x_unit", "")).strip(),
            y_unit=str(data.get("y_unit", "V")).strip(),
            raw_points=raw_points,
            chemistry=str(data.get("chemistry", "Li/MnO2")),
            nominal_voltage_v=_parse_float(data.get("nominal_voltage_v", 3.0), "nominal_voltage_v"),
            rated_capacity_mah=_parse_float(data.get("rated_capacity_mah", 220.0), "rated_capacity_mah"),
            cutoff_voltage_v=_parse_float(data.get("cutoff_voltage_v", 2.0), "cutoff_voltage_v"),
            min_recommended_voltage_v=_parse_float(
                data.get("min_recommended_voltage_v", 2.0), "min_recommended_voltage_v"
            ),
            max_recommended_voltage_v=_parse_float(
                data.get("max_recommended_voltage_v", 3.3), "max_recommended_voltage_v"
            ),
            temperature_c=(
                None if data.get("temperature_c") is None else _parse_float(data["temperature_c"], "temperature_c")
            ),
            load_description=str(data.get("load_description", "Unspecified")),
            discharge_current_ma=(
                None
                if data.get("discharge_current_ma") is None
                else _parse_float(data["discharge_current_ma"], "discharge_current_ma")
            ),
            load_resistance_ohm=(
                None
                if data.get("load_resistance_ohm") is None
                else _parse_float(data["load_resistance_ohm"], "load_resistance_ohm")
            ),
            source=str(data.get("source", "User Imported")),
            source_url=str(data.get("source_url", "")),
            revision=str(data.get("revision", "1.0")),
            verification_status=status,
            is_generic=bool(data.get("is_generic", status == VerificationStatus.ILLUSTRATIVE_GENERIC)),
            notes=str(data.get("notes", "")),
            test_conditions=str(data.get("test_conditions", "")),
            source_file=str(file_path),
        )

    @classmethod
    def _load_csv(cls, file_path: Path) -> DischargeProfile:
        """Load CSV profile supporting optional `# key: value` metadata header comments."""
        metadata: dict[str, str] = {}
        data_lines: list[str] = []
        try:
            text = file_path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise ProfileValidationError(f"Could not read CSV '{file_path.name}': {exc}") from exc

        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                content = stripped[1:].strip()
                if ":" in content:
                    k, v = content.split(":", 1)
                    metadata[k.strip().lower()] = v.strip()
                continue
            data_lines.append(line)

        if len(data_lines) < 3:
            raise ProfileValidationError(
                f"CSV profile '{file_path.name}' must have a header row and at least 2 data rows."
            )

        reader = csv.DictReader(data_lines)
        if not reader.fieldnames:
            raise ProfileValidationError("CSV header row is missing.")

        fields_lower = {f.strip().lower(): f for f in reader.fieldnames if f is not None}

        # Detect X column and axis type
        x_col = None
        inferred_axis = None
        inferred_x_unit = ""
        for candidate, axis, unit in [
            ("time_h", CurveAxisType.TIME_VS_VOLTAGE, "h"),
            ("time_hours", CurveAxisType.TIME_VS_VOLTAGE, "h"),
            ("time_s", CurveAxisType.TIME_VS_VOLTAGE, "s"),
            ("time_min", CurveAxisType.TIME_VS_VOLTAGE, "min"),
            ("time", CurveAxisType.TIME_VS_VOLTAGE, metadata.get("x_unit", "h")),
            ("capacity_mah", CurveAxisType.CAPACITY_VS_VOLTAGE, "mAh"),
            ("discharged_capacity_mah", CurveAxisType.CAPACITY_VS_VOLTAGE, "mAh"),
            ("capacity_ah", CurveAxisType.CAPACITY_VS_VOLTAGE, "Ah"),
            ("capacity", CurveAxisType.CAPACITY_VS_VOLTAGE, metadata.get("x_unit", "mAh")),
            ("soc_percent", CurveAxisType.SOC_VS_VOLTAGE, "%"),
            ("soc", CurveAxisType.SOC_VS_VOLTAGE, metadata.get("x_unit", "%")),
            ("x", None, metadata.get("x_unit", "")),
        ]:
            if candidate in fields_lower:
                x_col = fields_lower[candidate]
                inferred_axis = axis
                inferred_x_unit = unit
                break

        if not x_col:
            raise ProfileValidationError(
                "CSV must contain an X column such as time_h, time_s, capacity_mah, soc_percent, or x."
            )

        y_col = None
        inferred_y_unit = "V"
        for candidate, unit in [
            ("voltage_v", "V"),
            ("voltage", metadata.get("y_unit", "V")),
            ("voltage_mv", "mV"),
            ("v", "V"),
        ]:
            if candidate in fields_lower:
                y_col = fields_lower[candidate]
                inferred_y_unit = unit
                break

        if not y_col:
            raise ProfileValidationError(
                "CSV must contain a voltage column such as voltage_v, voltage_mv, or voltage."
            )

        axis_str = metadata.get("axis_type", "")
        if axis_str:
            try:
                axis_type = CurveAxisType(axis_str)
            except ValueError as exc:
                raise ProfileValidationError(f"Invalid CSV metadata axis_type '{axis_str}'.") from exc
        elif inferred_axis is not None:
            axis_type = inferred_axis
        else:
            raise ProfileValidationError(
                "Could not infer axis_type from CSV header; add `# axis_type: ...` metadata comment."
            )

        raw_points: list[CurvePoint] = []
        for row_idx, row in enumerate(reader, start=1):
            x_val = _parse_float(row.get(x_col), x_col, row_idx)
            y_val = _parse_float(row.get(y_col), y_col, row_idx)
            raw_points.append(CurvePoint(x=x_val, voltage_v=y_val))

        status_raw = metadata.get("verification_status", VerificationStatus.USER_MEASURED.value)
        try:
            status = VerificationStatus(status_raw)
        except ValueError:
            status = VerificationStatus.USER_MEASURED

        name = metadata.get("name", file_path.stem)
        manufacturer = metadata.get("manufacturer", "Custom")
        model = metadata.get("battery_model", "Custom")
        profile_id = metadata.get(
            "profile_id", f"{_slugify(manufacturer)}_{_slugify(model)}_{_slugify(name)}"
        )

        temp_val: Optional[float] = None
        if "temperature_c" in metadata and metadata["temperature_c"]:
            temp_val = _parse_float(metadata["temperature_c"], "temperature_c")

        return DischargeProfile(
            profile_id=profile_id,
            name=name,
            manufacturer=manufacturer,
            battery_model=model,
            axis_type=axis_type,
            x_unit=metadata.get("x_unit", inferred_x_unit),
            y_unit=metadata.get("y_unit", inferred_y_unit),
            raw_points=raw_points,
            chemistry=metadata.get("chemistry", "Li/MnO2"),
            nominal_voltage_v=_parse_float(metadata.get("nominal_voltage_v", "3.0"), "nominal_voltage_v"),
            rated_capacity_mah=_parse_float(metadata.get("rated_capacity_mah", "220.0"), "rated_capacity_mah"),
            cutoff_voltage_v=_parse_float(metadata.get("cutoff_voltage_v", "2.0"), "cutoff_voltage_v"),
            min_recommended_voltage_v=_parse_float(
                metadata.get("min_recommended_voltage_v", "2.0"), "min_recommended_voltage_v"
            ),
            max_recommended_voltage_v=_parse_float(
                metadata.get("max_recommended_voltage_v", "3.3"), "max_recommended_voltage_v"
            ),
            temperature_c=temp_val,
            load_description=metadata.get("load_description", "Unspecified"),
            source=metadata.get("source", "User Imported CSV"),
            source_url=metadata.get("source_url", ""),
            revision=metadata.get("revision", "1.0"),
            verification_status=status,
            is_generic=metadata.get("is_generic", "").lower() in ("true", "1", "yes")
            or status == VerificationStatus.ILLUSTRATIVE_GENERIC,
            notes=metadata.get("notes", ""),
            test_conditions=metadata.get("test_conditions", ""),
            source_file=str(file_path),
        )

    @classmethod
    def export_profile(cls, profile: DischargeProfile, target_path: Path | str) -> Path:
        """Export a discharge profile to JSON or CSV preserving raw data & metadata."""
        cls.validate_profile(profile)
        out = Path(target_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        suffix = out.suffix.lower()
        if suffix == ".json":
            payload = {
                "profile_id": profile.profile_id,
                "name": profile.name,
                "manufacturer": profile.manufacturer,
                "battery_model": profile.battery_model,
                "chemistry": profile.chemistry,
                "axis_type": profile.axis_type.value,
                "x_unit": profile.x_unit,
                "y_unit": profile.y_unit,
                "nominal_voltage_v": profile.nominal_voltage_v,
                "rated_capacity_mah": profile.rated_capacity_mah,
                "cutoff_voltage_v": profile.cutoff_voltage_v,
                "min_recommended_voltage_v": profile.min_recommended_voltage_v,
                "max_recommended_voltage_v": profile.max_recommended_voltage_v,
                "temperature_c": profile.temperature_c,
                "load_description": profile.load_description,
                "discharge_current_ma": profile.discharge_current_ma,
                "load_resistance_ohm": profile.load_resistance_ohm,
                "source": profile.source,
                "source_url": profile.source_url,
                "revision": profile.revision,
                "verification_status": profile.verification_status.value,
                "is_generic": profile.is_generic,
                "test_conditions": profile.test_conditions,
                "notes": profile.notes,
                "points": [{"x": pt.x, "voltage": pt.voltage_v} for pt in profile.raw_points],
            }
            out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
            return out

        if suffix == ".csv":
            header_meta = [
                f"# profile_id: {profile.profile_id}",
                f"# name: {profile.name}",
                f"# manufacturer: {profile.manufacturer}",
                f"# battery_model: {profile.battery_model}",
                f"# chemistry: {profile.chemistry}",
                f"# axis_type: {profile.axis_type.value}",
                f"# x_unit: {profile.x_unit}",
                f"# y_unit: {profile.y_unit}",
                f"# nominal_voltage_v: {profile.nominal_voltage_v}",
                f"# rated_capacity_mah: {profile.rated_capacity_mah}",
                f"# cutoff_voltage_v: {profile.cutoff_voltage_v}",
                f"# temperature_c: {'' if profile.temperature_c is None else profile.temperature_c}",
                f"# load_description: {profile.load_description}",
                f"# source: {profile.source}",
                f"# source_url: {profile.source_url}",
                f"# revision: {profile.revision}",
                f"# verification_status: {profile.verification_status.value}",
                f"# is_generic: {str(profile.is_generic).lower()}",
                f"# test_conditions: {profile.test_conditions}",
                f"# notes: {profile.notes}",
            ]
            x_col_map = {
                CurveAxisType.TIME_VS_VOLTAGE: f"time_{profile.x_unit.lower()}",
                CurveAxisType.CAPACITY_VS_VOLTAGE: f"capacity_{profile.x_unit.lower()}",
                CurveAxisType.SOC_VS_VOLTAGE: "soc_percent" if profile.x_unit == "%" else "soc",
            }
            x_header = x_col_map[profile.axis_type]
            y_header = f"voltage_{profile.y_unit.lower()}"
            lines = header_meta + [f"{x_header},{y_header}"]
            for pt in profile.raw_points:
                lines.append(f"{pt.x},{pt.voltage_v}")
            out.write_text("\n".join(lines) + "\n", encoding="utf-8")
            return out

        raise ProfileValidationError(
            f"Unsupported export format '{suffix}'. Use .json or .csv."
        )

    @classmethod
    def compare_profiles(
        cls,
        profiles: Iterable[DischargeProfile],
        num_points: int = 101,
    ) -> dict[str, object]:
        """Resample multiple profiles onto a common [0, 1] progress grid for comparison."""
        progress_grid = np.linspace(0.0, 1.0, num_points)
        series: list[dict[str, object]] = []
        for prof in profiles:
            norm = cls.normalize(prof)
            voltages = norm.voltage_at_progress_array(progress_grid)
            series.append(
                {
                    "profile_id": prof.profile_id,
                    "label": prof.display_label,
                    "progress": progress_grid,
                    "soc_percent": (1.0 - progress_grid) * 100.0,
                    "voltage_v": voltages,
                    "min_v": float(np.min(voltages)),
                    "max_v": float(np.max(voltages)),
                    "mean_v": float(np.mean(voltages)),
                    "verification_status": prof.verification_status.value,
                }
            )
        return {"progress": progress_grid, "series": series}
