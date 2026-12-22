"""Battery database and profile management package."""

from battery.database import BatteryDatabase
from battery.models import (
    BatteryEntry,
    CurveAxisType,
    CurvePoint,
    DischargeProfile,
    VerificationStatus,
)
from battery.profile_manager import (
    NormalizedCurve,
    ProfileExtrapolationError,
    ProfileManager,
    ProfileValidationError,
)

__all__ = [
    "BatteryDatabase",
    "BatteryEntry",
    "CurveAxisType",
    "CurvePoint",
    "DischargeProfile",
    "NormalizedCurve",
    "ProfileExtrapolationError",
    "ProfileManager",
    "ProfileValidationError",
    "VerificationStatus",
]
