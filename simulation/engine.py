"""Pure-Python simulation engine decoupled from Qt and GUI widgets.

Accuracy levels implemented:
1. Fixed-voltage supply (Manual mode).
2. Time-compressed discharge curve (Time-Based mode — accelerated voltage-profile test,
   NOT a prediction of real battery lifetime).
3. Current-aware capacity model (Capacity-Based mode — approximation integrating I(t)dt
   without load-dependent internal-resistance voltage sag unless a validated future
   BatteryModelHook is explicitly provided).
"""

from __future__ import annotations

import math
import time
from typing import Callable, Optional

from battery.models import DischargeProfile
from battery.profile_manager import NormalizedCurve, ProfileManager
from config.settings import PPK2_MAX_VOLTAGE_MV, PPK2_MIN_VOLTAGE_MV
from hardware.base import VoltageLimits, VoltageValidationError
from simulation.models import (
    BatteryModelHook,
    SimulationConfig,
    SimulationMode,
    SimulationSnapshot,
)
from simulation.state_machine import SimulationState, SimulationStateMachine


class SimulationEngine:
    """Deterministic simulation logic with monotonic timing and charge integration."""

    def __init__(
        self,
        clock: Callable[[], float] | None = None,
        battery_model_hook: Optional[BatteryModelHook] = None,
    ) -> None:
        self._clock = clock or time.monotonic
        self._model_hook = battery_model_hook
        self._fsm = SimulationStateMachine(SimulationState.DISCONNECTED)
        self._config = SimulationConfig()
        self._profile: Optional[DischargeProfile] = None
        self._curve: Optional[NormalizedCurve] = None
        self._is_simulated_hw = False

        # Timing trackers (monotonic seconds)
        self._run_started_mono: Optional[float] = None
        self._segment_started_mono: Optional[float] = None
        self._accumulated_active_s: float = 0.0
        self._last_sample_mono: Optional[float] = None
        self._last_current_ma: Optional[float] = None

        # Measurement statistics
        self._last_current_ua: float = 0.0
        self._sum_current_ua: float = 0.0
        self._sample_count: int = 0
        self._peak_current_ua: float = 0.0

        # Capacity & output trackers
        self._consumed_capacity_mah: float = 0.0
        self._current_soc_percent: float = 100.0
        self._current_target_mv: Optional[int] = None
        self._current_ocv_v: Optional[float] = None
        self._cutoff_reached: bool = False
        self._status_note: str = ""

    @property
    def state_machine(self) -> SimulationStateMachine:
        return self._fsm

    @property
    def state(self) -> SimulationState:
        return self._fsm.state

    @property
    def config(self) -> SimulationConfig:
        return self._config

    @property
    def profile(self) -> Optional[DischargeProfile]:
        return self._profile

    @property
    def normalized_curve(self) -> Optional[NormalizedCurve]:
        return self._curve

    def set_connected(self, connected: bool, is_mock: bool = False) -> None:
        self._is_simulated_hw = is_mock
        if not connected:
            self._segment_started_mono = None
            self._fsm.transition(SimulationState.DISCONNECTED)
            self._status_note = "Disconnected"
            return
        if self._fsm.state == SimulationState.DISCONNECTED:
            self._fsm.transition(SimulationState.IDLE)
            self._update_ready_state()

    def set_profile(self, profile: Optional[DischargeProfile]) -> None:
        if not self._fsm.can_change_battery:
            raise RuntimeError("Cannot change battery or profile while simulation is active.")
        if profile is None:
            self._profile = None
            self._curve = None
        else:
            self._curve = ProfileManager.normalize(profile)
            self._profile = profile
        self._update_ready_state()

    def configure(self, config: SimulationConfig) -> None:
        if self._fsm.is_active:
            raise RuntimeError("Cannot reconfigure simulation parameters while active.")
        if config.mode == SimulationMode.TIME_BASED and config.duration_seconds <= 0:
            raise ValueError("Simulation duration must be greater than 0 seconds.")
        if not (0.0 <= config.initial_soc_percent <= 100.0):
            raise ValueError("Initial state of charge must be between 0% and 100%.")
        if config.effective_capacity_mah <= 0:
            raise ValueError("Effective battery capacity must be greater than 0 mAh.")
        if config.voltage_update_interval_ms < 100:
            raise ValueError("Voltage update interval must be at least 100 ms.")
        if not (PPK2_MIN_VOLTAGE_MV <= config.dut_min_voltage_mv < config.dut_max_voltage_mv <= PPK2_MAX_VOLTAGE_MV):
            raise VoltageValidationError(
                f"Configured DUT limits ({config.dut_min_voltage_mv}–{config.dut_max_voltage_mv} mV) "
                f"must lie inside PPK2 range ({PPK2_MIN_VOLTAGE_MV}–{PPK2_MAX_VOLTAGE_MV} mV)."
            )
        self._config = config
        self._update_ready_state()

    def _update_ready_state(self) -> None:
        if not self._fsm.is_connected or self._fsm.is_active:
            return
        if self._config.mode == SimulationMode.MANUAL:
            if self._fsm.can_transition(SimulationState.READY):
                self._fsm.transition(SimulationState.READY)
            return
        if self._curve is not None:
            if self._fsm.can_transition(SimulationState.READY):
                self._fsm.transition(SimulationState.READY)
        else:
            if self._fsm.can_transition(SimulationState.IDLE):
                self._fsm.transition(SimulationState.IDLE)

    def _voltage_limits(self) -> VoltageLimits:
        return VoltageLimits(
            dut_min_mv=self._config.dut_min_voltage_mv,
            dut_max_mv=self._config.dut_max_voltage_mv,
        )

    def _compute_voltage_mv_for_soc(self, soc_percent: float) -> tuple[int, float]:
        """Compute validated integer millivolts from SOC and active profile curve."""
        if self._curve is None:
            raise RuntimeError("No discharge profile loaded.")
        ocv_v = self._curve.voltage_at_soc(
            soc_percent,
            allow_extrapolation=self._config.allow_extrapolation,
        )
        terminal_v = ocv_v
        if self._model_hook is not None:
            terminal_v = self._model_hook.adjust_terminal_voltage_v(
                ocv_v=ocv_v,
                soc_percent=soc_percent,
                load_current_ma=self._last_current_ua / 1000.0,
                temperature_c=self._config.temperature_c,
            )
        mv = int(round(terminal_v * 1000.0))
        validated_mv = self._voltage_limits().validate(mv)
        return validated_mv, ocv_v

    def validate_before_start(self) -> int:
        """Validate all preconditions and return initial output voltage in mV."""
        if not self._fsm.is_connected:
            raise RuntimeError("Cannot start simulation without a connected PPK2 (or mock).")
        if self._config.mode == SimulationMode.MANUAL:
            raise RuntimeError("Switch to Time-Based or Capacity-Based mode to start an automated simulation.")
        if self._curve is None or self._profile is None:
            raise RuntimeError("Select or import a battery discharge profile before starting.")
        if self._config.mode == SimulationMode.TIME_BASED and self._config.duration_seconds <= 0:
            raise ValueError("Simulation duration must be greater than zero.")
        if not (0.0 < self._config.initial_soc_percent <= 100.0):
            raise ValueError("Starting battery percentage must be in (0%, 100%].")

        # Validate both initial and cutoff voltage points lie safely within limits
        initial_mv, _ = self._compute_voltage_mv_for_soc(self._config.initial_soc_percent)
        return initial_mv

    def start(self) -> int:
        """Initialize and start a simulation run. Returns initial target voltage (mV)."""
        initial_mv = self.validate_before_start()
        now = self._clock()
        self._run_started_mono = now
        self._segment_started_mono = now
        self._accumulated_active_s = 0.0
        self._last_sample_mono = None
        self._last_current_ma = None

        self._last_current_ua = 0.0
        self._sum_current_ua = 0.0
        self._sample_count = 0
        self._peak_current_ua = 0.0

        self._consumed_capacity_mah = 0.0
        self._current_soc_percent = self._config.initial_soc_percent
        self._cutoff_reached = False

        target_mv, ocv_v = self._compute_voltage_mv_for_soc(self._current_soc_percent)
        self._current_target_mv = target_mv
        self._current_ocv_v = ocv_v
        self._fsm.transition(SimulationState.RUNNING)
        if self._config.mode == SimulationMode.TIME_BASED:
            self._status_note = "Accelerated voltage-profile test (not a real lifetime prediction)"
        else:
            self._status_note = "Capacity-based SOC approximation (no R_internal sag unless modeled)"
        return initial_mv

    def pause(self) -> None:
        """Freeze discharge progress and active timer while keeping current output voltage."""
        if not self._fsm.can_pause:
            raise RuntimeError(f"Cannot pause from state {self._fsm.state.value}.")
        now = self._clock()
        if self._segment_started_mono is not None:
            self._accumulated_active_s += max(0.0, now - self._segment_started_mono)
        self._segment_started_mono = None
        self._last_sample_mono = None
        self._last_current_ma = None
        self._fsm.transition(SimulationState.PAUSED)
        self._status_note = "PAUSED — voltage held, current monitoring continues"

    def resume(self) -> None:
        """Resume simulation seamlessly from the paused position."""
        if not self._fsm.can_resume:
            raise RuntimeError(f"Cannot resume from state {self._fsm.state.value}.")
        now = self._clock()
        self._segment_started_mono = now
        self._last_sample_mono = None
        self._last_current_ma = None
        self._fsm.transition(SimulationState.RUNNING)
        self._status_note = "Resumed simulation"

    def stop(self, reason: str = "Stopped by user") -> None:
        """Stop active simulation cleanly."""
        if self._fsm.state == SimulationState.RUNNING and self._segment_started_mono is not None:
            self._accumulated_active_s += max(0.0, self._clock() - self._segment_started_mono)
        self._segment_started_mono = None
        self._last_sample_mono = None
        self._last_current_ma = None
        if self._fsm.can_transition(SimulationState.STOPPED):
            self._fsm.transition(SimulationState.STOPPED)
        self._status_note = reason

    def restart(self) -> int:
        """Restart simulation from configured starting state."""
        if self._fsm.is_active:
            self.stop("Restarting simulation")
        return self.start()

    def reset_for_new_session(self) -> None:
        """Reset telemetry and return to READY/IDLE so settings can be updated for a new session."""
        if self._fsm.is_active:
            self.stop("Reset for new session")
        self._run_started_mono = None
        self._segment_started_mono = None
        self._accumulated_active_s = 0.0
        self._last_sample_mono = None
        self._last_current_ma = None
        self._last_current_ua = 0.0
        self._sum_current_ua = 0.0
        self._sample_count = 0
        self._peak_current_ua = 0.0
        self._consumed_capacity_mah = 0.0
        self._current_soc_percent = self._config.initial_soc_percent
        self._cutoff_reached = False
        self._status_note = "Ready — adjust settings or battery, then click Start."
        self._update_ready_state()

    def mark_error(self, message: str) -> None:
        """Move to ERROR state on hardware or communication fault."""
        if self._fsm.state == SimulationState.RUNNING and self._segment_started_mono is not None:
            self._accumulated_active_s += max(0.0, self._clock() - self._segment_started_mono)
        self._segment_started_mono = None
        self._last_sample_mono = None
        self._last_current_ma = None
        self._fsm.transition(SimulationState.ERROR)
        self._status_note = message

    def record_manual_voltage(self, voltage_mv: int) -> None:
        """Track manual voltage setpoint when not running an automated simulation."""
        if not self._fsm.can_manual_control:
            raise RuntimeError("Manual voltage control is disabled while an automatic simulation is active.")
        self._current_target_mv = self._voltage_limits().validate(voltage_mv)
        self._current_ocv_v = self._current_target_mv / 1000.0

    def ingest_measurement(self, current_ua: float, timestamp_mono: float | None = None) -> None:
        """Ingest a measured current value (uA) and integrate capacity when RUNNING.

        Uses trapezoidal integration against actual monotonic measurement timestamps:
            Q_used (mAh) = integral I(mA) dt(hours)
        """
        if not math.isfinite(current_ua):
            return
        now = self._clock() if timestamp_mono is None else timestamp_mono
        self._last_current_ua = float(current_ua)

        # Preserve run statistics (avg, peak, consumed mAh) once STOPPED / COMPLETED / ERROR.
        # Only accumulate statistics while a run is active (or idle/ready in manual monitoring).
        if self._fsm.state in (
            SimulationState.STOPPED,
            SimulationState.COMPLETED,
            SimulationState.ERROR,
        ):
            return

        self._sum_current_ua += float(current_ua)
        self._sample_count += 1
        if float(current_ua) > self._peak_current_ua:
            self._peak_current_ua = float(current_ua)

        current_ma = float(current_ua) / 1000.0

        # Always accumulate charge while RUNNING (including Time-Based for telemetry)
        if self._fsm.state == SimulationState.RUNNING:
            if self._last_sample_mono is not None and self._last_current_ma is not None:
                dt_s = now - self._last_sample_mono
                if dt_s > 0.0:
                    dt_h = dt_s / 3600.0
                    avg_ma = 0.5 * (self._last_current_ma + current_ma)
                    # Only integrate positive consumed current (ignore tiny ADC noise below 0)
                    delta_mah = max(0.0, avg_ma) * dt_h
                    self._consumed_capacity_mah += delta_mah
            self._last_sample_mono = now
            self._last_current_ma = current_ma

    def active_elapsed_seconds(self) -> float:
        """Monotonic elapsed time excluding all paused intervals."""
        total = self._accumulated_active_s
        if self._fsm.state == SimulationState.RUNNING and self._segment_started_mono is not None:
            total += max(0.0, self._clock() - self._segment_started_mono)
        return total

    def step(self) -> Optional[int]:
        """Advance simulation state and return new target voltage in mV (or None if unchanged/inactive)."""
        if self._fsm.state != SimulationState.RUNNING:
            return None

        elapsed_s = self.active_elapsed_seconds()
        start_soc = self._config.initial_soc_percent

        if self._config.mode == SimulationMode.TIME_BASED:
            duration_s = self._config.duration_seconds
            fraction = min(1.0, elapsed_s / duration_s)
            soc = max(0.0, start_soc * (1.0 - fraction))
            self._current_soc_percent = soc
            target_mv, ocv_v = self._compute_voltage_mv_for_soc(soc)
            self._current_target_mv = target_mv
            self._current_ocv_v = ocv_v

            if ocv_v <= self._config.cutoff_voltage_v + 1e-9 and fraction >= 0.999:
                self._cutoff_reached = True
            if fraction >= 1.0:
                self._accumulated_active_s = duration_s
                self._segment_started_mono = None
                self._cutoff_reached = True
                self._fsm.transition(SimulationState.COMPLETED)
                self._status_note = "Simulation completed"
            return target_mv

        if self._config.mode == SimulationMode.CAPACITY_BASED:
            c_eff = self._config.effective_capacity_mah
            # SOC (%) = initial_soc - 100 * (Q_used / C_effective)
            soc_raw = start_soc - 100.0 * (self._consumed_capacity_mah / c_eff)
            soc = max(0.0, min(100.0, soc_raw))
            self._current_soc_percent = soc
            target_mv, ocv_v = self._compute_voltage_mv_for_soc(soc)
            self._current_target_mv = target_mv
            self._current_ocv_v = ocv_v

            if ocv_v <= self._config.cutoff_voltage_v + 1e-9 or soc <= 0.0:
                self._cutoff_reached = True
                if self._segment_started_mono is not None:
                    self._accumulated_active_s += max(0.0, self._clock() - self._segment_started_mono)
                self._segment_started_mono = None
                self._fsm.transition(SimulationState.COMPLETED)
                self._status_note = f"Cutoff reached ({self._config.cutoff_voltage_v:.2f} V)"
            return target_mv

        return None

    def snapshot(self) -> SimulationSnapshot:
        """Return an immutable snapshot for UI rendering and session logging."""
        elapsed_active = self.active_elapsed_seconds()
        wall_elapsed = (
            0.0 if self._run_started_mono is None else max(0.0, self._clock() - self._run_started_mono)
        )
        start_soc = max(1e-6, self._config.initial_soc_percent)
        remaining_s: Optional[float] = None
        if self._config.mode == SimulationMode.TIME_BASED:
            remaining_s = max(0.0, self._config.duration_seconds - elapsed_active)
            progress = min(100.0, max(0.0, (elapsed_active / self._config.duration_seconds) * 100.0))
        elif self._config.mode == SimulationMode.CAPACITY_BASED:
            progress = min(100.0, max(0.0, ((start_soc - self._current_soc_percent) / start_soc) * 100.0))
        else:
            progress = 0.0

        avg_ua = self._sum_current_ua / self._sample_count if self._sample_count > 0 else 0.0
        remaining_mah = max(
            0.0,
            self._config.effective_capacity_mah * (self._current_soc_percent / 100.0),
        )

        return SimulationSnapshot(
            state=self._fsm.state,
            mode=self._config.mode,
            elapsed_active_s=elapsed_active,
            remaining_s=remaining_s,
            wall_elapsed_s=wall_elapsed,
            progress_percent=progress,
            soc_percent=self._current_soc_percent,
            target_voltage_mv=self._current_target_mv,
            ocv_voltage_v=self._current_ocv_v,
            measured_current_ua=self._last_current_ua,
            avg_current_ua=avg_ua,
            peak_current_ua=self._peak_current_ua,
            consumed_capacity_mah=self._consumed_capacity_mah,
            remaining_capacity_mah=remaining_mah,
            effective_capacity_mah=self._config.effective_capacity_mah,
            cutoff_reached=self._cutoff_reached,
            is_simulated_hardware=self._is_simulated_hw,
            status_note=self._status_note,
        )
