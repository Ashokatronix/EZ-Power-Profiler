"""Bounded concurrent PPK2 + UART test-session workflow for EZTag firmware testing.

Small, reliable, Qt-free implementation reusing `automation.service` helpers directly.
Zero PySide6 imports; safe mock backend for testing without real hardware.

Key safety & honesty rules:
- DUT power remains OFF unless `power_on=True` is explicitly passed.
- On stop, timeout, cancellation, or error, commands PPK2 output OFF and records
  whether the command succeeded. NEVER claims the DUT rail is physically 0 V
  (programmer/SWD/UART backfeed or bulk capacitance may keep it powered).
- Explicitly records timing limitations (UART host arrival != firmware event time,
  host-buffered PPK2 samples != hardware trigger timing, source setting != real-cell
  voltage sag) and flags suspected sample gaps / host-vs-crystal drift.
- Keeps flashing, button presses, and phone actions manual via `mark_test_session`.
"""

from __future__ import annotations

import json
import math
import os
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

import numpy as np

from automation.service import (
    _HARDWARE_LOCK,
    AutomationError,
    DeviceBusyOrMissingError,
    RuntimeAutomationError,
    ValidationAutomationError,
    _classify_connect_error,
    _create_controller,
    _extract_batch_arrays,
    _ok,
    _resolve_limits,
    _validate_voltage,
)
from config.settings import load_settings
from hardware.base import HardwareDisconnectedError, PowerSupplyController, VoltageLimits

_DEFAULT_UART_BAUD = 115200
_MAX_SESSION_DURATION_S = 300.0
_STOP_REQUEST_FILENAME = "stop.request"
_MARK_QUEUE_FILENAME = "marks.incoming.jsonl"

TIMING_AND_MODEL_LIMITATIONS: tuple[str, ...] = (
    "UART timestamps reflect host OS serial arrival time, NOT firmware event time; USB buffering and OS scheduling add variable latency.",
    "Host-buffered PPK2 sample batches do not prove microsecond trigger timing or exact edge alignment with UART lines.",
    "sample_start_index is generated on the host from decoded byte counts (the PPK2 USB stream does not carry hardware frame sequence numbers), so a clean gap report cannot prove no hardware/USB samples were dropped.",
    "PPK2 Source Meter voltage settings and generic SOC curves do not reproduce real coin-cell voltage sag, internal resistance, or pulse recovery.",
    "Commanding PPK2 output OFF does not prove the DUT rail is actually 0 V; programmer/SWD/UART backfeed or bulk capacitors can keep the rail powered. Verify physically with a DMM or oscilloscope.",
    "Flashing/programming, button presses, and phone/BLE actions remain manual; do not treat host-side pulse detection as hardware-timed power cuts.",
)

_EXACT_SUMMARY_P95_LIMIT = 10_000_000
_STRIDED_P95_TARGET_SAMPLES = 1_000_000
_BUSY_OR_DISCONNECT_CODES = frozenset({
    "device_busy_or_missing",
    "uart_port_busy_or_missing",
    "ppk2_port_busy",
    "port_conflict",
    "device_disconnected",
})

# Registry guarding active sessions and exclusive PPK2 / UART port ownership within this process.
_REGISTRY_LOCK = threading.Lock()
_ACTIVE_PORTS: dict[str, str] = {}  # normalized port -> session_id
_ACTIVE_SESSIONS: dict[str, "TestSessionRunner"] = {}  # session_id -> runner
_SESSIONS_BY_DIR: dict[str, "TestSessionRunner"] = {}  # resolved dir -> runner
_RECENT_SESSION_DIRS: dict[str, Path] = {}  # session_id -> out_dir (kept after stop for status/stats)


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


_WIN_COM_PORT_RE = re.compile(r"com\d+", re.IGNORECASE)


def _norm_port(port: str) -> str:
    cleaned = str(port).strip()
    if os.name == "nt" or _WIN_COM_PORT_RE.fullmatch(cleaned):
        return cleaned.upper()
    return cleaned


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def _append_jsonl(path: Path, record: dict[str, Any]) -> None:
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")


class _MockUARTReader:
    """Deterministic synthetic UART stream for hardware-free EZTag session testing."""

    def __init__(self, port: str, baudrate: int) -> None:
        self.port = port
        self.baudrate = baudrate
        self.is_open = True
        self._t0 = time.monotonic()
        self._idx = 0
        self._messages = (
            "EZTAG:BOOT fw=mock",
            "EZTAG:ADV_START interval_ms=1000",
            "EZTAG:BLE_IDLE",
            "EZTAG:TEMP_OK",
            "EZTAG:SLEEP_ENTER",
        )

    def readline(self) -> bytes:
        time.sleep(0.06)
        if not self.is_open:
            return b""
        if self._idx < len(self._messages):
            msg = self._messages[self._idx]
            self._idx += 1
            return (msg + "\n").encode("utf-8")
        elapsed = time.monotonic() - self._t0
        return f"EZTAG:HEARTBEAT t={elapsed:.2f}s\n".encode("utf-8")

    def close(self) -> None:
        self.is_open = False


def _open_uart_port(port: str, baudrate: int, mock: bool) -> Any:
    if mock:
        return _MockUARTReader(port, baudrate)
    import serial  # imported lazily; already a core dependency (pyserial 3.5)

    try:
        return serial.Serial(port=port, baudrate=baudrate, timeout=0.1, exclusive=True)
    except TypeError:
        # Older/platform-specific fallback without exclusive kwarg
        return serial.Serial(port=port, baudrate=baudrate, timeout=0.1)


def _classify_uart_error(exc: Exception, port: str) -> AutomationError:
    msg = str(exc)
    low = msg.lower()
    if isinstance(exc, (PermissionError, FileNotFoundError)) or any(
        h in low for h in ("could not open port", "access is denied", "busy", "not found", "permission", "already open")
    ):
        return DeviceBusyOrMissingError(
            "uart_port_busy_or_missing",
            f"UART port '{port}' is missing or busy: {msg}",
            details={"uart_port": port, "raw_error": msg},
        )
    return RuntimeAutomationError(
        "uart_error",
        f"UART error on '{port}': {msg}",
        details={"uart_port": port, "raw_error": msg},
    )


def _resolve_session_dir(session_dir: str | None, session_id: str | None) -> Path:
    if session_id:
        with _REGISTRY_LOCK:
            runner = _ACTIVE_SESSIONS.get(session_id)
            if runner is not None:
                return runner.out_dir
            remembered = _RECENT_SESSION_DIRS.get(session_id)
            if remembered is not None:
                return remembered
    if session_dir:
        return Path(session_dir).resolve()
    raise ValidationAutomationError(
        "missing_session_target",
        "Provide session_dir or a known session_id.",
    )


