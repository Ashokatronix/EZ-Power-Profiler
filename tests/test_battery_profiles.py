"""Tests for battery database provenance, profile import/export, validation, and interpolation."""

from __future__ import annotations

from pathlib import Path

import pytest

from battery.database import BatteryDatabase, MANUFACTURERS
from battery.models import CurveAxisType, CurvePoint, DischargeProfile, VerificationStatus
from battery.profile_manager import (
    ProfileExtrapolationError,
    ProfileManager,
    ProfileValidationError,
)


def _sample_soc_profile() -> DischargeProfile:
    return DischargeProfile(
        profile_id="test_soc_curve",
        name="Test SOC Curve",
        manufacturer="Custom Manufacturer",
        battery_model="CR2032",
        axis_type=CurveAxisType.SOC_VS_VOLTAGE,
        x_unit="%",
        y_unit="V",
        raw_points=[
            CurvePoint(100.0, 3.0),
            CurvePoint(50.0, 2.8),
            CurvePoint(0.0, 2.0),
        ],
        verification_status=VerificationStatus.USER_MEASURED,
    )


def test_database_lists_all_required_manufacturers_and_no_fabricated_curves():
    db = BatteryDatabase()
    mfrs = db.get_manufacturers()
    for expected in MANUFACTURERS:
        assert expected in mfrs

    # Ensure no manufacturer entry falsely claims verified datasheet curve when none imported
    for mfr in mfrs:
        for entry in db.get_models(mfr):
            assert entry.has_verified_profile is False
            assert entry.verification_status == VerificationStatus.UNAVAILABLE


def test_interpolation_and_no_silent_extrapolation():
    prof = _sample_soc_profile()
    norm = ProfileManager.normalize(prof)
    assert norm.voltage_at_soc(100.0) == pytest.approx(3.0)
    assert norm.voltage_at_soc(75.0) == pytest.approx(2.9)
    assert norm.voltage_at_soc(25.0) == pytest.approx(2.4)
    assert norm.voltage_at_soc(0.0) == pytest.approx(2.0)

    # Disallowed by default
    with pytest.raises(ProfileExtrapolationError):
        norm.voltage_at_soc(105.0, allow_extrapolation=False)
    with pytest.raises(ProfileExtrapolationError):
        norm.voltage_at_progress(-0.1, allow_extrapolation=False)

    # Allowed only when explicitly enabled
    assert norm.voltage_at_soc(105.0, allow_extrapolation=True) > 3.0


def test_json_and_csv_roundtrip_export_import(tmp_path: Path):
    prof = _sample_soc_profile()
    json_path = tmp_path / "curve.json"
    csv_path = tmp_path / "curve.csv"

    ProfileManager.export_profile(prof, json_path)
    ProfileManager.export_profile(prof, csv_path)

    loaded_json = ProfileManager.load_profile(json_path)
    loaded_csv = ProfileManager.load_profile(csv_path)

    assert len(loaded_json.raw_points) == 3
    assert len(loaded_csv.raw_points) == 3
    assert loaded_json.raw_points[0].voltage_v == pytest.approx(3.0)
    assert loaded_csv.raw_points[-1].voltage_v == pytest.approx(2.0)


def test_rejects_malformed_and_missing_value_files(tmp_path: Path):
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ProfileValidationError):
        ProfileManager.load_profile(bad_json)

    missing_val_csv = tmp_path / "missing.csv"
    missing_val_csv.write_text("time_h,voltage_v\n0,3.0\n10,\n20,2.0\n", encoding="utf-8")
    with pytest.raises(ProfileValidationError):
        ProfileManager.load_profile(missing_val_csv)

    non_mono_csv = tmp_path / "non_mono.csv"
    non_mono_csv.write_text("time_h,voltage_v\n0,3.0\n20,2.8\n10,2.5\n", encoding="utf-8")
    with pytest.raises(ProfileValidationError):
        ProfileManager.load_profile(non_mono_csv)


def test_compare_profiles():
    p1 = _sample_soc_profile()
    p2 = DischargeProfile(
        profile_id="test_time_curve",
        name="Test Time Curve",
        manufacturer="Custom Manufacturer",
        battery_model="CR2032",
        axis_type=CurveAxisType.TIME_VS_VOLTAGE,
        x_unit="h",
        y_unit="V",
        raw_points=[CurvePoint(0.0, 3.1), CurvePoint(500.0, 2.85), CurvePoint(1000.0, 2.0)],
    )
    comp = ProfileManager.compare_profiles([p1, p2], num_points=21)
    assert len(comp["series"]) == 2  # type: ignore[arg-type]
