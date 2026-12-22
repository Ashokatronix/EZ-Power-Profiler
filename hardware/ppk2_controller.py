"""Real Nordic Semiconductor PPK2 hardware controller wrapping IRNAS ppk2-api (0.9.2).

Verified API behavior for ppk2-api 0.9.2:
- `PPK2_API(port, **kwargs)` opens serial port (9600 baud). Pass `timeout`, `write_timeout`,
  and `exclusive=True` on POSIX to prevent concurrent multi-process access.
- `PPK2_API.list_devices()` auto-detects PPK2 devices on Windows and Linux.
- `get_modifiers()` reads calibration modifiers from PPK2 firmware.
- `use_source_meter()` switches into Source Meter mode.
- `set_source_voltage(mV)` sets REGULATOR_SET (valid hardware range 800-5000 mV) and
  updates `current_vdd`. Note: ppk2-api 0.9.2 silently clamps instead of raising and
  swallows serial exceptions in `_write_serial`, so this controller validates strictly
  beforehand and verifies serial port health explicitly.
- `toggle_DUT_power("ON" | "OFF")` enables/disables DUT power.
- `start_measuring()` raises if `current_vdd` is not set yet.
- `get_data()` returns raw bytes from `ser.in_waiting`.
- `get_samples(buf)` returns `(samples_uA, raw_digital_output)`.
"""

from __future__ import annotations

import logging
import os
import time
from datetime import datetime, timezone
from typing import Optional

import serial
import serial.tools.list_ports

try:
    from ppk2_api.ppk2_api import PPK2_API
except ImportError as exc:  # pragma: no cover - surfaced clearly at runtime if missing
    PPK2_API = None  # type: ignore[assignment]
    _IMPORT_ERROR = exc
else:
    _IMPORT_ERROR = None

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


