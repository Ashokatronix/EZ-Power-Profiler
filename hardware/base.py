"""Hardware abstraction layer for programmable power supplies and PPK2."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional

from config.settings import PPK2_MAX_VOLTAGE_MV, PPK2_MIN_VOLTAGE_MV


class HardwareError(Exception):
    """Base exception for hardware communication or control errors."""


class HardwareNotConnectedError(HardwareError):
    """Raised when an operation requires an active hardware connection."""


class HardwareDisconnectedError(HardwareError):
    """Raised when the hardware unexpectedly disconnects."""


class VoltageValidationError(ValueError):
    """Raised when a requested voltage violates PPK2 or DUT safety limits."""


@dataclass(frozen=True)
class SerialPortInfo:
    """Metadata describing a serial port candidate."""

    port: str
    description: str
    hwid: str = ""
    is_ppk2: bool = False

    def display_label(self) -> str:
        tag = " [PPK2]" if self.is_ppk2 else ""
        if self.description and self.description != "n/a":
            return f"{self.port} — {self.description}{tag}"
        return f"{self.port}{tag}"


@dataclass(frozen=True)
class VoltageLimits:
    """Validated voltage bounds in millivolts."""

    dut_min_mv: int = PPK2_MIN_VOLTAGE_MV
    dut_max_mv: int = PPK2_MAX_VOLTAGE_MV
    hw_min_mv: int = PPK2_MIN_VOLTAGE_MV
    hw_max_mv: int = PPK2_MAX_VOLTAGE_MV

    @property
    def effective_min_mv(self) -> int:
        return max(self.hw_min_mv, self.dut_min_mv)

    @property
    def effective_max_mv(self) -> int:
        return min(self.hw_max_mv, self.dut_max_mv)

    def validate(self, voltage_mv: int) -> int:
        """Strictly validate a requested voltage without silently substituting."""
        if not isinstance(voltage_mv, (int, float)) or isinstance(voltage_mv, bool):
            raise VoltageValidationError(f"Voltage must be numeric, got {type(voltage_mv).__name__}.")
        if voltage_mv != int(voltage_mv):
            # Reject fractional millivolts? Allow rounding only? Better to enforce int mV strictly.
            raise VoltageValidationError(
                f"Voltage must be an integer number of millivolts, got {voltage_mv} mV."
            )
        mv = int(voltage_mv)
        if mv < self.hw_min_mv or mv > self.hw_max_mv:
            raise VoltageValidationError(
                f"Requested voltage {mv} mV is outside PPK2 supported range "
                f"({self.hw_min_mv}–{self.hw_max_mv} mV)."
            )
        if mv < self.dut_min_mv or mv > self.dut_max_mv:
            raise VoltageValidationError(
                f"Requested voltage {mv} mV is outside configured DUT limits "
                f"({self.dut_min_mv}–{self.dut_max_mv} mV)."
            )
        return mv


@dataclass(frozen=True)
class MeasurementBatch:
    """Current measurement batch acquired from the power profiler."""

    timestamp_monotonic: float
    wall_time_iso: str
    samples_ua: tuple[float, ...]
    mean_current_ua: float
    min_current_ua: float
    max_current_ua: float
    sample_count: int
    voltage_setpoint_mv: Optional[int]
    dut_power_on: bool
    is_simulated: bool = False
    digital_samples: tuple[int, ...] = ()
    sample_rate_hz: float = 0.0
    samples_ua_np: Any = None                  # Optional np.ndarray[float64] (fast zero-copy path)
    digital_samples_np: Any = None             # Optional np.ndarray[uint8] (fast zero-copy path)
    sample_start_index: Optional[int] = None   # Exact hardware crystal sample counter
    raw_meta: dict[str, str] = field(default_factory=dict)


@dataclass
class HardwareStatus:
    """Snapshot of the hardware controller state."""

    connected: bool = False
    port: str = ""
    mode: str = "NONE"
    voltage_setpoint_mv: Optional[int] = None
    dut_power_on: bool = False
    measuring: bool = False
    is_mock: bool = False
    backend_name: str = ""
    last_error: str = ""


class PowerSupplyController(ABC):
    """Abstract base class for PPK2 and future programmable power supplies."""

    @property
    @abstractmethod
    def is_mock(self) -> bool:
        """True if this controller emits synthetic/simulated measurements."""

    @property
    @abstractmethod
    def backend_name(self) -> str:
        """Human-readable name of the hardware backend."""

    @abstractmethod
    def list_serial_ports(self) -> list[SerialPortInfo]:
        """List available serial ports, marking detected devices."""

    @abstractmethod
    def detect_devices(self) -> list[str]:
        """Return ports of auto-detected compatible devices."""

    @abstractmethod
    def connect(self, port: str, voltage_limits: VoltageLimits | None = None) -> None:
        """Connect to the device without enabling DUT power."""

    @abstractmethod
    def disconnect(self) -> None:
        """Safely stop measurements, disable DUT power, and close connection."""

    @abstractmethod
    def use_source_meter(self) -> None:
        """Switch device into Source Meter mode."""

    def use_ampere_meter(self) -> None:
        """Switch device into Ampere Meter mode (inline measurement with external supply)."""
        raise NotImplementedError(f"{self.backend_name} does not support Ampere Meter mode.")

    def get_modifiers_info(self) -> dict[str, object]:
        """Return calibration / hardware metadata modifiers if supported."""
        return {}

    @abstractmethod
    def set_voltage_limits(self, limits: VoltageLimits) -> None:
        """Update active DUT safety voltage limits."""

    @abstractmethod
    def set_source_voltage(self, voltage_mv: int) -> int:
        """Validate and apply output voltage setpoint in mV. Never silently clamp."""

    @abstractmethod
    def set_dut_power(self, enabled: bool) -> None:
        """Explicitly enable or disable DUT power output."""

    @abstractmethod
    def emergency_power_off(self) -> None:
        """Immediately request DUT power-off and halt output."""

    @abstractmethod
    def start_measuring(self) -> None:
        """Start streaming current measurements."""

    @abstractmethod
    def stop_measuring(self) -> None:
        """Stop streaming current measurements."""

    @abstractmethod
    def read_measurements(self) -> Optional[MeasurementBatch]:
        """Read pending current samples, or None if no new samples arrived."""

    @abstractmethod
    def get_status(self) -> HardwareStatus:
        """Return current hardware status snapshot."""
