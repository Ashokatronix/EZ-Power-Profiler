"""Realistic mock PPK2 controller for hardware-free development and testing.

All measurements returned by MockPPK2Controller explicitly set `is_simulated=True`
and are labeled as simulated data in the GUI and session logs.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timezone
from typing import Optional

import numpy as np

from hardware.base import (
    HardwareDisconnectedError,
    HardwareError,
    HardwareNotConnectedError,
    HardwareStatus,
    MeasurementBatch,
    PowerSupplyController,
    SerialPortInfo,
    VoltageLimits,
)

logger = logging.getLogger(__name__)


class MockPPK2Controller(PowerSupplyController):
    """Simulates a Nordic PPK2 connected to a low-power BLE IoT device."""

    MOCK_PORT = "MOCK://PPK2-SIM"
    DEFAULT_SAMPLE_RATE_HZ = 100_000  # Matches real Nordic PPK2 (100 kS/s)

    def __init__(self, seed: int | None = None, sample_rate_hz: int = DEFAULT_SAMPLE_RATE_HZ) -> None:
        self._np_rng = np.random.default_rng(seed)
        self._target_sample_rate_hz = max(1000, int(sample_rate_hz))
        self._connected = False
        self._port = ""
        self._mode = "NONE"
        self._voltage_mv: Optional[int] = None
        self._dut_power_on = False
        self._measuring = False
        self._limits = VoltageLimits()
        self._last_error = ""
        self._last_read_mono = 0.0
        self._start_mono = time.monotonic()
        self._total_samples = 0

        # Fault-injection hooks for automated testing and UI verification
        self._fail_next_voltage = False
        self._simulate_disconnect = False
        self._base_sleep_ua = 4.5
        self._ble_tx_peak_ua = 8500.0
        self._ble_period_s = 1.0
        self._ble_pulse_s = 0.008

    @property
    def is_mock(self) -> bool:
        return True

    @property
    def backend_name(self) -> str:
        return "Mock PPK2 (SIMULATED)"

    def inject_disconnect(self) -> None:
        """Simulate an unexpected USB disconnection on the next hardware operation."""
        self._simulate_disconnect = True

    def inject_voltage_error(self) -> None:
        """Simulate a failure accepting the next set_source_voltage command."""
        self._fail_next_voltage = True

    def clear_faults(self) -> None:
        self._simulate_disconnect = False
        self._fail_next_voltage = False

    def set_synthetic_load(
        self,
        sleep_ua: float = 4.5,
        tx_peak_ua: float = 8500.0,
        period_s: float = 1.0,
    ) -> None:
        """Configure synthetic BLE IoT current draw profile."""
        self._base_sleep_ua = max(0.0, float(sleep_ua))
        self._ble_tx_peak_ua = max(0.0, float(tx_peak_ua))
        self._ble_period_s = max(0.05, float(period_s))

    def _require_connected(self) -> None:
        if self._simulate_disconnect:
            self._connected = False
            self._measuring = False
            self._dut_power_on = False
            self._simulate_disconnect = False
            self._last_error = "Simulated USB disconnection detected."
            raise HardwareDisconnectedError(self._last_error)
        if not self._connected:
            raise HardwareNotConnectedError("Mock PPK2 is not connected.")

    def list_serial_ports(self) -> list[SerialPortInfo]:
        return [
            SerialPortInfo(
                port=self.MOCK_PORT,
                description="Simulated Nordic PPK2 (Synthetic BLE Load)",
                hwid="MOCK:0001",
                is_ppk2=True,
            )
        ]

    def detect_devices(self) -> list[str]:
        return [self.MOCK_PORT]

    def connect(self, port: str, voltage_limits: VoltageLimits | None = None) -> None:
        if voltage_limits is not None:
            self._limits = voltage_limits
        self._simulate_disconnect = False
        self._connected = True
        self._port = port or self.MOCK_PORT
        self._mode = "NONE"
        self._voltage_mv = None
        self._dut_power_on = False  # SAFETY: never auto-enable DUT power on connect
        self._measuring = False
        self._last_error = ""
        self._start_mono = time.monotonic()
        self._last_read_mono = self._start_mono
        logger.info("Connected to Mock PPK2 on %s (DUT power OFF)", self._port)

    def disconnect(self) -> None:
        self._measuring = False
        self._dut_power_on = False
        self._connected = False
        self._mode = "NONE"
        self._voltage_mv = None
        logger.info("Disconnected Mock PPK2 safely (DUT power OFF)")

    def use_source_meter(self) -> None:
        self._require_connected()
        self._mode = "SOURCE_METER"
        logger.info("Mock PPK2 switched to Source Meter mode")

    def use_ampere_meter(self) -> None:
        self._require_connected()
        self._mode = "AMPERE_MODE"
        self._dut_power_on = False
        logger.info("Mock PPK2 switched to Ampere Meter mode (SIMULATED external supply)")

    def get_modifiers_info(self) -> dict[str, object]:
        return {
            "HW": "MOCK-REV-1.0",
            "Calibrated": "SIMULATED",
            "R": {"0": 1031.64, "1": 101.65, "2": 10.15, "3": 0.94, "4": 0.043},
        }

    def set_voltage_limits(self, limits: VoltageLimits) -> None:
        self._limits = limits

    def set_source_voltage(self, voltage_mv: int) -> int:
        self._require_connected()
        validated_mv = self._limits.validate(voltage_mv)
        if self._mode != "SOURCE_METER":
            self.use_source_meter()
        if self._fail_next_voltage:
            self._fail_next_voltage = False
            self._last_error = "Simulated error: voltage command rejected by mock hardware."
            raise HardwareError(self._last_error)
        self._voltage_mv = validated_mv
        self._last_error = ""
        return validated_mv

    def set_dut_power(self, enabled: bool) -> None:
        self._require_connected()
        if enabled and self._voltage_mv is None:
            raise HardwareError("Set a valid source voltage before enabling DUT power.")
        self._dut_power_on = bool(enabled)
        logger.info("Mock PPK2 DUT power -> %s", "ON" if self._dut_power_on else "OFF")

    def emergency_power_off(self) -> None:
        self._dut_power_on = False
        self._measuring = False
        logger.warning("EMERGENCY POWER OFF executed on Mock PPK2")

    def start_measuring(self) -> None:
        self._require_connected()
        if self._mode != "SOURCE_METER":
            self.use_source_meter()
        self._measuring = True
        self._total_samples = 0
        self._last_read_mono = time.monotonic()

    def stop_measuring(self) -> None:
        self._measuring = False

    def read_measurements(self) -> Optional[MeasurementBatch]:
        if not self._connected or not self._measuring:
            return None
        if self._simulate_disconnect:
            self._require_connected()

        now = time.monotonic()
        elapsed = now - self._last_read_mono
        if elapsed < 0.015:
            return None
        self._last_read_mono = now

        # Match PPK2 100 kS/s using vectorized NumPy (cap slice to 0.1s so a pause doesn't allocate huge arrays)
        dt_clamped = min(elapsed, 0.1)
        sample_count = max(100, int(round(dt_clamped * self._target_sample_rate_hz)))
        actual_rate_hz = sample_count / max(1e-6, dt_clamped)

        if self._mode == "SOURCE_METER" and (not self._dut_power_on or self._voltage_mv is None):
            arr = np.maximum(0.0, self._np_rng.normal(0.05, 0.02, size=sample_count))
            dig = np.zeros(sample_count, dtype=np.uint8)
        else:
            ref_mv = self._voltage_mv if self._voltage_mv is not None else 3000
            v_factor = max(0.55, min(1.2, ref_mv / 3000.0))
            t_start = now - self._start_mono - dt_clamped
            t_vec = t_start + np.linspace(0.0, dt_clamped, sample_count, endpoint=False)
            phase = np.mod(t_vec, self._ble_period_s)
            # Crisp sub-millisecond BLE TX advertising bursts + periodic RTC wakeup pulses
            in_tx = phase < (self._ble_pulse_s + 0.012)
            in_rtc = (np.mod(t_vec, 0.10) < 0.001) & (~in_tx)

            arr = self._base_sleep_ua * v_factor + self._np_rng.normal(0.0, 0.8, size=sample_count)
            arr[in_rtc] += 180.0 * v_factor
            arr[in_tx] = self._ble_tx_peak_ua * v_factor + self._np_rng.normal(0.0, 260.0, size=int(np.count_nonzero(in_tx)))
            np.maximum(arr, 0.0, out=arr)

            dig = np.zeros(sample_count, dtype=np.uint8)
            dig[in_tx] |= (1 << 0) | (1 << 1)  # D0 = BLE TX, D1 = CPU active
            dig[in_rtc] |= (1 << 2)            # D2 = RTC/sensor wakeup

        mean_ua = float(np.mean(arr))
        min_ua = float(np.min(arr))
        max_ua = float(np.max(arr))
        # Keep tuple storage lean for large 100k slices by storing full arrays when <= 2500
        # or peak-preserving 2000-sample summary? Wait: return full tuple when <= 2500, or
        # downsample only for batch tuple while preserving exact mean/min/max/count/rate.
        if sample_count <= 2500:
            samples_tuple = tuple(arr.tolist())
            dig_tuple = tuple(int(x) for x in dig.tolist())
        else:
            # 1000-bucket min/max envelope keeps sub-ms TX spikes intact without Python tuple overhead
            buckets = 500
            step = sample_count // buckets
            trimmed = arr[: buckets * step].reshape(buckets, step)
            d_trim = dig[: buckets * step].reshape(buckets, step)
            env = np.empty(buckets * 2, dtype=np.float64)
            env[0::2] = trimmed.min(axis=1)
            env[1::2] = trimmed.max(axis=1)
            d_or = np.bitwise_or.reduce(d_trim, axis=1)
            d_env = np.repeat(d_or, 2)
            samples_tuple = tuple(env.tolist())
            dig_tuple = tuple(int(x) for x in d_env.tolist())

        start_idx = self._total_samples
        self._total_samples += sample_count
        return MeasurementBatch(
            timestamp_monotonic=now,
            wall_time_iso=datetime.now(timezone.utc).isoformat(),
            samples_ua=samples_tuple,
            mean_current_ua=mean_ua,
            min_current_ua=min_ua,
            max_current_ua=max_ua,
            sample_count=sample_count,
            voltage_setpoint_mv=self._voltage_mv,
            dut_power_on=self._dut_power_on or self._mode == "AMPERE_MODE",
            is_simulated=True,
            digital_samples=dig_tuple,
            sample_rate_hz=float(self._target_sample_rate_hz),
            samples_ua_np=arr,
            digital_samples_np=dig,
            sample_start_index=start_idx,
            raw_meta={"source": f"MockPPK2Controller ({self._target_sample_rate_hz / 1000.0:.1f} kS/s SIMULATED)"},
        )

    def get_status(self) -> HardwareStatus:
        return HardwareStatus(
            connected=self._connected,
            port=self._port,
            mode=self._mode,
            voltage_setpoint_mv=self._voltage_mv,
            dut_power_on=self._dut_power_on,
            measuring=self._measuring,
            is_mock=True,
            backend_name=self.backend_name,
            last_error=self._last_error,
        )