class PPK2Controller(PowerSupplyController):
    """Thread-safe-by-worker controller for the physical Nordic PPK2."""

    def __init__(self) -> None:
        self._ppk2: Optional[PPK2_API] = None  # type: ignore[valid-type]
        self._port = ""
        self._mode = "NONE"
        self._voltage_mv: Optional[int] = None
        self._dut_power_on = False
        self._measuring = False
        self._limits = VoltageLimits()
        self._last_error = ""
        self._last_read_mono: float = 0.0

    @property
    def is_mock(self) -> bool:
        return False

    @property
    def backend_name(self) -> str:
        return "Nordic PPK2 (ppk2-api 0.9.2)"

    def _ensure_api_available(self) -> None:
        if PPK2_API is None:
            raise HardwareError(f"ppk2-api package is not installed: {_IMPORT_ERROR}")

    def _check_serial_alive(self) -> None:
        if self._ppk2 is None or self._ppk2.ser is None:
            raise HardwareNotConnectedError("PPK2 is not connected.")
        if not self._ppk2.ser.is_open:
            self._handle_disconnect("Serial port is no longer open.")
        # Verify port didn't vanish from OS enumeration only on serial failure; avoid heavy polling here

    def _handle_disconnect(self, reason: str) -> None:
        self._last_error = reason
        self._measuring = False
        self._dut_power_on = False
        self._mode = "NONE"
        self._voltage_mv = None
        try:
            if self._ppk2 is not None and self._ppk2.ser is not None:
                self._ppk2.ser.close()
        except Exception:
            pass
        self._ppk2 = None
        raise HardwareDisconnectedError(reason)

    def detect_devices(self) -> list[str]:
        self._ensure_api_available()
        try:
            return list(PPK2_API.list_devices())
        except Exception as exc:
            logger.warning("PPK2 auto-detection failed: %s", exc)
            return []

    def list_serial_ports(self) -> list[SerialPortInfo]:
        detected = set(self.detect_devices())
        results: list[SerialPortInfo] = []
        try:
            for port in serial.tools.list_ports.comports():
                is_ppk2 = (
                    port.device in detected
                    or (port.product or "").upper() == "PPK2"
                    or (port.description or "").startswith("nRF Connect USB CDC ACM")
                )
                results.append(
                    SerialPortInfo(
                        port=port.device,
                        description=port.description or "",
                        hwid=port.hwid or "",
                        is_ppk2=is_ppk2,
                    )
                )
        except Exception as exc:
            logger.warning("Failed listing serial ports: %s", exc)
        # Sort PPK2 candidates first
        results.sort(key=lambda info: (not info.is_ppk2, info.port))
        return results

    def connect(self, port: str, voltage_limits: VoltageLimits | None = None) -> None:
        self._ensure_api_available()
        if not port:
            raise HardwareError("Serial port must not be empty.")
        if voltage_limits is not None:
            self._limits = voltage_limits
        if self._ppk2 is not None:
            self.disconnect()

        serial_kwargs: dict[str, object] = {
            "timeout": 1.0,
            "write_timeout": 1.0,
        }
        # POSIX supports explicit advisory exclusive lock to block multi-process contention.
        # Windows COM ports are inherently exclusive.
        if os.name != "nt":
            serial_kwargs["exclusive"] = True

        try:
            device = PPK2_API(port, **serial_kwargs)
            time.sleep(0.05)
            # Clear stale bytes left over from an abnormal previous shutdown
            if device.ser and device.ser.in_waiting:
                device.ser.read(device.ser.in_waiting)
            modifiers_ok = device.get_modifiers()
            if not modifiers_ok:
                logger.warning("PPK2 metadata modifiers were not parsed on %s (continuing carefully).", port)
            # SAFETY: Explicitly ensure DUT power is OFF upon connection
            device.toggle_DUT_power("OFF")
        except serial.SerialException as exc:
            self._last_error = f"Could not open PPK2 on {port}: {exc}"
            raise HardwareError(self._last_error) from exc
        except Exception as exc:
            self._last_error = f"Failed initializing PPK2 on {port}: {exc}"
            raise HardwareError(self._last_error) from exc

        self._ppk2 = device
        self._port = port
        self._mode = "NONE"
        self._voltage_mv = None
        self._dut_power_on = False
        self._measuring = False
        self._last_error = ""
        logger.info("Connected to Nordic PPK2 on %s (DUT power OFF)", port)

    def disconnect(self) -> None:
        if self._ppk2 is None:
            self._measuring = False
            self._dut_power_on = False
            self._mode = "NONE"
            self._voltage_mv = None
            return
        try:
            if self._measuring:
                self._ppk2.stop_measuring()
        except Exception as exc:
            logger.warning("Error stopping PPK2 measurement on disconnect: %s", exc)
        try:
            self._ppk2.toggle_DUT_power("OFF")
        except Exception as exc:
            logger.warning("Error disabling DUT power on disconnect: %s", exc)
        try:
            if self._ppk2.ser and self._ppk2.ser.is_open:
                self._ppk2.ser.close()
        except Exception as exc:
            logger.warning("Error closing PPK2 serial port: %s", exc)
        finally:
            self._ppk2 = None
            self._measuring = False
            self._dut_power_on = False
            self._mode = "NONE"
            self._voltage_mv = None
            logger.info("Disconnected Nordic PPK2 safely (DUT power OFF)")

    def use_source_meter(self) -> None:
        self._check_serial_alive()
        assert self._ppk2 is not None
        try:
            self._ppk2.use_source_meter()
            self._mode = "SOURCE_METER"
            logger.info("PPK2 configured in Source Meter mode")
        except serial.SerialException as exc:
            self._handle_disconnect(f"Serial error switching to Source Meter mode: {exc}")

    def use_ampere_meter(self) -> None:
        self._check_serial_alive()
        assert self._ppk2 is not None
        try:
            self._ppk2.use_ampere_meter()
            self._mode = "AMPERE_MODE"
            self._dut_power_on = False
            logger.info("PPK2 configured in Ampere Meter mode (external DUT supply required)")
        except serial.SerialException as exc:
            self._handle_disconnect(f"Serial error switching to Ampere Meter mode: {exc}")

    def get_modifiers_info(self) -> dict[str, object]:
        if self._ppk2 is None:
            return {}
        return dict(getattr(self._ppk2, "modifiers", {}))

    def set_voltage_limits(self, limits: VoltageLimits) -> None:
        self._limits = limits

    def set_source_voltage(self, voltage_mv: int) -> int:
        self._check_serial_alive()
        assert self._ppk2 is not None
        # Strict validation BEFORE sending any serial command — never silently clamp!
        validated_mv = self._limits.validate(voltage_mv)
        if self._mode != "SOURCE_METER":
            self.use_source_meter()
        try:
            # Verify underlying serial handle is healthy before & after write
            # (ppk2-api 0.9.2 swallows write errors inside _write_serial)
            prev_out = self._ppk2.ser.out_waiting if hasattr(self._ppk2.ser, "out_waiting") else 0
            self._ppk2.set_source_voltage(validated_mv)
            if not self._ppk2.ser.is_open:
                self._handle_disconnect("Serial port closed during voltage command.")
            if self._ppk2.current_vdd != validated_mv:
                raise HardwareError(
                    f"PPK2 API did not confirm voltage setpoint {validated_mv} mV "
                    f"(reported {self._ppk2.current_vdd} mV)."
                )
            _ = prev_out
        except serial.SerialException as exc:
            self._handle_disconnect(f"Serial error setting voltage to {validated_mv} mV: {exc}")
        self._voltage_mv = validated_mv
        self._last_error = ""
        logger.debug("PPK2 voltage setpoint applied: %d mV", validated_mv)
        return validated_mv

    def set_dut_power(self, enabled: bool) -> None:
        self._check_serial_alive()
        assert self._ppk2 is not None
        if enabled and self._voltage_mv is None:
            raise HardwareError("Apply a validated source voltage before enabling DUT power.")
        try:
            self._ppk2.toggle_DUT_power("ON" if enabled else "OFF")
            if not self._ppk2.ser.is_open:
                self._handle_disconnect("Serial port closed during DUT power toggle.")
        except serial.SerialException as exc:
            self._handle_disconnect(f"Serial error toggling DUT power: {exc}")
        self._dut_power_on = bool(enabled)
        logger.info("PPK2 DUT power -> %s", "ON" if self._dut_power_on else "OFF")

    def emergency_power_off(self) -> None:
        self._dut_power_on = False
        self._measuring = False
        if self._ppk2 is None:
            return
        try:
            self._ppk2.stop_measuring()
        except Exception as exc:
            logger.warning("Emergency stop_measuring error: %s", exc)
        try:
            self._ppk2.toggle_DUT_power("OFF")
        except Exception as exc:
            logger.warning("Emergency toggle_DUT_power('OFF') error: %s", exc)
        logger.warning("EMERGENCY POWER OFF executed on Nordic PPK2")

    def start_measuring(self) -> None:
        self._check_serial_alive()
        assert self._ppk2 is not None
        if self._mode != "SOURCE_METER":
            self.use_source_meter()
        if self._voltage_mv is None:
            # ppk2-api 0.9.2 raises if start_measuring() is called without current_vdd set
            raise HardwareError("Set a validated voltage setpoint before starting measurements.")
        try:
            self._ppk2.start_measuring()
            self._measuring = True
            self._last_read_mono = time.monotonic()
            logger.info("PPK2 current measurement started (hardware rate: 100 kS/s)")
        except serial.SerialException as exc:
            self._handle_disconnect(f"Serial error starting measurements: {exc}")
        except Exception as exc:
            self._last_error = str(exc)
            raise HardwareError(f"Failed to start PPK2 measurements: {exc}") from exc

    def stop_measuring(self) -> None:
        self._measuring = False
        if self._ppk2 is None:
            return
        try:
            self._ppk2.stop_measuring()
            logger.info("PPK2 current measurement stopped")
        except serial.SerialException as exc:
            self._handle_disconnect(f"Serial error stopping measurements: {exc}")

    def read_measurements(self) -> Optional[MeasurementBatch]:
        if self._ppk2 is None or not self._measuring:
            return None
        try:
            raw_data = self._ppk2.get_data()
        except (serial.SerialException, OSError) as exc:
            self._handle_disconnect(f"USB/serial read error: {exc}")
            return None

        if not raw_data:
            return None

        try:
            samples, digital_raw = self._ppk2.get_samples(raw_data)
        except Exception as exc:
            logger.warning("Error decoding PPK2 sample buffer: %s", exc)
            return None

        if not samples:
            return None

        now = time.monotonic()
        dt = now - self._last_read_mono if self._last_read_mono > 0 else 0.0
        self._last_read_mono = now
        rate_hz = (len(samples) / dt) if dt > 1e-4 else 100_000.0

        mean_ua = sum(samples) / len(samples)
        digital_bits = tuple(int(b) & 0xFF for b in digital_raw) if digital_raw else ()
        return MeasurementBatch(
            timestamp_monotonic=now,
            wall_time_iso=datetime.now(timezone.utc).isoformat(),
            samples_ua=tuple(float(s) for s in samples),
            mean_current_ua=float(mean_ua),
            min_current_ua=float(min(samples)),
            max_current_ua=float(max(samples)),
            sample_count=len(samples),
            voltage_setpoint_mv=self._voltage_mv,
            dut_power_on=self._dut_power_on,
            is_simulated=False,
            digital_samples=digital_bits,
            sample_rate_hz=float(rate_hz),
            raw_meta={"source": "Nordic PPK2 (ppk2-api 0.9.2, 100 kS/s HW)"},
        )

    def get_status(self) -> HardwareStatus:
        return HardwareStatus(
            connected=self._ppk2 is not None,
            port=self._port,
            mode=self._mode,
            voltage_setpoint_mv=self._voltage_mv,
            dut_power_on=self._dut_power_on,
            measuring=self._measuring,
            is_mock=False,
            backend_name=self.backend_name,
            last_error=self._last_error,
        )
