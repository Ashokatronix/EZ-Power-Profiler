"""Optional dynamic internal-resistance model (REQ-SIM-009) and battery-life estimator (REQ-SIM-010)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


@dataclass
class InternalResistanceModel:
    """Equivalent-circuit coin-cell voltage sag model (opt-in, disabled by default).

        V_terminal = V_OCV(SOC) - I_load(A) * R_internal(SOC, temperature)

    WARNING: Do not enable rapid closed-loop voltage updates on physical PPK2 hardware
    until command latency, output settling response, and stability are validated on an
    oscilloscope.
    """

    r_base_ohm: float = 15.0
    r_eol_multiplier: float = 3.0
    temp_ref_c: float = 23.0
    temp_coeff_per_c: float = 0.025  # ~2.5% higher R_int per °C below reference

    def resistance_ohm(self, soc_percent: float, temperature_c: float) -> float:
        soc = max(0.0, min(100.0, float(soc_percent)))
        # R_int rises steeply below 25% SOC on typical Li/MnO2 coin cells
        eol_fraction = ((100.0 - soc) / 100.0) ** 2
        r_soc = self.r_base_ohm * (1.0 + (self.r_eol_multiplier - 1.0) * eol_fraction)
        dt = max(-40.0, min(50.0, self.temp_ref_c - float(temperature_c)))
        temp_factor = max(0.5, 1.0 + self.temp_coeff_per_c * dt)
        return r_soc * temp_factor

    def adjust_terminal_voltage_v(
        self,
        ocv_v: float,
        soc_percent: float,
        load_current_ma: float,
        temperature_c: float,
    ) -> float:
        r_ohm = self.resistance_ohm(soc_percent, temperature_c)
        sag_v = max(0.0, float(load_current_ma)) * 1e-3 * r_ohm
        return float(ocv_v) - sag_v


@dataclass(frozen=True)
class BatteryLifeEstimate:
    """Projected battery runtime accounting for average current and annual self-discharge."""

    hours: Optional[float]
    days: Optional[float]
    months: Optional[float]
    years: Optional[float]
    self_discharge_ua: float
    total_effective_ua: float

    def format_human(self) -> str:
        if self.hours is None or self.hours <= 0:
            return "--"
        if self.hours < 48.0:
            return f"{self.hours:.1f} h"
        if self.days is not None and self.days < 60.0:
            return f"{self.days:.1f} days"
        if self.months is not None and self.months < 24.0:
            return f"{self.months:.1f} months"
        return f"{self.years:.2f} years" if self.years is not None else "--"


def estimate_battery_life(
    effective_capacity_mah: float,
    avg_current_ua: float,
    self_discharge_pct_per_year: float = 1.0,
) -> BatteryLifeEstimate:
    """Estimate coin-cell runtime from capacity, average load current, and self-discharge.

    Note: Illustrative first-order estimate only; does not model pulse-driven capacity
    derating or temperature-dependent internal-resistance cutoff.
    """
    cap_mah = max(0.0, float(effective_capacity_mah))
    load_ua = max(0.0, float(avg_current_ua))
    sd_pct = max(0.0, min(50.0, float(self_discharge_pct_per_year)))
    hours_per_year = 365.25 * 24.0
    self_discharge_ua = (cap_mah * 1000.0 * (sd_pct / 100.0)) / hours_per_year
    total_ua = load_ua + self_discharge_ua
    if cap_mah <= 0.0 or total_ua <= 1e-6:
        return BatteryLifeEstimate(None, None, None, None, self_discharge_ua, total_ua)
    hours = (cap_mah * 1000.0) / total_ua
    days = hours / 24.0
    months = days / 30.4375
    years = days / 365.25
    return BatteryLifeEstimate(hours, days, months, years, self_discharge_ua, total_ua)
