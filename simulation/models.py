"""Simulation mode definitions, configuration, snapshots, and extensibility hooks."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Optional, Protocol

from simulation.state_machine import SimulationState


class SimulationMode(str, Enum):
    """Supported operating modes."""

    TIME_BASED = "Time-Based Discharge"
    CAPACITY_BASED = "Capacity-Based Simulation"
    MANUAL = "Manual Voltage Control"


DEFAULT_DURATION_PRESETS_SECONDS: tuple[tuple[str, float], ...] = (
    ("1 minute", 60.0),
    ("5 minutes", 5 * 60.0),
    ("15 minutes", 15 * 60.0),
    ("30 minutes", 30 * 60.0),
    ("1 hour", 3600.0),
    ("6 hours", 6 * 3600.0),
    ("24 hours", 24 * 3600.0),
)


class BatteryModelHook(Protocol):
    """Extension hook for future electrochemical battery models.

    Future implementations may compute:
        V_terminal = V_OCV(SOC) - I_load * R_internal(SOC, temperature)

    Rapid closed-loop voltage updates are intentionally NOT enabled by default
    until PPK2 command latency, output response, stability, and measurement
    synchronization are validated experimentally.
    """

    def adjust_terminal_voltage_v(
        self,
        ocv_v: float,
        soc_percent: float,
        load_current_ma: float,
        temperature_c: float,
    ) -> float: ...


@dataclass
class SimulationConfig:
    """Validated parameters for a single simulation run."""

    mode: SimulationMode = SimulationMode.TIME_BASED
    duration_seconds: float = 30 * 60.0
    initial_soc_percent: float = 100.0
    effective_capacity_mah: float = 220.0
    nominal_capacity_mah: float = 220.0
    cutoff_voltage_v: float = 2.0
    voltage_update_interval_ms: int = 500
    allow_extrapolation: bool = False
    dut_min_voltage_mv: int = 1800
    dut_max_voltage_mv: int = 3600
    disable_dut_on_stop: bool = True
    temperature_c: float = 23.0


@dataclass(frozen=True)
class SimulationSnapshot:
    """Immutable telemetry snapshot emitted by the SimulationEngine."""

    state: SimulationState
    mode: SimulationMode
    elapsed_active_s: float
    remaining_s: Optional[float]
    wall_elapsed_s: float
    progress_percent: float
    soc_percent: float
    target_voltage_mv: Optional[int]
    ocv_voltage_v: Optional[float]
    measured_current_ua: float
    avg_current_ua: float
    peak_current_ua: float
    consumed_capacity_mah: float
    remaining_capacity_mah: float
    effective_capacity_mah: float
    cutoff_reached: bool
    is_simulated_hardware: bool
    status_note: str = ""
