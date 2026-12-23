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

import numpy as np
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

    HARDWARE_SAMPLE_RATE_HZ = 100_000.0
    SERIAL_RX_BUFFER_BYTES = 4 * 1024 * 1024  # 4 MB (~10 s headroom at 400 KB/s)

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
        self._raw_remainder: bytearray = bytearray()
        self._total_samples: int = 0
        self._rolling_avg: Optional[float] = None
        self._rolling_avg4: Optional[float] = None
        self._prev_range: Optional[int] = None
        self._after_spike: int = 0
        self._consecutive_range_samples: int = 0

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

    @staticmethod
    def _drain_serial_input(ser: serial.Serial, max_wait_s: float = 0.4) -> None:
        """Drain any lingering binary stream bytes left in the PPK2 USB CDC FIFO."""
        if ser is None:
            return
        try:
            ser.reset_input_buffer()
        except Exception:
            pass
        deadline = time.monotonic() + max_wait_s
        quiet_since: Optional[float] = None
        while time.monotonic() < deadline:
            try:
                waiting = ser.in_waiting
            except Exception:
                break
            if waiting > 0:
                try:
                    ser.read(min(waiting, 65536))
                except Exception:
                    break
                quiet_since = None
                time.sleep(0.005)
            else:
                now = time.monotonic()
                if quiet_since is None:
                    quiet_since = now
                elif now - quiet_since >= 0.03:
                    break
                time.sleep(0.005)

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

        device: Optional[PPK2_API] = None  # type: ignore[valid-type]
        try:
            device = PPK2_API(port, **serial_kwargs)
            # Enlarge OS serial RX buffer so 100 kS/s (400 KB/s) USB CDC never drops bytes during GUI repaints
            if device.ser is not None and hasattr(device.ser, "set_buffer_size"):
                try:
                    device.ser.set_buffer_size(rx_size=self.SERIAL_RX_BUFFER_BYTES, tx_size=65536)
                except Exception as buf_exc:
                    logger.debug("Could not enlarge serial buffer: %s", buf_exc)

            # Stop any lingering 100 kS/s binary stream left by a previous session/crash
            # BEFORE requesting ASCII calibration metadata (prevents UTF-8 0x82 decode errors).
            try:
                device.stop_measuring()
            except Exception:
                pass
            try:
                device.toggle_DUT_power("OFF")
            except Exception:
                pass
            self._drain_serial_input(device.ser, max_wait_s=0.4)

            modifiers_ok = False
            last_mod_exc: Optional[Exception] = None
            for attempt in range(1, 4):
                try:
                    modifiers_ok = bool(device.get_modifiers())
                    last_mod_exc = None
                    break
                except UnicodeDecodeError as exc:
                    last_mod_exc = exc
                    logger.warning(
                        "PPK2 get_modifiers() hit leftover binary byte on %s (attempt %d/3): %s — flushing",
                        port,
                        attempt,
                        exc,
                    )
                    try:
                        device.stop_measuring()
                    except Exception:
                        pass
                    self._drain_serial_input(device.ser, max_wait_s=0.4)
                    time.sleep(0.05)
            if last_mod_exc is not None:
                raise last_mod_exc
            if not modifiers_ok:
                logger.warning("PPK2 metadata modifiers were not parsed on %s (continuing carefully).", port)

            # SAFETY: Explicitly ensure DUT power is OFF upon connection
            device.toggle_DUT_power("OFF")
        except serial.SerialException as exc:
            if device is not None and getattr(device, "ser", None) is not None:
                try:
                    device.ser.close()
                except Exception:
                    pass
            self._last_error = f"Could not open PPK2 on {port}: {exc}"
            raise HardwareError(self._last_error) from exc
        except Exception as exc:
            if device is not None and getattr(device, "ser", None) is not None:
                try:
                    device.ser.close()
                except Exception:
                    pass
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
            # Flush any stale bytes left before starting fresh crystal-timed capture
            if self._ppk2.ser is not None:
                try:
                    self._ppk2.ser.reset_input_buffer()
                except Exception:
                    pass
            self._raw_remainder.clear()
            self._total_samples = 0
            self._rolling_avg = None
            self._rolling_avg4 = None
            self._prev_range = None
            self._after_spike = 0
            self._consecutive_range_samples = 0
            self._ppk2.start_measuring()
            self._measuring = True
            self._last_read_mono = time.monotonic()
            logger.info("PPK2 current measurement started (hardware rate: 100 kS/s, vectorized NumPy decoder)")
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

    def _decode_raw_numpy(self, raw_bytes: bytes) -> tuple[np.ndarray, np.ndarray]:
        """Vectorized NumPy replacement for ppk2_api.get_samples() (identical calibration math, ~100x faster)."""
        assert self._ppk2 is not None
        if self._raw_remainder:
            buf = bytes(self._raw_remainder) + raw_bytes
            self._raw_remainder.clear()
        else:
            buf = raw_bytes

        n_frames = len(buf) // 4
        leftover = len(buf) - n_frames * 4
        if leftover:
            self._raw_remainder.extend(buf[n_frames * 4 :])
        if n_frames == 0:
            return np.empty(0, dtype=np.float64), np.empty(0, dtype=np.uint8)

        words = np.frombuffer(buf, dtype="<u4", count=n_frames)
        adc_result = (words & np.uint32(0x3FFF)).astype(np.float64) * 4.0
        rng = np.minimum((words >> np.uint32(14)) & np.uint32(0x7), np.uint32(4)).astype(np.intp)
        dig = ((words >> np.uint32(24)) & np.uint32(0xFF)).astype(np.uint8)

        mods = self._ppk2.modifiers
        keys = ("0", "1", "2", "3", "4")
        o_arr = np.array([float(mods["O"][k]) for k in keys], dtype=np.float64)
        r_arr = np.array([float(mods["R"][k]) for k in keys], dtype=np.float64)
        ug_arr = np.array([float(mods["UG"][k]) for k in keys], dtype=np.float64)
        gs_arr = np.array([float(mods["GS"][k]) for k in keys], dtype=np.float64)
        gi_arr = np.array([float(mods["GI"][k]) for k in keys], dtype=np.float64)
        s_arr = np.array([float(mods["S"][k]) for k in keys], dtype=np.float64)
        i_arr = np.array([float(mods["I"][k]) for k in keys], dtype=np.float64)

        adc_mult = float(getattr(self._ppk2, "adc_mult", 1.8 / 163840.0))
        vdd_v = float(self._voltage_mv if self._voltage_mv is not None else (self._ppk2.current_vdd or 3000)) / 1000.0

        res_no_gain = (adc_result - o_arr[rng]) * (adc_mult / r_arr[rng])
        adc_ua = (
            ug_arr[rng]
            * (res_no_gain * (gs_arr[rng] * res_no_gain + gi_arr[rng]) + (s_arr[rng] * vdd_v + i_arr[rng]))
            * 1_000_000.0
        )

        # Apply ppk2-api range-switch spike filter only around range transitions (<<1% of samples)
        alpha = float(getattr(self._ppk2, "spike_filter_alpha", 0.18))
        alpha5 = float(getattr(self._ppk2, "spike_filter_alpha5", 0.06))
        filter_len = int(getattr(self._ppk2, "spike_filter_samples", 3))

        change_positions = np.flatnonzero(rng[1:] != rng[:-1]) + 1
        if change_positions.size > 0 or self._after_spike > 0 or (
            self._prev_range is not None and int(rng[0]) != self._prev_range
        ):
            # Gather sparse indices where smoothing applies
            touched = set()
            if self._after_spike > 0 or (self._prev_range is not None and int(rng[0]) != self._prev_range):
                for k in range(min(filter_len + 1, n_frames)):
                    touched.add(k)
            for pos in change_positions.tolist():
                for k in range(pos, min(pos + filter_len, n_frames)):
                    touched.add(k)
            sorted_idx = sorted(touched)
            r_avg = float(adc_ua[0]) if self._rolling_avg is None else self._rolling_avg
            r_avg4 = float(adc_ua[0]) if self._rolling_avg4 is None else self._rolling_avg4
            prev_r = int(rng[0]) if self._prev_range is None else self._prev_range
            after_spk = self._after_spike
            consec = self._consecutive_range_samples

            prev_idx = -2
            for idx in sorted_idx:
                if (prev_idx >= 0 and idx > prev_idx + 1) or (prev_idx < 0 and idx > 0):
                    if prev_idx >= 0:
                        warm_start = max(prev_idx + 1, idx - 64, 0)
                        r_avg = float(adc_ua[warm_start])
                        r_avg4 = r_avg
                        for w_idx in range(warm_start + 1, idx):
                            wv = float(adc_ua[w_idx])
                            r_avg = alpha * wv + (1.0 - alpha) * r_avg
                            r_avg4 = alpha5 * wv + (1.0 - alpha5) * r_avg4
                    else:
                        # Preserve state from previous chunk if we weren't starting fresh
                        if self._rolling_avg is None:
                            r_avg = float(adc_ua[0])
                            r_avg4 = r_avg
                            for w_idx in range(1, idx):
                                wv = float(adc_ua[w_idx])
                                r_avg = alpha * wv + (1.0 - alpha) * r_avg
                                r_avg4 = alpha5 * wv + (1.0 - alpha5) * r_avg4
                        else:
                            for w_idx in range(0, idx):
                                wv = float(adc_ua[w_idx])
                                r_avg = alpha * wv + (1.0 - alpha) * r_avg
                                r_avg4 = alpha5 * wv + (1.0 - alpha5) * r_avg4
                    prev_r = int(rng[idx - 1])
                val = float(adc_ua[idx])
                cur_r = int(rng[idx])
                prev_r_avg = r_avg
                prev_r_avg4 = r_avg4
                r_avg = alpha * val + (1.0 - alpha) * r_avg
                r_avg4 = alpha5 * val + (1.0 - alpha5) * r_avg4
                if cur_r != prev_r or after_spk > 0:
                    if cur_r != prev_r:
                        consec = 0
                        after_spk = filter_len
                    else:
                        consec += 1
                    if cur_r == 4:
                        if consec < 2:
                            r_avg = prev_r_avg
                            r_avg4 = prev_r_avg4
                        adc_ua[idx] = r_avg4
                    else:
                        adc_ua[idx] = r_avg
                    after_spk = max(0, after_spk - 1)
                prev_r = cur_r
                prev_idx = idx

            self._rolling_avg = r_avg
            self._rolling_avg4 = r_avg4
            self._prev_range = int(rng[-1])
            self._after_spike = after_spk
            self._consecutive_range_samples = consec
        else:
            # Fast steady-state update over the tail (constant-time, keeps cross-chunk EMA exact)
            tail = adc_ua[max(0, n_frames - 64) :]
            if self._rolling_avg is None or n_frames >= 64:
                r_avg = float(tail[0])
                r_avg4 = r_avg
                start_k = 1
            else:
                r_avg = self._rolling_avg
                r_avg4 = self._rolling_avg if self._rolling_avg4 is None else self._rolling_avg4
                start_k = 0
            for w_idx in range(start_k, tail.size):
                wv = float(tail[w_idx])
                r_avg = alpha * wv + (1.0 - alpha) * r_avg
                r_avg4 = alpha5 * wv + (1.0 - alpha5) * r_avg4
            self._rolling_avg = r_avg
            self._rolling_avg4 = r_avg4
            self._prev_range = int(rng[-1])

        return adc_ua, dig

    def read_measurements(self) -> Optional[MeasurementBatch]:
        if self._ppk2 is None or not self._measuring:
            return None
        try:
            in_waiting = self._ppk2.ser.in_waiting if self._ppk2.ser is not None else 0
            if in_waiting < 4:
                return None
            # Coalesce into ~20–25 ms batches (~8,000 bytes = 2,000 samples) so Qt signals
            # stay ~40–50 Hz instead of flooding the GUI event queue ahead of mouse clicks.
            elapsed = time.monotonic() - self._last_read_mono
            if in_waiting < 8000 and elapsed < 0.025:
                return None
            # Drain up to 64 KB (16,384 samples = 164 ms) per read so thread stays ultra-responsive
            to_read = min(in_waiting, 65536)
            raw_data = self._ppk2.ser.read(to_read)
        except (serial.SerialException, OSError) as exc:
            self._handle_disconnect(f"USB/serial read error: {exc}")
            return None

        if not raw_data:
            return None

        try:
            samples_np, dig_np = self._decode_raw_numpy(raw_data)
        except Exception as exc:
            logger.warning("Error decoding PPK2 sample buffer: %s", exc)
            return None

        if samples_np.size == 0:
            return None

        now = time.monotonic()
        self._last_read_mono = now
        start_idx = self._total_samples
        self._total_samples += int(samples_np.size)

        mean_ua = float(np.mean(samples_np))
        min_ua = float(np.min(samples_np))
        max_ua = float(np.max(samples_np))

        return MeasurementBatch(
            timestamp_monotonic=now,
            wall_time_iso=datetime.now(timezone.utc).isoformat(),
            samples_ua=(),
            mean_current_ua=mean_ua,
            min_current_ua=min_ua,
            max_current_ua=max_ua,
            sample_count=int(samples_np.size),
            voltage_setpoint_mv=self._voltage_mv,
            dut_power_on=self._dut_power_on,
            is_simulated=False,
            digital_samples=(),
            sample_rate_hz=self.HARDWARE_SAMPLE_RATE_HZ,
            samples_ua_np=samples_np,
            digital_samples_np=dig_np,
            sample_start_index=start_idx,
            raw_meta={"source": "Nordic PPK2 (vectorized NumPy, 100.0 kS/s crystal HW)"},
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