@dataclass
class TestSessionConfig:
    ppk2_port: str
    uart_port: str
    voltage_mv: int
    duration_s: float
    out_dir: Path
    baudrate: int = _DEFAULT_UART_BAUD
    power_on: bool = False
    pretrigger_s: float = 0.0
    mock: bool = False
    label: str = ""
    session_id: str = field(default_factory=lambda: f"eztag_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}")


class TestSessionRunner:
    """Runs one bounded concurrent PPK2 + UART capture with live status & evidence bundle."""

    def __init__(
        self,
        config: TestSessionConfig,
        limits: VoltageLimits,
        *,
        on_live: Optional[Callable[[str], None]] = None,
        controller_factory: Optional[Callable[[bool], PowerSupplyController]] = None,
        uart_factory: Optional[Callable[[str, int, bool], Any]] = None,
    ) -> None:
        self.config = config
        self.limits = limits
        self.session_id = config.session_id
        self.out_dir = config.out_dir.resolve()
        self._on_live = on_live
        self._controller_factory = controller_factory or _create_controller
        self._uart_factory = uart_factory or _open_uart_port

        self._cancel_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._done_event = threading.Event()
        self._lock = threading.Lock()

        # File paths inside evidence bundle
        self.config_path = self.out_dir / "config.json"
        self.samples_raw_path = self.out_dir / "samples_raw.f32"
        self.digital_raw_path = self.out_dir / "digital_raw.u8"
        self.samples_index_path = self.out_dir / "samples_index.jsonl"
        self.uart_log_path = self.out_dir / "uart.log"
        self.uart_jsonl_path = self.out_dir / "uart.jsonl"
        self.events_path = self.out_dir / "events.jsonl"
        self.status_path = self.out_dir / "status.json"
        self.summary_path = self.out_dir / "summary.json"
        self.stop_request_path = self.out_dir / _STOP_REQUEST_FILENAME
        self.mark_queue_path = self.out_dir / _MARK_QUEUE_FILENAME

        # Runtime state
        self._state = "starting"
        self._started_utc = _utc_now()
        self._started_mono = 0.0
        self._ended_utc: Optional[str] = None
        self._stop_reason = ""
        self._sample_count = 0
        self._sample_rate_hz = 0.0
        self._uart_line_count = 0
        self._recent_uart: deque[dict[str, Any]] = deque(maxlen=40)
        self._recent_events: deque[dict[str, Any]] = deque(maxlen=40)
        self._power_commands: list[dict[str, Any]] = []
        self._errors: list[dict[str, Any]] = []
        self._suspected_gaps: list[dict[str, Any]] = []
        self._mark_file_offset = 0
        self._final_summary: Optional[dict[str, Any]] = None
        self._power_off_info: dict[str, Any] = {
            "attempted": False,
            "succeeded": None,
            "error": None,
            "dut_rail_physically_verified_off": False,
            "warning": TIMING_AND_MODEL_LIMITATIONS[4],
        }
        self._ports_reserved = False
        self._hw_lock_held = False

    def _emit_live(self, text: str) -> None:
        if self._on_live is not None:
            try:
                self._on_live(text)
            except Exception:
                pass

    def _log_event(self, event_type: str, message: str, **details: Any) -> dict[str, Any]:
        now_m = time.monotonic()
        elapsed = max(0.0, now_m - self._started_mono) if self._started_mono > 0 else 0.0
        rec: dict[str, Any] = {
            "host_utc": _utc_now(),
            "host_elapsed_s": round(elapsed, 4),
            "type": event_type,
            "message": message,
        }
        if details:
            rec["details"] = details
        with self._lock:
            self._recent_events.append(rec)
        try:
            _append_jsonl(self.events_path, rec)
        except Exception:
            pass
        if event_type in (
            "session_started",
            "power_command",
            "power_off_command",
            "user_mark",
            "sample_gap_suspected",
            "uart_error",
            "ppk2_error",
            "stop_requested",
            "session_finished",
        ):
            self._emit_live(f"[EVENT +{elapsed:6.2f}s] {event_type}: {message}")
        return rec

    def _record_error(self, source: str, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        err = {
            "host_utc": _utc_now(),
            "source": source,
            "code": code,
            "message": message,
            "details": details or {},
        }
        with self._lock:
            self._errors.append(err)
        self._log_event(f"{source}_error", message, code=code, **(details or {}))

    def _reserve_resources(self) -> None:
        ppk_key = _norm_port(self.config.ppk2_port)
        uart_key = _norm_port(self.config.uart_port)
        if not self.config.mock and ppk_key == uart_key:
            raise ValidationAutomationError(
                "port_conflict",
                f"PPK2 port and UART port cannot be the same ('{self.config.ppk2_port}').",
                details={"ppk2_port": self.config.ppk2_port, "uart_port": self.config.uart_port},
            )
        if not _HARDWARE_LOCK.acquire(blocking=False):
            raise DeviceBusyOrMissingError(
                "ppk2_port_busy",
                "Another PPK2 capture/simulation/session is already active in this process.",
                details={"ppk2_port": self.config.ppk2_port},
            )
        self._hw_lock_held = True
        with _REGISTRY_LOCK:
            busy: dict[str, str] = {}
            if ppk_key in _ACTIVE_PORTS:
                busy["ppk2_port"] = _ACTIVE_PORTS[ppk_key]
            if uart_key in _ACTIVE_PORTS:
                busy["uart_port"] = _ACTIVE_PORTS[uart_key]
            if busy:
                _HARDWARE_LOCK.release()
                self._hw_lock_held = False
                raise DeviceBusyOrMissingError(
                    "port_conflict",
                    f"Port(s) already in use by an active test session: {busy}",
                    details={"busy": busy, "ppk2_port": self.config.ppk2_port, "uart_port": self.config.uart_port},
                )
            _ACTIVE_PORTS[ppk_key] = self.session_id
            _ACTIVE_PORTS[uart_key] = self.session_id
            _ACTIVE_SESSIONS[self.session_id] = self
            _SESSIONS_BY_DIR[str(self.out_dir)] = self
            _RECENT_SESSION_DIRS[self.session_id] = self.out_dir
            if len(_RECENT_SESSION_DIRS) > 64:
                oldest_key = next(iter(_RECENT_SESSION_DIRS))
                _RECENT_SESSION_DIRS.pop(oldest_key, None)
            self._ports_reserved = True

    def _release_resources(self) -> None:
        ppk_key = _norm_port(self.config.ppk2_port)
        uart_key = _norm_port(self.config.uart_port)
        if self._ports_reserved:
            with _REGISTRY_LOCK:
                if _ACTIVE_PORTS.get(ppk_key) == self.session_id:
                    _ACTIVE_PORTS.pop(ppk_key, None)
                if _ACTIVE_PORTS.get(uart_key) == self.session_id:
                    _ACTIVE_PORTS.pop(uart_key, None)
                _ACTIVE_SESSIONS.pop(self.session_id, None)
                _SESSIONS_BY_DIR.pop(str(self.out_dir), None)
            self._ports_reserved = False
        if self._hw_lock_held:
            try:
                _HARDWARE_LOCK.release()
            except RuntimeError:
                pass
            self._hw_lock_held = False

    def _write_status(self) -> dict[str, Any]:
        now_m = time.monotonic()
        elapsed = max(0.0, now_m - self._started_mono) if self._started_mono > 0 else 0.0
        rem = max(0.0, float(self.config.duration_s) - elapsed) if self._state == "running" else 0.0
        with self._lock:
            payload = {
                "ok": True,
                "session_id": self.session_id,
                "label": self.config.label,
                "state": self._state,
                "out_dir": str(self.out_dir),
                "ppk2_port": self.config.ppk2_port,
                "uart_port": self.config.uart_port,
                "baudrate": self.config.baudrate,
                "voltage_mv": self.config.voltage_mv,
                "power_on_requested": self.config.power_on,
                "is_simulated": self.config.mock,
                "duration_s": self.config.duration_s,
                "pretrigger_s": self.config.pretrigger_s,
                "started_at_utc": self._started_utc,
                "ended_at_utc": self._ended_utc,
                "stop_reason": self._stop_reason,
                "elapsed_s": round(elapsed, 4),
                "remaining_s": round(rem, 4),
                "sample_count": int(self._sample_count),
                "sample_rate_hz": round(self._sample_rate_hz, 2),
                "uart_line_count": int(self._uart_line_count),
                "suspected_gap_count": len(self._suspected_gaps),
                "error_count": len(self._errors),
                "power_commands": list(self._power_commands),
                "power_off_command": dict(self._power_off_info),
                "recent_uart": list(self._recent_uart)[-20:],
                "recent_events": list(self._recent_events)[-20:],
                "errors": list(self._errors)[-20:],
            }
        try:
            _atomic_write_json(self.status_path, payload)
        except Exception:
            pass
        return payload

    def add_mark(self, text: str, source: str = "user") -> dict[str, Any]:
        clean = str(text).strip()
        if not clean:
            raise ValidationAutomationError("invalid_mark", "Mark text cannot be empty.")
        return self._log_event("user_mark", clean, source=source)

    def request_stop(self, reason: str = "Stop requested by user/client") -> None:
        if not self._cancel_event.is_set():
            self._stop_reason = self._stop_reason or reason
            self._log_event("stop_requested", reason)
            self._cancel_event.set()

    def _drain_external_controls(self) -> None:
        if self.stop_request_path.exists():
            try:
                reason = self.stop_request_path.read_text(encoding="utf-8").strip() or "External stop.request"
            except OSError:
                reason = "External stop.request"
            self.request_stop(reason)
        if self.mark_queue_path.exists():
            try:
                with open(self.mark_queue_path, "r", encoding="utf-8") as fh:
                    fh.seek(self._mark_file_offset)
                    for line in fh:
                        raw = line.strip()
                        if not raw:
                            continue
                        try:
                            rec = json.loads(raw)
                            txt = str(rec.get("text", "")).strip()
                            src = str(rec.get("source", "external"))
                            if txt:
                                self.add_mark(txt, source=src)
                        except json.JSONDecodeError:
                            continue
                    self._mark_file_offset = fh.tell()
            except OSError:
                pass

    def _issue_power_cmd(self, ctrl: PowerSupplyController, enabled: bool, reason: str) -> tuple[bool, Optional[str]]:
        cmd_rec: dict[str, Any] = {
            "host_utc": _utc_now(),
            "host_elapsed_s": round(max(0.0, time.monotonic() - self._started_mono), 4) if self._started_mono > 0 else 0.0,
            "command": "SET_DUT_POWER",
            "enabled": bool(enabled),
            "reason": reason,
            "succeeded": False,
            "error": None,
            "dut_rail_physically_verified_off": False,
        }
        try:
            ctrl.set_dut_power(bool(enabled))
            cmd_rec["succeeded"] = True
        except Exception as exc:
            cmd_rec["succeeded"] = False
            cmd_rec["error"] = str(exc)
            self._record_error("ppk2", "power_command_failed", f"DUT power {'ON' if enabled else 'OFF'} command failed: {exc}")
        with self._lock:
            self._power_commands.append(cmd_rec)
        self._log_event(
            "power_off_command" if not enabled else "power_command",
            f"DUT power {'ON' if enabled else 'OFF'} ({reason}): {'OK' if cmd_rec['succeeded'] else 'FAILED'}",
            enabled=bool(enabled),
            succeeded=cmd_rec["succeeded"],
            error=cmd_rec["error"],
            dut_rail_physically_verified_off=False,
        )
        return cmd_rec["succeeded"], cmd_rec["error"]

    def _uart_reader_loop(self, ser: Any, stop_flag: threading.Event) -> None:
        seq = 0
        try:
            with open(self.uart_log_path, "a", encoding="utf-8") as log_fh:
                while not stop_flag.is_set() and not self._cancel_event.is_set():
                    try:
                        raw = ser.readline()
                    except Exception as exc:
                        self._record_error("uart", "uart_read_error", f"UART read failed: {exc}")
                        break
                    if not raw:
                        continue
                    text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                    if not text:
                        continue
                    seq += 1
                    now_m = time.monotonic()
                    elapsed = max(0.0, now_m - self._started_mono)
                    utc = _utc_now()
                    entry = {
                        "seq": seq,
                        "host_elapsed_s": round(elapsed, 4),
                        "host_mono_s": round(now_m, 6),
                        "host_utc": utc,
                        "text": text,
                    }
                    with self._lock:
                        self._uart_line_count += 1
                        self._recent_uart.append(entry)
                    log_fh.write(f"[+{elapsed:8.3f}s | {utc}] {text}\n")
                    log_fh.flush()
                    try:
                        _append_jsonl(self.uart_jsonl_path, entry)
                    except Exception:
                        pass
                    self._emit_live(f"[UART  +{elapsed:6.2f}s] {text}")
        except Exception as exc:
            self._record_error("uart", "uart_thread_error", f"UART logger thread failed: {exc}")

    def start_background(self) -> dict[str, Any]:
        """Reserve ports, initialize evidence directory, and launch capture in a background thread."""
        self.out_dir.mkdir(parents=True, exist_ok=True)
        self._reserve_resources()
        try:
            if self.stop_request_path.exists():
                self.stop_request_path.unlink()
        except OSError:
            pass
        self._started_mono = time.monotonic()
        _atomic_write_json(
            self.config_path,
            {
                "session_id": self.session_id,
                "label": self.config.label,
                "ppk2_port": self.config.ppk2_port,
                "uart_port": self.config.uart_port,
                "baudrate": self.config.baudrate,
                "voltage_mv": self.config.voltage_mv,
                "power_on_requested": self.config.power_on,
                "pretrigger_s": self.config.pretrigger_s,
                "duration_s": self.config.duration_s,
                "is_simulated": self.config.mock,
                "created_at_utc": self._started_utc,
                "timing_and_model_limitations": list(TIMING_AND_MODEL_LIMITATIONS),
            },
        )
        self._write_status()
        self._thread = threading.Thread(target=self.run, name=f"test-session-{self.session_id}", daemon=True)
        self._thread.start()
        return _ok(
            session_id=self.session_id,
            state="starting",
            out_dir=str(self.out_dir),
            ppk2_port=self.config.ppk2_port,
            uart_port=self.config.uart_port,
            voltage_mv=self.config.voltage_mv,
            power_on_requested=self.config.power_on,
            duration_s=self.config.duration_s,
            is_simulated=self.config.mock,
            timing_and_model_limitations=list(TIMING_AND_MODEL_LIMITATIONS),
        )

    def wait(self, timeout_s: float | None = None) -> dict[str, Any]:
        self._done_event.wait(timeout=timeout_s)
        if self._final_summary is not None:
            return self._final_summary
        return self._write_status()

    def run(self) -> dict[str, Any]:
        """Execute bounded concurrent PPK2 + UART capture with fail-safe shutdown."""
        if not self._ports_reserved:
            self.out_dir.mkdir(parents=True, exist_ok=True)
            self._reserve_resources()
            self._started_mono = time.monotonic()
            _atomic_write_json(
                self.config_path,
                {
                    "session_id": self.session_id,
                    "label": self.config.label,
                    "ppk2_port": self.config.ppk2_port,
                    "uart_port": self.config.uart_port,
                    "baudrate": self.config.baudrate,
                    "voltage_mv": self.config.voltage_mv,
                    "power_on_requested": self.config.power_on,
                    "pretrigger_s": self.config.pretrigger_s,
                    "duration_s": self.config.duration_s,
                    "is_simulated": self.config.mock,
                    "created_at_utc": self._started_utc,
                    "timing_and_model_limitations": list(TIMING_AND_MODEL_LIMITATIONS),
                },
            )

        ctrl: Optional[PowerSupplyController] = None
        uart_ser: Any = None
        uart_stop = threading.Event()
        uart_thread: Optional[threading.Thread] = None
        raw_f32_fh = None
        dig_u8_fh = None
        idx_fh = None
        power_on_attempted = False
        final_state = "error"

        total_count = 0
        sum_ua = 0.0
        min_ua = math.inf
        max_ua = -math.inf
        charge_uAs = 0.0
        dig_mask = 0
        last_rate_hz = 0.0
        origin_sample_idx: Optional[int] = None
        expected_next_idx: Optional[int] = None
        captured_elapsed_s = 0.0
        batch_idx = 0

        try:
            self._state = "running"
            self._log_event(
                "session_started",
                f"ppk2={self.config.ppk2_port}, uart={self.config.uart_port}@{self.config.baudrate}, "
                f"v={self.config.voltage_mv} mV, duration={self.config.duration_s} s, power_on={self.config.power_on}, mock={self.config.mock}",
            )

            # 1. Open UART first (so boot/reset logs are captured before power is ever turned on!)
            try:
                uart_ser = self._uart_factory(self.config.uart_port, self.config.baudrate, self.config.mock)
            except Exception as exc:
                aerr = _classify_uart_error(exc, self.config.uart_port)
                self._record_error("uart", aerr.code, aerr.message, aerr.details)
                self._stop_reason = aerr.message
                final_state = "error"
                raise aerr from exc
            self._log_event("uart_opened", f"UART opened on {self.config.uart_port} @ {self.config.baudrate}")

            # 2. Connect PPK2 (DUT strictly OFF on connect)
            ctrl = self._controller_factory(bool(self.config.mock))
            try:
                ctrl.connect(self.config.ppk2_port, self.limits)
            except Exception as exc:
                aerr = _classify_connect_error(exc, self.config.ppk2_port)
                self._record_error("ppk2", aerr.code, aerr.message, aerr.details)
                self._stop_reason = aerr.message
                final_state = "error"
                raise aerr from exc
            self._log_event("ppk2_connected", f"PPK2 connected on {self.config.ppk2_port} (DUT power OFF)")

            ctrl.use_source_meter()
            applied_mv = ctrl.set_source_voltage(self.config.voltage_mv)
            self._log_event("voltage_set", f"Source voltage setpoint = {applied_mv} mV")

            # Start UART listener thread so manual/boot messages stream live
            uart_thread = threading.Thread(
                target=self._uart_reader_loop,
                args=(uart_ser, uart_stop),
                name=f"uart-{self.session_id}",
                daemon=True,
            )
            uart_thread.start()

            ctrl.start_measuring()
            self._log_event("measurement_started", "PPK2 current streaming started")

            # Optional explicit DUT power enable (OFF by default!)
            if self.config.power_on:
                power_on_attempted = True
                ok_on, err_on = self._issue_power_cmd(ctrl, True, "session_start_explicit_power_on")
                if not ok_on:
                    raise RuntimeAutomationError("power_on_failed", f"Failed to enable DUT power: {err_on}")

            # Settling/warmup discard window
            warmup_end = time.monotonic() + float(self.config.pretrigger_s)
            while self.config.pretrigger_s > 0.0 and time.monotonic() < warmup_end:
                self._drain_external_controls()
                if self._cancel_event.is_set():
                    break
                ctrl.read_measurements()
                time.sleep(0.005)

            # Open raw evidence writers
            raw_f32_fh = open(self.samples_raw_path, "wb")
            dig_u8_fh = open(self.digital_raw_path, "wb")
            idx_fh = open(self.samples_index_path, "w", encoding="utf-8")

            measure_start_mono = time.monotonic()
            deadline = measure_start_mono + float(self.config.duration_s)
            last_status_write = 0.0

            while True:
                self._drain_external_controls()
                if self._cancel_event.is_set():
                    self._stop_reason = self._stop_reason or "Stopped by user/client"
                    final_state = "stopped"
                    break
                now = time.monotonic()
                if now >= deadline:
                    self._stop_reason = f"Reached configured duration ({self.config.duration_s} s)"
                    final_state = "completed"
                    break

                try:
                    batch = ctrl.read_measurements()
                except HardwareDisconnectedError as exc:
                    self._record_error("ppk2", "device_disconnected", f"PPK2 disconnected: {exc}")
                    self._stop_reason = f"PPK2 disconnected: {exc}"
                    final_state = "error"
                    break
                except Exception as exc:
                    self._record_error("ppk2", "ppk2_read_error", f"PPK2 read error: {exc}")
                    self._stop_reason = f"PPK2 read error: {exc}"
                    final_state = "error"
                    break

                if batch is not None:
                    i_arr, d_arr = _extract_batch_arrays(batch)
                    if i_arr.size > 0:
                        if batch.sample_rate_hz > 0:
                            last_rate_hz = float(batch.sample_rate_hz)
                            self._sample_rate_hz = last_rate_hz

                        if batch.sample_start_index is not None and last_rate_hz > 0.0:
                            if origin_sample_idx is None:
                                origin_sample_idx = batch.sample_start_index
                            elif expected_next_idx is not None and batch.sample_start_index != expected_next_idx:
                                missing = int(batch.sample_start_index - expected_next_idx)
                                gap = {
                                    "batch_idx": batch_idx,
                                    "expected_sample_index": int(expected_next_idx),
                                    "actual_sample_index": int(batch.sample_start_index),
                                    "delta_samples": missing,
                                    "host_elapsed_s": round(now - measure_start_mono, 4),
                                }
                                with self._lock:
                                    self._suspected_gaps.append(gap)
                                self._log_event(
                                    "sample_gap_suspected",
                                    f"Sample index jump ({missing} samples) at batch {batch_idx}",
                                    **gap,
                                )
                            expected_next_idx = int(batch.sample_start_index) + int(i_arr.size)
                            t0 = max(0.0, (batch.sample_start_index - origin_sample_idx) / last_rate_hz)
                            dt_batch = i_arr.size / last_rate_hz
                            t1 = t0 + dt_batch
                        else:
                            t1 = max(captured_elapsed_s, now - measure_start_mono)
                            dt_batch = max(1e-6, t1 - captured_elapsed_s)
                            t0 = max(0.0, t1 - dt_batch)
                        captured_elapsed_s = max(captured_elapsed_s, t1)

                        # Write full-resolution raw binary samples (float32 uA, uint8 digital)
                        raw_f32_fh.write(i_arr.astype("<f4", copy=False).tobytes())
                        dig_u8_fh.write(d_arr.astype(np.uint8, copy=False).tobytes())

                        fin = i_arr[np.isfinite(i_arr)]
                        b_mean = float(np.mean(fin)) if fin.size else 0.0
                        b_min = float(np.min(fin)) if fin.size else 0.0
                        b_max = float(np.max(fin)) if fin.size else 0.0
                        idx_rec = {
                            "batch_idx": batch_idx,
                            "offset_samples": int(total_count),
                            "sample_count": int(i_arr.size),
                            "sample_start_index": batch.sample_start_index,
                            "sample_rate_hz": round(last_rate_hz, 2),
                            "t_start_s": round(t0, 6),
                            "t_end_s": round(t1, 6),
                            "host_elapsed_s": round(now - measure_start_mono, 6),
                            "host_utc": batch.wall_time_iso,
                            "dut_power_on": bool(batch.dut_power_on),
                            "mean_ua": round(b_mean, 4),
                            "min_ua": round(b_min, 4),
                            "max_ua": round(b_max, 4),
                        }
                        idx_fh.write(json.dumps(idx_rec) + "\n")
                        batch_idx += 1

                        if fin.size:
                            total_count_fin = int(fin.size)
                            sum_ua += float(np.sum(fin))
                            if b_min < min_ua:
                                min_ua = b_min
                            if b_max > max_ua:
                                max_ua = b_max
                            dt_per_s = dt_batch / max(1, i_arr.size)
                            charge_uAs += float(np.sum(np.maximum(0.0, fin))) * dt_per_s

                        if d_arr.size:
                            dig_mask |= int(np.bitwise_or.reduce(d_arr))
                        total_count += int(i_arr.size)
                        with self._lock:
                            self._sample_count = total_count
                else:
                    time.sleep(0.004)

                if now - last_status_write >= 0.25:
                    raw_f32_fh.flush()
                    dig_u8_fh.flush()
                    idx_fh.flush()
                    self._write_status()
                    last_status_write = now

        except AutomationError:
            final_state = "error"
        except Exception as exc:
            self._record_error("session", "unexpected_error", str(exc), {"type": type(exc).__name__})
            self._stop_reason = str(exc)
            final_state = "error"
        finally:
            # Always stop UART reader & close serial cleanly
            uart_stop.set()
            if uart_ser is not None:
                try:
                    uart_ser.close()
                except Exception:
                    pass
            if uart_thread is not None:
                uart_thread.join(timeout=1.0)

            # Always command PPK2 output OFF and report explicitly whether that command succeeded!
            if ctrl is not None:
                self._power_off_info["attempted"] = True
                ok_off, err_off = self._issue_power_cmd(ctrl, False, f"session_cleanup:{final_state}")
                self._power_off_info["succeeded"] = ok_off
                self._power_off_info["error"] = err_off
                try:
                    ctrl.stop_measuring()
                except Exception:
                    pass
                try:
                    ctrl.disconnect()
                except Exception:
                    pass
            elif power_on_attempted:
                self._power_off_info["attempted"] = True
                self._power_off_info["succeeded"] = False
                self._power_off_info["error"] = "Controller unavailable during cleanup"

            for fh in (raw_f32_fh, dig_u8_fh, idx_fh):
                if fh is not None:
                    try:
                        fh.flush()
                        fh.close()
                    except Exception:
                        pass

            self._ended_utc = _utc_now()
            self._state = final_state
            host_elapsed = max(0.0, time.monotonic() - self._started_mono)
            crystal_elapsed = (total_count / last_rate_hz) if last_rate_hz > 0 and total_count > 0 else 0.0
            avg_ua = (sum_ua / total_count) if total_count > 0 else 0.0
            p95_ua, p95_method, p95_sample_count, p95_covers_full = _compute_summary_p95(
                self.samples_raw_path, total_count, fallback_ua=avg_ua
            )
            charge_uah = charge_uAs / 3600.0
            energy_uwh = charge_uah * (self.config.voltage_mv / 1000.0)
            host_vs_crystal_delta = abs(host_elapsed - float(self.config.pretrigger_s) - crystal_elapsed) if crystal_elapsed > 0 else None
            alignment_uncertain = True  # host-buffered PPK2 + OS UART timestamps never guarantee exact edge sync

            power_off_failed = (
                bool(self._power_off_info["attempted"])
                and self._power_off_info["succeeded"] is False
            )
            session_ok = (
                final_state in ("completed", "stopped")
                and len(self._errors) == 0
                and not power_off_failed
            )

            summary: dict[str, Any] = {
                "ok": session_ok,
                "session_id": self.session_id,
                "label": self.config.label,
                "state": final_state,
                "stop_reason": self._stop_reason,
                "out_dir": str(self.out_dir),
                "ppk2_port": self.config.ppk2_port,
                "uart_port": self.config.uart_port,
                "baudrate": self.config.baudrate,
                "voltage_mv": self.config.voltage_mv,
                "power_on_requested": self.config.power_on,
                "is_simulated": self.config.mock,
                "started_at_utc": self._started_utc,
                "ended_at_utc": self._ended_utc,
                "requested_duration_s": self.config.duration_s,
                "pretrigger_s": self.config.pretrigger_s,
                "host_duration_s": round(host_elapsed, 4),
                "captured_duration_s": round(captured_elapsed_s, 6),
                "sample_count": int(total_count),
                "sample_rate_hz": round(last_rate_hz, 2),
                "avg_ua": round(avg_ua, 4),
                "max_ua": round(max_ua if math.isfinite(max_ua) else 0.0, 4),
                "min_ua": round(min_ua if math.isfinite(min_ua) else 0.0, 4),
                "p95_ua": round(p95_ua, 4),
                "p95_method": p95_method,
                "p95_sample_count": int(p95_sample_count),
                "p95_covers_full_run": bool(p95_covers_full),
                "charge_uah": round(charge_uah, 6),
                "energy_uwh": round(energy_uwh, 6),
                "digital_activity_mask": int(dig_mask),
                "uart_line_count": int(self._uart_line_count),
                "power_commands": list(self._power_commands),
                "shutdown": dict(self._power_off_info),
                "integrity": {
                    "suspected_sample_gaps": list(self._suspected_gaps),
                    "suspected_gap_count": len(self._suspected_gaps),
                    "sample_index_source": "host_decoded_byte_count",
                    "hardware_sample_loss_detectable": False,
                    "host_vs_crystal_delta_s": round(host_vs_crystal_delta, 4) if host_vs_crystal_delta is not None else None,
                    "alignment_uncertain": alignment_uncertain,
                    "error_count": len(self._errors),
                    "errors": list(self._errors),
                },
                "timing_and_model_limitations": list(TIMING_AND_MODEL_LIMITATIONS),
                "files": {
                    "config": str(self.config_path),
                    "samples_raw_f32": str(self.samples_raw_path),
                    "digital_raw_u8": str(self.digital_raw_path),
                    "samples_index": str(self.samples_index_path),
                    "uart_log": str(self.uart_log_path),
                    "uart_jsonl": str(self.uart_jsonl_path),
                    "events": str(self.events_path),
                    "status": str(self.status_path),
                    "summary": str(self.summary_path),
                },
            }
            if not session_ok:
                if self._errors:
                    first_err = self._errors[0]
                    err_code = str(first_err.get("code", "session_failed"))
                    err_msg = str(first_err.get("message", self._stop_reason or "Test session failed"))
                elif power_off_failed:
                    err_code = "power_off_failed"
                    err_msg = str(self._power_off_info.get("error") or "PPK2 power-off command failed")
                else:
                    err_code = "session_failed"
                    err_msg = self._stop_reason or f"Session ended in state '{final_state}'"
                summary["error"] = {
                    "code": err_code,
                    "message": err_msg,
                    "details": {
                        "state": final_state,
                        "error_count": len(self._errors),
                        "power_off_succeeded": self._power_off_info["succeeded"],
                        "dut_rail_physically_verified_off": False,
                    },
                }
            self._final_summary = summary
            self._log_event(
                "session_finished",
                f"state={final_state}, samples={total_count}, uart_lines={self._uart_line_count}, "
                f"power_off_cmd_ok={self._power_off_info['succeeded']}",
            )
            _atomic_write_json(self.summary_path, summary)
            self._write_status()
            self._release_resources()
            self._done_event.set()

        return self._final_summary or summary


def _compute_summary_p95(
    raw_path: Path,
    total_count: int,
    fallback_ua: float = 0.0,
) -> tuple[float, str, int, bool]:
    """Compute p95 across the entire saved raw file (exact up to 10M samples, even stride above).

    Returns (p95_ua, method, sample_count_used, covers_full_run).
    """
    if total_count <= 0 or not raw_path.exists():
        return fallback_ua, "no_samples", 0, False
    try:
        file_bytes = raw_path.stat().st_size
        n_total = file_bytes // 4
        if n_total <= 0:
            return fallback_ua, "no_samples", 0, False
        if n_total <= _EXACT_SUMMARY_P95_LIMIT:
            arr = np.fromfile(raw_path, dtype="<f4")
            fin = arr[np.isfinite(arr)]
            if fin.size == 0:
                return fallback_ua, "no_finite_samples", 0, False
            return float(np.percentile(fin, 95)), "exact_full_run", int(fin.size), True
        # Above 10M samples (>100 s @ 100 kS/s), stride evenly across the ENTIRE file
        # (never bias toward only the first 2M samples).
        mm = np.memmap(raw_path, dtype="<f4", mode="r", shape=(n_total,))
        stride = max(1, n_total // _STRIDED_P95_TARGET_SAMPLES)
        sample = np.asarray(mm[::stride], dtype=np.float64)
        fin = sample[np.isfinite(sample)]
        del mm
        if fin.size == 0:
            return fallback_ua, "no_finite_samples", 0, False
        return float(np.percentile(fin, 95)), "strided_full_run_estimate", int(fin.size), False
    except OSError:
        return fallback_ua, "read_error_fallback", 0, False


# --------------------------------------------------------------------------- Public API

def _prepare_session_runner(
    *,
    ppk2_port: str | None,
    uart_port: str | None,
    voltage_mv: int | None,
    duration_s: float,
    out_dir: str,
    baudrate: int = _DEFAULT_UART_BAUD,
    power_on: bool = False,
    pretrigger_s: float = 0.0,
    mock: bool = False,
    label: str = "",
    on_live: Optional[Callable[[str], None]] = None,
) -> TestSessionRunner:
    if not isinstance(duration_s, (int, float)) or isinstance(duration_s, bool) or not math.isfinite(duration_s) or duration_s <= 0.0:
        raise ValidationAutomationError("invalid_duration", f"duration_s must be > 0, got {duration_s!r}.")
    if duration_s > _MAX_SESSION_DURATION_S:
        raise ValidationAutomationError(
            "duration_limit_exceeded",
            f"duration_s ({duration_s}) exceeds safe cap of {_MAX_SESSION_DURATION_S} s.",
            details={"duration_s": duration_s, "max_duration_s": _MAX_SESSION_DURATION_S},
        )
    if not math.isfinite(pretrigger_s) or pretrigger_s < 0.0:
        raise ValidationAutomationError("invalid_pretrigger", f"pretrigger_s must be >= 0, got {pretrigger_s!r}.")
    if not isinstance(baudrate, int) or isinstance(baudrate, bool) or baudrate <= 0:
        raise ValidationAutomationError("invalid_baudrate", f"baudrate must be a positive int, got {baudrate!r}.")
    if not out_dir or not str(out_dir).strip():
        raise ValidationAutomationError("missing_out_dir", "out_dir is required.")

    eff_ppk2 = "MOCK://PPK2-SIM" if mock else (ppk2_port or "")
    eff_uart = "MOCK://UART-SIM" if mock else (uart_port or "")
    if not eff_ppk2:
        raise ValidationAutomationError("missing_ppk2_port", "ppk2_port is required (or pass mock=true).")
    if not eff_uart:
        raise ValidationAutomationError("missing_uart_port", "uart_port is required (or pass mock=true).")

    settings = load_settings()
    limits = _resolve_limits(settings)
    req_mv = settings.default_manual_voltage_mv if voltage_mv is None else voltage_mv
    validated_mv = _validate_voltage(req_mv, limits)

    cfg = TestSessionConfig(
        ppk2_port=eff_ppk2,
        uart_port=eff_uart,
        voltage_mv=validated_mv,
        duration_s=float(duration_s),
        out_dir=Path(out_dir),
        baudrate=int(baudrate),
        power_on=bool(power_on),
        pretrigger_s=float(pretrigger_s),
        mock=bool(mock),
        label=str(label or ""),
    )
    return TestSessionRunner(cfg, limits, on_live=on_live)


def run_test_session(
    *,
    ppk2_port: str | None = None,
    uart_port: str | None = None,
    voltage_mv: int | None = None,
    duration_s: float,
    out_dir: str,
    baudrate: int = _DEFAULT_UART_BAUD,
    power_on: bool = False,
    pretrigger_s: float = 0.0,
    mock: bool = False,
    label: str = "",
    cancel_event: Optional[threading.Event] = None,
    on_live: Optional[Callable[[str], None]] = None,
) -> dict[str, Any]:
    """Run a bounded concurrent PPK2 + UART test session in the foreground (CLI mode)."""
    runner = _prepare_session_runner(
        ppk2_port=ppk2_port,
        uart_port=uart_port,
        voltage_mv=voltage_mv,
        duration_s=duration_s,
        out_dir=out_dir,
        baudrate=baudrate,
        power_on=power_on,
        pretrigger_s=pretrigger_s,
        mock=mock,
        label=label,
        on_live=on_live,
    )
    bridge_stop = threading.Event()
    bridge: Optional[threading.Thread] = None
    if cancel_event is not None:
        def _watch_cancel() -> None:
            while not bridge_stop.is_set():
                if cancel_event.is_set():
                    runner.request_stop("Cancelled by signal")
                    return
                bridge_stop.wait(0.05)

        bridge = threading.Thread(target=_watch_cancel, daemon=True)
        bridge.start()
    try:
        return runner.run()
    finally:
        bridge_stop.set()
        if bridge is not None:
            bridge.join(timeout=0.5)


def start_test_session_async(
    *,
    ppk2_port: str | None = None,
    uart_port: str | None = None,
    voltage_mv: int | None = None,
    duration_s: float,
    out_dir: str,
    baudrate: int = _DEFAULT_UART_BAUD,
    power_on: bool = False,
    pretrigger_s: float = 0.0,
    mock: bool = False,
    label: str = "",
) -> dict[str, Any]:
    """Launch a bounded concurrent PPK2 + UART test session in the background (MCP mode)."""
    runner = _prepare_session_runner(
        ppk2_port=ppk2_port,
        uart_port=uart_port,
        voltage_mv=voltage_mv,
        duration_s=duration_s,
        out_dir=out_dir,
        baudrate=baudrate,
        power_on=power_on,
        pretrigger_s=pretrigger_s,
        mock=mock,
        label=label,
    )
    return runner.start_background()


def get_test_session_status(
    *,
    session_dir: str | None = None,
    session_id: str | None = None,
    tail: int = 20,
) -> dict[str, Any]:
    """Read live or finished status (plus recent UART lines and events) for a test session."""
    target_dir = _resolve_session_dir(session_dir, session_id)
    status_path = target_dir / "status.json"
    if not status_path.exists():
        raise ValidationAutomationError(
            "session_not_found",
            f"No test session status.json found in '{target_dir}'.",
            details={"session_dir": str(target_dir)},
        )
    data = json.loads(status_path.read_text(encoding="utf-8"))
    t_n = max(1, min(200, int(tail)))
    if "recent_uart" in data and isinstance(data["recent_uart"], list):
        data["recent_uart"] = data["recent_uart"][-t_n:]
    if "recent_events" in data and isinstance(data["recent_events"], list):
        data["recent_events"] = data["recent_events"][-t_n:]
    data["ok"] = True
    data["session_ok"] = (
        data.get("state") != "error"
        and int(data.get("error_count", 0)) == 0
        and (data.get("power_off_command") or {}).get("succeeded") is not False
    )
    return data


def mark_test_session(
    *,
    text: str,
    session_dir: str | None = None,
    session_id: str | None = None,
    source: str = "user",
) -> dict[str, Any]:
    """Record a manual user action note (e.g., button press, phone action) into the session."""
    clean = str(text).strip()
    if not clean:
        raise ValidationAutomationError("invalid_mark", "Mark text cannot be empty.")
    target_dir = _resolve_session_dir(session_dir, session_id)
    with _REGISTRY_LOCK:
        runner = _ACTIVE_SESSIONS.get(session_id or "") or _SESSIONS_BY_DIR.get(str(target_dir))
    if runner is not None:
        rec = runner.add_mark(clean, source=source)
        return _ok(session_id=runner.session_id, out_dir=str(target_dir), mark=rec, delivered="in_process")
    if not target_dir.exists():
        raise ValidationAutomationError("session_not_found", f"Session directory not found: '{target_dir}'.")
    rec = {"host_utc": _utc_now(), "text": clean, "source": source}
    _append_jsonl(target_dir / _MARK_QUEUE_FILENAME, rec)
    return _ok(out_dir=str(target_dir), mark=rec, delivered="queued_file")


def stop_test_session(
    *,
    session_dir: str | None = None,
    session_id: str | None = None,
    reason: str = "Stop requested via automation command",
    timeout_s: float = 5.0,
) -> dict[str, Any]:
    """Stop an active test session and report whether the PPK2 power-off command succeeded."""
    target_dir = _resolve_session_dir(session_dir, session_id)
    with _REGISTRY_LOCK:
        runner = _ACTIVE_SESSIONS.get(session_id or "") or _SESSIONS_BY_DIR.get(str(target_dir))
    if runner is not None:
        runner.request_stop(reason)
        return runner.wait(timeout_s=max(0.5, float(timeout_s)))

    if not target_dir.exists():
        raise ValidationAutomationError("session_not_found", f"Session directory not found: '{target_dir}'.")
    (target_dir / _STOP_REQUEST_FILENAME).write_text(str(reason), encoding="utf-8")
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    summary_path = target_dir / "summary.json"
    while time.monotonic() < deadline:
        if summary_path.exists():
            return json.loads(summary_path.read_text(encoding="utf-8"))
        time.sleep(0.05)
    return _ok(
        out_dir=str(target_dir),
        stop_requested=True,
        summary_available=False,
        warning="stop.request written, but summary.json was not finalized before timeout. Check session status and physical rail voltage.",
    )


def get_test_session_stats(
    *,
    session_dir: str | None = None,
    session_id: str | None = None,
    t_start_s: float | None = None,
    t_end_s: float | None = None,
) -> dict[str, Any]:
    """Compute duration, avg/min/max/p95 current, and charge for a selected time window from raw evidence."""
    if t_start_s is not None and not math.isfinite(float(t_start_s)):
        raise ValidationAutomationError("invalid_slice_bounds", "t_start_s must be finite.")
    if t_end_s is not None and not math.isfinite(float(t_end_s)):
        raise ValidationAutomationError("invalid_slice_bounds", "t_end_s must be finite.")
    if t_start_s is not None and t_end_s is not None and float(t_start_s) >= float(t_end_s):
        raise ValidationAutomationError(
            "invalid_slice_bounds",
            f"t_start_s ({t_start_s}) must be strictly less than t_end_s ({t_end_s}).",
        )

    target_dir = _resolve_session_dir(session_dir, session_id)
    raw_path = target_dir / "samples_raw.f32"
    idx_path = target_dir / "samples_index.jsonl"
    cfg_path = target_dir / "config.json"
    if not raw_path.exists() or not idx_path.exists():
        raise ValidationAutomationError(
            "evidence_incomplete",
            f"Raw evidence files (samples_raw.f32 / samples_index.jsonl) not found in '{target_dir}'.",
            details={"session_dir": str(target_dir)},
        )

    cfg = json.loads(cfg_path.read_text(encoding="utf-8")) if cfg_path.exists() else {}
    voltage_v = float(cfg.get("voltage_mv", 3300)) / 1000.0
    samples_mm = np.fromfile(raw_path, dtype="<f4")
    if samples_mm.size == 0:
        raise RuntimeAutomationError("evidence_empty", f"No raw samples stored in '{raw_path}'.")

    slices: list[np.ndarray] = []
    sel_t0: Optional[float] = None
    sel_t1: Optional[float] = None
    total_dur_s = 0.0
    with open(idx_path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            bt0 = float(rec["t_start_s"])
            bt1 = float(rec["t_end_s"])
            offset = int(rec["offset_samples"])
            count = int(rec["sample_count"])
            if count <= 0 or offset >= samples_mm.size:
                continue
            if t_end_s is not None and bt0 > float(t_end_s):
                continue
            if t_start_s is not None and bt1 < float(t_start_s):
                continue
            dt_b = max(0.0, bt1 - bt0)
            if dt_b <= 0.0:
                s0, s1 = 0, count
                at0, at1 = bt0, bt1
            else:
                lo_t = max(bt0, float(t_start_s)) if t_start_s is not None else bt0
                hi_t = min(bt1, float(t_end_s)) if t_end_s is not None else bt1
                if hi_t <= lo_t and (t_start_s is not None or t_end_s is not None):
                    continue
                s0 = max(0, min(count, int(math.floor(((lo_t - bt0) / dt_b) * count))))
                s1 = max(s0, min(count, int(math.ceil(((hi_t - bt0) / dt_b) * count))))
                at0 = bt0 + (s0 / count) * dt_b
                at1 = bt0 + (s1 / count) * dt_b
            seg = samples_mm[offset + s0 : min(samples_mm.size, offset + s1)]
            if seg.size == 0:
                continue
            slices.append(seg)
            total_dur_s += max(0.0, at1 - at0)
            if sel_t0 is None:
                sel_t0 = at0
            sel_t1 = at1

    if not slices:
        raise ValidationAutomationError(
            "empty_slice",
            f"No samples found in requested range [{t_start_s}, {t_end_s}] s.",
            details={"t_start_s": t_start_s, "t_end_s": t_end_s},
        )

    arr = np.concatenate(slices).astype(np.float64, copy=False)
    fin = arr[np.isfinite(arr)]
    if fin.size == 0:
        raise RuntimeAutomationError("evidence_empty", "Selected slice contains no finite samples.")

    avg_ua = float(np.mean(fin))
    min_ua = float(np.min(fin))
    max_ua = float(np.max(fin))
    p95_ua = float(np.percentile(fin, 95))
    dt_per_sample = total_dur_s / max(1, arr.size)
    charge_uah = float(np.sum(np.maximum(0.0, fin))) * dt_per_sample / 3600.0
    energy_uwh = charge_uah * voltage_v

    return _ok(
        session_id=cfg.get("session_id", target_dir.name),
        out_dir=str(target_dir),
        t_start_s=round(sel_t0 or 0.0, 6),
        t_end_s=round(sel_t1 or 0.0, 6),
        duration_s=round(total_dur_s, 6),
        sample_count=int(fin.size),
        avg_ua=round(avg_ua, 4),
        min_ua=round(min_ua, 4),
        max_ua=round(max_ua, 4),
        p95_ua=round(p95_ua, 4),
        p95_method="exact_slice",
        p95_sample_count=int(fin.size),
        charge_uah=round(charge_uah, 6),
        energy_uwh=round(energy_uwh, 6),
        alignment_uncertain=True,
    )


def shutdown_all_active_test_sessions(reason: str = "Server shutting down") -> None:
    """Stop every active background test session cleanly (used on MCP EOF/signals)."""
    with _REGISTRY_LOCK:
        runners = list(_ACTIVE_SESSIONS.values())
    for runner in runners:
        runner.request_stop(reason)
        runner.wait(timeout_s=5.0)
