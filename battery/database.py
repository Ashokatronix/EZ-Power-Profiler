"""Curated coin-cell battery catalog across 10 manufacturers.

CRITICAL INTEGRITY RULE:
No manufacturer-specific discharge curves are fabricated here.
Metadata (nominal voltage, rated capacity, cutoff voltage, test load, datasheet URL)
comes from manufacturer technical specifications. Entries without an imported or
verified digitized curve explicitly carry `VerificationStatus.UNAVAILABLE` and the
UI displays: "Verified discharge profile unavailable."

Users can import verified/measured CSV or JSON profiles or explicitly choose a
clearly labeled generic illustrative curve.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

from battery.models import BatteryEntry, DischargeProfile, VerificationStatus
from battery.profile_manager import ProfileManager, ProfileValidationError
from config.settings import PROFILES_DIR, USER_PROFILES_DIR

logger = logging.getLogger(__name__)

MANUFACTURERS: tuple[str, ...] = (
    "Panasonic",
    "Energizer",
    "Duracell",
    "Maxell",
    "Renata",
    "Murata",
    "VARTA",
    "GP Batteries",
    "Sony (Historical)",
    "Custom Manufacturer",
)

UNAVAILABLE_PROFILE_MESSAGE = "Verified discharge profile unavailable."


def _entry(
    manufacturer: str,
    model: str,
    capacity_mah: float,
    cutoff_v: float,
    load_desc: str,
    test_cond: str,
    datasheet_url: str,
    temp_c: Optional[float] = 20.0,
    chemistry: str = "Li/MnO2",
    min_rec_v: float = 2.0,
    max_rec_v: float = 3.3,
    source: str = "Manufacturer Datasheet Metadata (curve not bundled)",
    notes: str = "",
) -> BatteryEntry:
    slug = f"{manufacturer.lower().split()[0]}_{model.lower().replace(' ', '_')}"
    return BatteryEntry(
        entry_id=slug,
        manufacturer=manufacturer,
        model=model,
        chemistry=chemistry,
        nominal_voltage_v=3.0,
        rated_capacity_mah=capacity_mah,
        min_recommended_voltage_v=min_rec_v,
        max_recommended_voltage_v=max_rec_v,
        cutoff_voltage_v=cutoff_v,
        datasheet_url=datasheet_url,
        discharge_test_conditions=test_cond,
        temperature_c=temp_c,
        load_description=load_desc,
        profile_source=source,
        profile_revision="metadata-1.0",
        verification_status=VerificationStatus.UNAVAILABLE,
        notes=notes,
    )


def _build_initial_catalog() -> list[BatteryEntry]:
    """Build catalog with verifiable datasheet metadata and NO fabricated curves."""
    return [
        # --- Panasonic ---
        _entry(
            "Panasonic", "CR2016", 90.0, 2.0, "30 kΩ continuous (~0.1 mA)",
            "Standard 30 kΩ continuous load to 2.0 V at 20°C",
            "https://industrial.panasonic.com/ww/products/batteries/primary-batteries/lithium-batteries/coin-type-lithium-batteries-manganese-dioxide/CR2016",
            temp_c=20.0,
        ),
        _entry(
            "Panasonic", "CR2025", 165.0, 2.0, "15 kΩ continuous (~0.2 mA)",
            "Standard 15 kΩ continuous load to 2.0 V at 20°C",
            "https://industrial.panasonic.com/ww/products/batteries/primary-batteries/lithium-batteries/coin-type-lithium-batteries-manganese-dioxide/CR2025",
            temp_c=20.0,
        ),
        _entry(
            "Panasonic", "CR2032", 225.0, 2.0, "0.2 mA continuous (15 kΩ nominal)",
            "Standard 0.2 mA continuous discharge to 2.0 V at 20°C",
            "https://industrial.panasonic.com/ww/products/batteries/primary-batteries/lithium-batteries/coin-type-lithium-batteries-manganese-dioxide/CR2032",
            temp_c=20.0,
        ),
        _entry(
            "Panasonic", "CR2450", 620.0, 2.0, "0.2 mA continuous",
            "Standard continuous discharge to 2.0 V at 20°C",
            "https://industrial.panasonic.com/ww/products/batteries/primary-batteries/lithium-batteries/coin-type-lithium-batteries-manganese-dioxide/CR2450",
            temp_c=20.0,
        ),
        _entry(
            "Panasonic", "CR2477", 1000.0, 2.0, "0.2 mA continuous",
            "Standard continuous discharge to 2.0 V at 20°C",
            "https://industrial.panasonic.com/ww/products/batteries/primary-batteries/lithium-batteries/coin-type-lithium-batteries-manganese-dioxide/CR2477",
            temp_c=20.0,
        ),
        # --- Energizer ---
        _entry(
            "Energizer", "CR2016", 90.0, 2.0, "30 kΩ continuous",
            "30 kΩ continuous load to 2.0 V at 21°C (typical ~1040 h)",
            "https://energizer.com/wp-content/uploads/2025/01/cr2016.pdf",
            temp_c=21.0,
        ),
        _entry(
            "Energizer", "CR2025", 163.0, 2.0, "15 kΩ continuous (~0.19 mA)",
            "15 kΩ continuous load to 2.0 V at 21°C (typical ~845–890 h)",
            "https://energizer.com/wp-content/uploads/2025/01/cr2025.pdf",
            temp_c=21.0,
        ),
        _entry(
            "Energizer", "CR2032", 235.0, 2.0, "15 kΩ continuous (~0.19 mA)",
            "15 kΩ continuous load to 2.0 V at 21°C",
            "https://energizer.com/wp-content/uploads/2025/01/cr2032.pdf",
            temp_c=21.0,
        ),
        _entry(
            "Energizer", "CR2450", 620.0, 2.0, "7.5 kΩ continuous",
            "7.5 kΩ continuous load to 2.0 V at 21°C (typical ~1590 h)",
            "https://energizer.com/wp-content/uploads/2025/01/cr2450.pdf",
            temp_c=21.0,
        ),
        # --- Duracell ---
        _entry(
            "Duracell", "CR2016", 85.0, 2.0, "Standard continuous load",
            "DL2016 standard continuous discharge to 2.0 V at 20°C",
            "https://www.duracell.com/en-us/techlibrary/product-technical-data-sheets/",
            temp_c=20.0,
        ),
        _entry(
            "Duracell", "CR2025", 160.0, 2.0, "Standard continuous load",
            "DL2025 standard continuous discharge to 2.0 V at 20°C",
            "https://www.duracell.com/en-us/techlibrary/product-technical-data-sheets/",
            temp_c=20.0,
        ),
        _entry(
            "Duracell", "CR2032", 255.0, 2.0, "15 kΩ continuous (~0.2 mA)",
            "DL2032 15 kΩ continuous discharge to 2.0 V at 20°C",
            "https://www.duracell.com/en-us/techlibrary/product-technical-data-sheets/",
            temp_c=20.0,
        ),
        _entry(
            "Duracell", "CR2450", 540.0, 2.0, "Standard continuous load",
            "DL2450 standard continuous discharge to 2.0 V at 20°C",
            "https://www.duracell.com/en-us/techlibrary/product-technical-data-sheets/",
            temp_c=20.0,
        ),
        # --- Maxell ---
        _entry(
            "Maxell", "CR2016", 90.0, 2.0, "Nominal 0.1 mA",
            "Standard continuous discharge to 2.0 V at 20°C",
            "https://biz.maxell.com/en/primary_batteries/lithium.html",
            temp_c=20.0,
        ),
        _entry(
            "Maxell", "CR2025", 170.0, 2.0, "Nominal 0.2 mA",
            "Standard continuous discharge to 2.0 V at 20°C",
            "https://biz.maxell.com/en/primary_batteries/lithium.html",
            temp_c=20.0,
        ),
        _entry(
            "Maxell", "CR2032", 220.0, 2.0, "Nominal 0.2 mA",
            "Standard continuous discharge to 2.0 V at 20°C",
            "https://biz.maxell.com/en/primary_batteries/lithium.html",
            temp_c=20.0,
        ),
        # --- Renata ---
        _entry(
            "Renata", "CR2016", 90.0, 2.0, "Standard continuous load",
            "Standard continuous discharge to 2.0 V at 23°C",
            "https://www.renata.com/products/lithium-coin-cells/",
            temp_c=23.0,
        ),
        _entry(
            "Renata", "CR2025", 165.0, 2.0, "Standard continuous load",
            "Standard continuous discharge to 2.0 V at 23°C",
            "https://www.renata.com/products/lithium-coin-cells/",
            temp_c=23.0,
        ),
        _entry(
            "Renata", "CR2032", 235.0, 2.0, "0.4 mA continuous",
            "Standard continuous discharge to 2.0 V at 23°C (MFR variant rated 260 mAh)",
            "https://www.renata.com/products/lithium-coin-cells/",
            temp_c=23.0,
        ),
        _entry(
            "Renata", "CR2450", 540.0, 2.0, "Standard continuous load",
            "CR2450N standard continuous discharge to 2.0 V at 23°C",
            "https://www.renata.com/products/lithium-coin-cells/",
            temp_c=23.0,
        ),
        # --- Murata ---
        _entry(
            "Murata", "CR2016", 90.0, 2.0, "0.1 mA continuous",
            "Standard continuous discharge to 2.0 V at 23°C",
            "https://www.murata.com/en-global/products/batteries/coin",
            temp_c=23.0,
        ),
        _entry(
            "Murata", "CR2025", 160.0, 2.0, "0.2 mA continuous",
            "Standard continuous discharge to 2.0 V at 23°C",
            "https://www.murata.com/en-global/products/batteries/coin",
            temp_c=23.0,
        ),
        _entry(
            "Murata", "CR2032", 220.0, 2.0, "15 kΩ continuous (~0.2 mA)",
            "15 kΩ continuous discharge to 2.0 V at 23°C",
            "https://www.murata.com/en-global/products/batteries/coin",
            temp_c=23.0,
        ),
        _entry(
            "Murata", "CR2450", 610.0, 2.0, "0.2 mA continuous",
            "Standard continuous discharge to 2.0 V at 23°C",
            "https://www.murata.com/en-global/products/batteries/coin",
            temp_c=23.0,
        ),
        _entry(
            "Murata", "CR2477", 1000.0, 2.0, "Standard continuous load (<=1.0 mA)",
            "CR2477W series continuous discharge to 2.0 V",
            "https://www.murata.com/en-global/products/batteries/coin",
            temp_c=23.0,
        ),
        # --- VARTA ---
        _entry(
            "VARTA", "CR2016", 90.0, 2.0, "Standard continuous load",
            "Standard continuous discharge to 2.0 V at 20°C",
            "https://www.varta-ag.com/en/industry/products/primary-lithium-coin",
            temp_c=20.0,
        ),
        _entry(
            "VARTA", "CR2025", 165.0, 2.0, "Standard continuous load",
            "Standard continuous discharge to 2.0 V at 20°C",
            "https://www.varta-ag.com/en/industry/products/primary-lithium-coin",
            temp_c=20.0,
        ),
        _entry(
            "VARTA", "CR2032", 220.0, 2.0, "15 kΩ continuous (230 mAh @ 5.6 kΩ)",
            "Type 6032 standard discharge to 2.0 V at 20°C",
            "https://www.varta-ag.com/en/industry/products/primary-lithium-coin",
            temp_c=20.0,
        ),
        _entry(
            "VARTA", "CR2450", 620.0, 2.0, "5.6 kΩ continuous",
            "5.6 kΩ continuous discharge to 2.0 V at 20°C",
            "https://www.varta-ag.com/en/industry/products/primary-lithium-coin",
            temp_c=20.0,
        ),
        # --- GP Batteries ---
        _entry(
            "GP Batteries", "CR2016", 90.0, 2.0, "Standard continuous load",
            "Standard continuous discharge to 2.0 V at 20°C",
            "https://www.gpbatteries.com/",
            temp_c=20.0,
        ),
        _entry(
            "GP Batteries", "CR2025", 160.0, 2.0, "Standard continuous load",
            "Standard continuous discharge to 2.0 V at 20°C",
            "https://www.gpbatteries.com/",
            temp_c=20.0,
        ),
        _entry(
            "GP Batteries", "CR2032", 220.0, 2.0, "15 kΩ continuous (~0.2 mA)",
            "15 kΩ continuous discharge to 2.0 V at 20°C (varies 210–220 mAh by revision)",
            "https://www.gpbatteries.com/",
            temp_c=20.0,
        ),
        _entry(
            "GP Batteries", "CR2450", 610.0, 2.0, "Standard continuous load",
            "Standard continuous discharge to 2.0 V at 20°C",
            "https://www.gpbatteries.com/",
            temp_c=20.0,
        ),
        # --- Sony (Historical) ---
        _entry(
            "Sony (Historical)", "CR2032", 220.0, 2.0, "15 kΩ continuous (~0.2 mA)",
            "Historical Sony coin-cell line acquired by Murata Energy Device",
            "https://www.murata.com/en-global/products/batteries/coin",
            temp_c=23.0,
            notes="Sony's battery business transferred to Murata; verify revision against Murata datasheets.",
        ),
        # --- Custom Manufacturer ---
        _entry(
            "Custom Manufacturer", "Custom battery", 220.0, 2.0, "User-defined",
            "Import a CSV/JSON discharge curve or select an illustrative generic profile",
            "",
            temp_c=25.0,
            source="User-Defined / Custom Import",
            notes="Placeholder entry for custom chemistries, capacities, and imported lab measurements.",
        ),
    ]


class BatteryDatabase:
    """In-memory + disk-backed catalog of coin-cell models and discharge profiles."""

    def __init__(
        self,
        bundled_profiles_dir: Path | None = None,
        user_profiles_dir: Path | None = None,
    ) -> None:
        self._bundled_dir = bundled_profiles_dir or PROFILES_DIR
        self._user_dir = user_profiles_dir or USER_PROFILES_DIR
        self._entries: list[BatteryEntry] = _build_initial_catalog()
        self._generic_profiles: list[DischargeProfile] = []
        self._user_profiles: list[DischargeProfile] = []
        self.reload_profiles()

    def reload_profiles(self) -> None:
        """Scan bundled and user profile directories and attach matching curves."""
        self._generic_profiles.clear()
        self._user_profiles.clear()
        for entry in self._entries:
            entry.profiles.clear()

        self._load_dir(self._bundled_dir, is_bundled=True)
        self._load_dir(self._user_dir, is_bundled=False)

    def _load_dir(self, directory: Path, is_bundled: bool) -> None:
        if not directory.exists():
            return
        for file_path in sorted(directory.iterdir()):
            if file_path.suffix.lower() not in (".json", ".csv"):
                continue
            try:
                profile = ProfileManager.load_profile(file_path)
            except ProfileValidationError as exc:
                logger.warning("Skipping invalid profile %s: %s", file_path, exc)
                continue
            if profile.is_generic or profile.verification_status == VerificationStatus.ILLUSTRATIVE_GENERIC:
                self._generic_profiles.append(profile)
            else:
                self._user_profiles.append(profile)
                self._attach_to_matching_entry(profile)
            if not is_bundled and profile.is_generic:
                self._user_profiles.append(profile)

    def _attach_to_matching_entry(self, profile: DischargeProfile) -> None:
        for entry in self._entries:
            if (
                entry.manufacturer.lower() == profile.manufacturer.lower()
                and entry.model.lower() == profile.battery_model.lower()
            ):
                entry.profiles.append(profile)
                if profile.verification_status == VerificationStatus.VERIFIED_DATASHEET:
                    entry.verification_status = VerificationStatus.VERIFIED_DATASHEET
                elif entry.verification_status == VerificationStatus.UNAVAILABLE:
                    entry.verification_status = profile.verification_status

    def get_manufacturers(self) -> list[str]:
        """Return ordered list of manufacturers."""
        seen: list[str] = []
        for entry in self._entries:
            if entry.manufacturer not in seen:
                seen.append(entry.manufacturer)
        return seen

    def get_models(self, manufacturer: str) -> list[BatteryEntry]:
        """Return battery entries for a given manufacturer."""
        return [e for e in self._entries if e.manufacturer == manufacturer]

    def get_entry(self, manufacturer: str, model: str) -> Optional[BatteryEntry]:
        for entry in self._entries:
            if entry.manufacturer == manufacturer and entry.model == model:
                return entry
        return None

    def get_profiles_for_entry(self, entry: BatteryEntry, include_generic: bool = True) -> list[DischargeProfile]:
        """Return profiles attached to the battery entry plus optionally generic illustrative curves."""
        result = list(entry.profiles)
        if include_generic:
            # Show matching model generic curves first, then remaining generic curves
            matching = [p for p in self._generic_profiles if p.battery_model.lower() == entry.model.lower()]
            others = [p for p in self._generic_profiles if p.battery_model.lower() != entry.model.lower()]
            result.extend(matching)
            result.extend(others)
        return result

    def get_all_profiles(self) -> list[DischargeProfile]:
        """Return all loaded profiles (verified, user-imported, and generic illustrative)."""
        seen: dict[str, DischargeProfile] = {}
        for p in self._user_profiles + self._generic_profiles:
            seen[p.profile_id] = p
        return list(seen.values())

    def get_generic_profiles(self) -> list[DischargeProfile]:
        return list(self._generic_profiles)

    def import_and_save_profile(self, source_path: Path | str) -> DischargeProfile:
        """Import a CSV/JSON profile, validate it, and save a normalized JSON copy locally."""
        profile = ProfileManager.load_profile(source_path)
        self._user_dir.mkdir(parents=True, exist_ok=True)
        dest = self._user_dir / f"{profile.profile_id}.json"
        ProfileManager.export_profile(profile, dest)
        profile.source_file = str(dest)
        self.register_profile(profile)
        logger.info("Imported and saved profile '%s' to %s", profile.profile_id, dest)
        return profile

    def save_profile_metadata(self, profile: DischargeProfile) -> Path:
        """Persist edits to a profile in the user profiles directory."""
        self._user_dir.mkdir(parents=True, exist_ok=True)
        dest = self._user_dir / f"{profile.profile_id}.json"
        ProfileManager.export_profile(profile, dest)
        profile.source_file = str(dest)
        self.reload_profiles()
        return dest

    def register_profile(self, profile: DischargeProfile) -> None:
        """Register a validated profile in memory immediately."""
        ProfileManager.validate_profile(profile)
        if profile.is_generic or profile.verification_status == VerificationStatus.ILLUSTRATIVE_GENERIC:
            self._generic_profiles = [p for p in self._generic_profiles if p.profile_id != profile.profile_id]
            self._generic_profiles.append(profile)
        else:
            self._user_profiles = [p for p in self._user_profiles if p.profile_id != profile.profile_id]
            self._user_profiles.append(profile)
            for entry in self._entries:
                entry.profiles = [p for p in entry.profiles if p.profile_id != profile.profile_id]
            for p in self._user_profiles:
                self._attach_to_matching_entry(p)
