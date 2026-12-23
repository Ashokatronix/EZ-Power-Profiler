"""Qt worker thread for non-blocking PPK2 hardware communication and acquisition."""

from __future__ import annotations

import logging
import queue
import threading
import time
from typing import Any, Callable, Optional

from PySide6.QtCore import QThread, Signal

from hardware.base import (
    HardwareDisconnectedError,
    HardwareError,
    HardwareStatus,
    MeasurementBatch,
    PowerSupplyController,
    SerialPortInfo,
    VoltageLimits,
    VoltageValidationError,
)

logger = logging.getLogger(__name__)


class HardwareWorker(QThread):
    """Owns all hardware I/O on a dedicated background thread.

    Commands are queued safely to prevent conflicting concurrent serial access.
    Emergency power-off uses a high-priority flag checked at every loop iteration.
    """

    status_changed = Signal(object)            # HardwareStatus
    measurement_received = Signal(object)      # MeasurementBatch
    ports_discovered = Signal(list)            # list[SerialPortInfo]
    command_error = Signal(str, str)           # (command_name, error_message)
    voltage_applied = Signal(int)              # validated mV setpoint accepted
    device_disconnected = Signal(str)          # reason
    connected_changed = Signal(bool, bool)     # (connected, is_mock)
    command_logged = Signal(str, str)          # (direction_tag: "TX"|"RX"|"ERR", message)

    def __init__(self, controller: PowerSupplyController, parent=None) -> None:
        super().__init__(parent)
        self._controller = controller
        self._cmd_queue: queue.Queue[tuple[str, tuple[Any, ...], dict[str, Any]]] = queue.Queue()
        self._stop_event = threading.Event()
        self._emergency_event = threading.Event()
        self._io_lock = threading.Lock()
        self._last_status_emit = 0.0

    @property
    def controller(self) -> PowerSupplyController:
        return self._controller

    def set_controller(self, controller: PowerSupplyController) -> None:
        """Swap hardware backend (only while disconnected)."""
        with self._io_lock:
            if self._controller.get_status().connected:
                self._controller.disconnect()
            self._controller = controller
        self._emit_status(force=True)

    # --- Thread-safe command submission helpers (callable from GUI thread) ---

    def request_scan_ports(self) -> None:
        self._cmd_queue.put(("scan_ports", (), {}))

    def request_connect(self, port: str, limits: VoltageLimits) -> None:
        self._cmd_queue.put(("connect", (port, limits), {}))

    def request_disconnect(self) -> None:
        self._cmd_queue.put(("disconnect", (), {}))

    def request_set_voltage_limits(self, limits: VoltageLimits) -> None:
        self._cmd_queue.put(("set_limits", (limits,), {}))

    def request_set_voltage(self, voltage_mv: int) -> None:
        self._cmd_queue.put(("set_voltage", (voltage_mv,), {}))

    def request_set_hw_mode(self, mode: str) -> None:
        self._cmd_queue.put(("set_hw_mode", (mode,), {}))

    def request_set_dut_power(self, enabled: bool) -> None:
        self._cmd_queue.put(("set_dut_power", (enabled,), {}))

    def request_start_measuring(self) -> None:
        self._cmd_queue.put(("start_measuring", (), {}))

    def request_stop_measuring(self) -> None:
        self._cmd_queue.put(("stop_measuring", (), {}))

    def request_emergency_power_off(self) -> None:
        """High-priority emergency off — bypasses queued voltage commands."""
        self._drain_pending_voltage_commands()
        self._emergency_event.set()

    def shutdown(self, timeout_ms: int = 3000) -> None:
        """Safely stop worker thread, halt measurements, and turn DUT power off."""
        self._emergency_event.set()
        self._stop_event.set()
        self.wait(timeout_ms)
        with self._io_lock:
            try:
                self._controller.emergency_power_off()
                self._controller.disconnect()
            except Exception as exc:
                logger.warning("Exception during safe hardware shutdown: %s", exc)

    def _drain_pending_voltage_commands(self) -> None:
        kept: list[tuple[str, tuple[Any, ...], dict[str, Any]]] = []
        while True:
            try:
                item = self._cmd_queue.get_nowait()
                if item[0] not in ("set_voltage", "set_dut_power", "start_measuring"):
                    kept.append(item)
            except queue.Empty:
                break
        for item in kept:
            self._cmd_queue.put(item)

    def run(self) -> None:
        logger.info("HardwareWorker thread started (backend=%s)", self._controller.backend_name)
        while not self._stop_event.is_set():
            # Priority 1: Emergency power-off
            if self._emergency_event.is_set():
                self._emergency_event.clear()
                self._handle_emergency_off()

            # Priority 2: Drain all queued commands immediately so Stop/Toggle never wait behind polling
            while not self._stop_event.is_set():
                try:
                    cmd, args, kwargs = self._cmd_queue.get_nowait()
                    self._execute_command(cmd, args, kwargs)
                except queue.Empty:
                    break

            # Priority 3: Continuous measurement polling
            had_data = self._poll_measurements()

            # Periodic status refresh
            now = time.monotonic()
            if now - self._last_status_emit >= 0.25:
                self._emit_status(force=True)

            if had_data:
                time.sleep(0.001)  # Yield GIL briefly so GUI clicks & paints stay instant at 100 kS/s
            else:
                time.sleep(0.002)  # Avoid busy-waiting while still polling well inside 4 MB RX buffer

        logger.info("HardwareWorker thread exiting cleanly")

    def _handle_emergency_off(self) -> None:
        self.command_logged.emit("TX", "EMERGENCY_POWER_OFF (STOP_MEASURING + DUT OFF)")
        with self._io_lock:
            try:
                self._controller.emergency_power_off()
                self.command_logged.emit("RX", "OK emergency shutdown executed (DUT power OFF)")
            except Exception as exc:
                logger.exception("Emergency power-off encountered error: %s", exc)
                self.command_logged.emit("ERR", f"emergency_power_off failed: {exc}")
                self.command_error.emit("emergency_power_off", str(exc))
        self._emit_status(force=True)

    def _execute_command(self, cmd: str, args: tuple[Any, ...], kwargs: dict[str, Any]) -> None:
        handlers: dict[str, Callable[..., None]] = {
            "scan_ports": self._cmd_scan_ports,
            "connect": self._cmd_connect,
            "disconnect": self._cmd_disconnect,
            "set_limits": self._cmd_set_limits,
            "set_voltage": self._cmd_set_voltage,
            "set_hw_mode": self._cmd_set_hw_mode,
            "set_dut_power": self._cmd_set_dut_power,
            "start_measuring": self._cmd_start_measuring,
            "stop_measuring": self._cmd_stop_measuring,
        }
        handler = handlers.get(cmd)
        if handler is None:
            logger.warning("Unknown hardware command: %s", cmd)
            return
        try:
            with self._io_lock:
                handler(*args, **kwargs)
        except HardwareDisconnectedError as exc:
            logger.error("Hardware disconnected during %s: %s", cmd, exc)
            self.command_logged.emit("ERR", f"DISCONNECTED during {cmd}: {exc}")
            self.device_disconnected.emit(str(exc))
            self.connected_changed.emit(False, self._controller.is_mock)
        except (VoltageValidationError, HardwareError, ValueError, RuntimeError) as exc:
            logger.warning("Hardware command '%s' rejected/failed: %s", cmd, exc)
            self.command_logged.emit("ERR", f"{cmd} rejected: {exc}")
            self.command_error.emit(cmd, str(exc))
        except Exception as exc:
            logger.exception("Unexpected hardware error in '%s': %s", cmd, exc)
            self.command_logged.emit("ERR", f"{cmd} unexpected error: {exc}")
            self.command_error.emit(cmd, f"Unexpected error: {exc}")
        finally:
            self._emit_status(force=True)

    def _cmd_scan_ports(self) -> None:
        self.command_logged.emit("TX", "SCAN_PORTS")
        ports = self._controller.list_serial_ports()
        names = ", ".join(p.port for p in ports) if ports else "none"
        self.command_logged.emit("RX", f"Found {len(ports)} port(s): {names}")
        self.ports_discovered.emit(ports)

    def _cmd_connect(self, port: str, limits: VoltageLimits) -> None:
        self.command_logged.emit(
            "TX", f"CONNECT {port} (DUT limits {limits.dut_min_mv}–{limits.dut_max_mv} mV)"
        )
        self._controller.connect(port, voltage_limits=limits)
        self.command_logged.emit("TX", "USE_SOURCE_METER")
        self._controller.use_source_meter()
        # SAFETY: DUT power remains OFF until explicitly enabled by user.
        # On real PPK2 (ppk2-api 0.9.2), measurements start automatically once the
        # first validated voltage setpoint is applied (start_measuring requires current_vdd).
        self.command_logged.emit(
            "RX", f"CONNECTED to {port} (Source Meter mode, DUT power OFF)"
        )
        self.connected_changed.emit(True, self._controller.is_mock)

    def _cmd_disconnect(self) -> None:
        self.command_logged.emit("TX", "DISCONNECT (STOP_MEASURING + DUT OFF)")
        self._controller.disconnect()
        self.command_logged.emit("RX", "DISCONNECTED safely")
        self.connected_changed.emit(False, self._controller.is_mock)

    def _cmd_set_limits(self, limits: VoltageLimits) -> None:
        self._controller.set_voltage_limits(limits)
        self.command_logged.emit(
            "TX", f"SET_DUT_LIMITS {limits.dut_min_mv}–{limits.dut_max_mv} mV"
        )

    def _cmd_set_hw_mode(self, mode: str) -> None:
        mode_upper = mode.upper()
        if mode_upper == "AMPERE_MODE":
            self.command_logged.emit("TX", "USE_AMPERE_METER")
            self._controller.use_ampere_meter()
            self.command_logged.emit("RX", "OK mode = AMPERE_MODE (external DUT supply required)")
        else:
            self.command_logged.emit("TX", "USE_SOURCE_METER")
            self._controller.use_source_meter()
            self.command_logged.emit("RX", "OK mode = SOURCE_METER (DUT power OFF until enabled)")

    def _cmd_set_voltage(self, voltage_mv: int) -> None:
        self.command_logged.emit(
            "TX", f"SET_SOURCE_VOLTAGE {voltage_mv / 1000.0:.3f} V ({voltage_mv} mV)"
        )
        applied = self._controller.set_source_voltage(voltage_mv)
        self.command_logged.emit(
            "RX", f"OK voltage setpoint = {applied / 1000.0:.3f} V ({applied} mV)"
        )
        if not self._controller.get_status().measuring:
            self.command_logged.emit("TX", "START_MEASURING")
            self._controller.start_measuring()
            self.command_logged.emit("RX", "OK current streaming started")
        self.voltage_applied.emit(applied)

    def _cmd_set_dut_power(self, enabled: bool) -> None:
        state_str = "ON" if enabled else "OFF"
        self.command_logged.emit("TX", f"TOGGLE_DUT_POWER {state_str}")
        self._controller.set_dut_power(enabled)
        self.command_logged.emit("RX", f"OK DUT power = {state_str}")

    def _cmd_start_measuring(self) -> None:
        self.command_logged.emit("TX", "START_MEASURING")
        self._controller.start_measuring()
        self.command_logged.emit("RX", "OK current streaming started")

    def _cmd_stop_measuring(self) -> None:
        self.command_logged.emit("TX", "STOP_MEASURING")
        self._controller.stop_measuring()
        self.command_logged.emit("RX", "OK current streaming stopped")

    def _poll_measurements(self) -> bool:
        try:
            with self._io_lock:
                batch = self._controller.read_measurements()
        except HardwareDisconnectedError as exc:
            logger.error("Hardware disconnected while reading measurements: %s", exc)
            self.device_disconnected.emit(str(exc))
            self.connected_changed.emit(False, self._controller.is_mock)
            self._emit_status(force=True)
            return False
        except Exception as exc:
            logger.warning("Measurement read error: %s", exc)
            self.command_error.emit("read_measurements", str(exc))
            return False

        if batch is not None:
            self.measurement_received.emit(batch)
            return True
        return False

    def _emit_status(self, force: bool = False) -> None:
        if force:
            self._last_status_emit = time.monotonic()
            with self._io_lock:
                status: HardwareStatus = self._controller.get_status()
            self.status_changed.emit(status)
