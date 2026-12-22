"""Data models for battery database entries and discharge profiles."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class CurveAxisType(str, Enum):
    """Supported X-axis representations for discharge curves."""

    TIME_VS_VOLTAGE = "time_vs_voltage"
    CAPACITY_VS_VOLTAGE = "capacity_vs_voltage"
    SOC_VS_VOLTAGE = "soc_vs_voltage"


class VerificationStatus(str, Enum):
    """Strict provenance flag distinguishing verified, user-measured, and illustrative data."""

    VERIFIED_DATASHEET = "verified_datasheet"
    USER_MEASURED = "user_measured"
    ILLUSTRATIVE_GENERIC = "illustrative_generic"
    UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class CurvePoint:
    """Single original data point from a discharge curve."""

    x: float
    voltage_v: float


@dataclass
class DischargeProfile:
    """Full discharge profile with preserved raw points and rich metadata.

    Raw imported data (`raw_points` + `x_unit` + `y_unit`) is stored separately
    from the normalized interpolation arrays generated on demand by ProfileManager.
    """

    profile_id: str
    name: str
    manufacturer: str
    battery_model: str
    axis_type: CurveAxisType
    x_unit: str
    y_unit: str
    raw_points: list[CurvePoint]
    chemistry: str = "Li/MnO2"
    nominal_voltage_v: float = 3.0
    rated_capacity_mah: float = 220.0
    cutoff_voltage_v: float = 2.0
    min_recommended_voltage_v: float = 2.0
    max_recommended_voltage_v: float = 3.3
    temperature_c: Optional[float] = 23.0
    load_description: str = "Unknown"
    discharge_current_ma: Optional[float] = None
    load_resistance_ohm: Optional[float] = None
    source: str = "User Imported"
    source_url: str = ""
    revision: str = "1.0"
    verification_status: VerificationStatus = VerificationStatus.USER_MEASURED
    is_generic: bool = False
    notes: str = ""
    test_conditions: str = ""
    source_file: str = ""

    @property
    def is_verified(self) -> bool:
        return self.verification_status == VerificationStatus.VERIFIED_DATASHEET

    @property
    def display_label(self) -> str:
        if self.is_generic or self.verification_status == VerificationStatus.ILLUSTRATIVE_GENERIC:
            badge = "[ILLUSTRATIVE]"
        elif self.verification_status == VerificationStatus.VERIFIED_DATASHEET:
            badge = "[VERIFIED]"
        else:
            badge = "[USER]"
        return f"{badge} {self.name} ({self.axis_type.value})"

    def summary_dict(self) -> dict[str, object]:
        return {
            "profile_id": self.profile_id,
            "name": self.name,
            "manufacturer": self.manufacturer,
            "battery_model": self.battery_model,
            "axis_type": self.axis_type.value,
            "x_unit": self.x_unit,
            "y_unit": self.y_unit,
            "point_count": len(self.raw_points),
            "chemistry": self.chemistry,
            "nominal_voltage_v": self.nominal_voltage_v,
            "rated_capacity_mah": self.rated_capacity_mah,
            "cutoff_voltage_v": self.cutoff_voltage_v,
            "min_recommended_voltage_v": self.min_recommended_voltage_v,
            "max_recommended_voltage_v": self.max_recommended_voltage_v,
            "temperature_c": self.temperature_c,
            "load_description": self.load_description,
            "discharge_current_ma": self.discharge_current_ma,
            "load_resistance_ohm": self.load_resistance_ohm,
            "source": self.source,
            "source_url": self.source_url,
            "revision": self.revision,
            "verification_status": self.verification_status.value,
            "is_generic": self.is_generic,
            "notes": self.notes,
            "test_conditions": self.test_conditions,
        }


@dataclass
class BatteryEntry:
    """Catalog entry for a specific manufacturer + coin-cell battery model."""

    entry_id: str
    manufacturer: str
    model: str
    chemistry: str
    nominal_voltage_v: float
    rated_capacity_mah: float
    min_recommended_voltage_v: float
    max_recommended_voltage_v: float
    cutoff_voltage_v: float
    datasheet_url: str
    discharge_test_conditions: str
    temperature_c: Optional[float]
    load_description: str
    profile_source: str
    profile_revision: str
    verification_status: VerificationStatus = VerificationStatus.UNAVAILABLE
    notes: str = ""
    profiles: list[DischargeProfile] = field(default_factory=list)

    @property
    def has_verified_profile(self) -> bool:
        return any(
            p.verification_status == VerificationStatus.VERIFIED_DATASHEET
            for p in self.profiles
        )
