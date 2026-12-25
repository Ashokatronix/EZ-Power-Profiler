"""Minimal stdlib-only stdio MCP server (JSON-RPC 2.0) for EZ Power Profiler.

Exposes the headless backend automation service (`automation/service.py`) to any
MCP-compatible AI development tool with zero GUI/PySide6 dependency, zero network
ports, and zero extra framework dependencies.

Transport contract:
- Newline-delimited JSON-RPC 2.0 over UTF-8 stdin/stdout.
- Global sys.stdout is redirected to sys.stderr so stray prints never corrupt framing.
- Notifications (messages without an 'id') never receive a response.
- Physical COM ports (e.g. COM10) are exclusive: close the GUI before capturing on
  real hardware, or pass mock=true for safe offline tests.
"""

from __future__ import annotations

import json
import logging
import signal
import sys
import threading
from typing import Any

# Preserve original stdout strictly for JSON-RPC 2.0 frames; redirect global stdout to stderr
# BEFORE importing backend modules.
_PROTO_OUT = sys.stdout
if hasattr(_PROTO_OUT, "reconfigure"):
    try:
        _PROTO_OUT.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stdin, "reconfigure"):
    try:
        sys.stdin.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
if hasattr(sys.stderr, "reconfigure"):
    try:
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
sys.stdout = sys.stderr

logging.basicConfig(
    level=logging.WARNING,
    stream=sys.stderr,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)

from automation.service import (  # noqa: E402
    AutomationError,
    ValidationAutomationError,
    check_voltage,
    get_session_stats,
    get_status,
    list_ports,
    list_profiles,
    list_sessions,
    run_capture,
    run_simulation,
    validate_profile,
)
from automation.test_session import (  # noqa: E402
    get_test_session_stats,
    get_test_session_status,
    mark_test_session,
    shutdown_all_active_test_sessions,
    start_test_session_async,
    stop_test_session,
)
from config.settings import APP_VERSION  # noqa: E402

_SUPPORTED_PROTOCOL_VERSION = "2024-11-05"
_MAX_CAPTURE_DURATION_S = 300.0
_MAX_PRETRIGGER_S = 30.0
_MAX_SIM_DURATION_S = 300.0

_CANCEL_EVENT = threading.Event()
_OUT_LOCK = threading.Lock()

_SERVER_INSTRUCTIONS = (
    "EZ Power Profiler MCP Server exposes headless Nordic PPK2 current profiling, "
    "voltage safety validation, battery simulation, and saved-session analysis tools. "
    "Physical COM ports (e.g., COM10) are exclusive: close the GUI before capturing on "
    "real hardware, or pass mock=true for safe offline testing. DUT power stays OFF "
    "unless power_on=true is explicitly passed in Source Meter mode."
)

_TOOLS: list[dict[str, Any]] = [
    {
        "name": "ppk2_list_ports",
        "description": (
            "List detected serial ports and flag likely Nordic PPK2 devices. "
            "Physical COM ports are exclusive to one process; pass mock=true for offline testing."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mock": {"type": "boolean", "default": False, "description": "Return synthetic mock port."}
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_status",
        "description": "Return app version, active voltage limits, battery profile counts, and latest session summary.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_check_voltage",
        "description": "Validate a voltage setpoint (mV) against PPK2 bounds (800–5000 mV) and DUT limits without connecting.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "mv": {"type": "integer", "description": "Requested voltage in integer millivolts."},
                "min_mv": {"type": "integer", "description": "Optional override DUT min limit (mV)."},
                "max_mv": {"type": "integer", "description": "Optional override DUT max limit (mV)."},
            },
            "required": ["mv"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_capture",
        "description": (
            "Run a headless PPK2 current capture (max 300 s) with strict safety interlocks. "
            "Close the GUI before opening a real COM port, or pass mock=true for offline testing. "
            "DUT power stays OFF unless power_on=true is explicitly passed (rejected in ampere mode). "
            "pretrigger_s is a settling/warmup discard window after power-on and before measurement."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "port": {"type": "string", "description": "Serial port (e.g., COM10). Required unless mock=true."},
                "mock": {"type": "boolean", "default": False, "description": "Use synthetic Mock PPK2 backend."},
                "duration_s": {
                    "type": "number",
                    "exclusiveMinimum": 0,
                    "maximum": _MAX_CAPTURE_DURATION_S,
                    "description": "Active measurement window in seconds (max 300).",
                },
                "voltage_mv": {"type": "integer", "description": "Source voltage in integer mV (default from settings: 3300)."},
                "mode": {"type": "string", "enum": ["source", "ampere"], "default": "source"},
                "power_on": {"type": "boolean", "default": False, "description": "Explicitly energize DUT output (source mode only)."},
                "pretrigger_s": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": _MAX_PRETRIGGER_S,
                    "default": 1.0,
                    "description": "Warmup/settling discard window (s) after power-on before measurement.",
                },
                "battery": {"type": "string", "description": "Optional 'Manufacturer:Model' for life estimate."},
                "capacity_mah": {"type": "number", "exclusiveMinimum": 0, "description": "Optional capacity override (mAh)."},
                "out_csv": {"type": "string", "description": "Optional output CSV file path."},
                "out_summary": {"type": "string", "description": "Optional output summary JSON path."},
                "raw_npz": {"type": "string", "description": "Optional output compressed NumPy .npz path."},
                "max_waveform_points": {"type": "integer", "minimum": 0, "maximum": 5000, "default": 0},
            },
            "required": ["duration_s"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_simulate",
        "description": (
            "Run a headless battery discharge simulation (max wall-clock cap 300 s, including capacity mode). "
            "Close the GUI before opening a real COM port, or pass mock=true for offline testing. "
            "DUT power stays OFF unless power_on=true is explicitly passed."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "mode": {"type": "string", "enum": ["time", "capacity"]},
                "battery": {"type": "string", "description": "Battery spec 'Manufacturer:Model'."},
                "port": {"type": "string", "description": "Serial port (e.g., COM10). Required unless mock=true."},
                "mock": {"type": "boolean", "default": False},
                "duration_s": {"type": "number", "exclusiveMinimum": 0, "maximum": _MAX_SIM_DURATION_S},
                "max_duration_s": {"type": "number", "exclusiveMinimum": 0, "maximum": _MAX_SIM_DURATION_S, "default": _MAX_SIM_DURATION_S},
                "initial_soc_pct": {"type": "number", "exclusiveMinimum": 0, "maximum": 100, "default": 100.0},
                "effective_capacity_mah": {"type": "number", "exclusiveMinimum": 0},
                "power_on": {"type": "boolean", "default": False},
                "out_dir": {"type": "string", "description": "Optional override directory for saved session output."},
            },
            "required": ["mode", "battery"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_list_sessions",
        "description": "List recent saved simulation sessions on disk.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_session_stats",
        "description": "Compute full-run or time-sliced statistics from a saved session CSV on disk.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "t_start_s": {"type": "number"},
                "t_end_s": {"type": "number"},
            },
            "required": ["session_id"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_list_profiles",
        "description": "List available battery catalog entries and discharge profiles.",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_validate_profile",
        "description": "Validate a CSV or JSON battery discharge curve file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path to CSV or JSON profile file."},
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_test_session_start",
        "description": (
            "Start a bounded background EZTag test session capturing PPK2 current and UART concurrently. "
            "Returns immediately with session_id and out_dir so you can poll ppk2_test_session_status, "
            "record manual button/phone actions via ppk2_test_session_mark, and stop via ppk2_test_session_stop. "
            "DUT power stays OFF unless power_on=true is explicitly passed. Close the GUI before using real ports, "
            "or pass mock=true for offline testing. Power-off command success never proves the DUT rail is 0 V."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "ppk2_port": {"type": "string", "description": "PPK2 serial port (e.g., COM10). Required unless mock=true."},
                "uart_port": {"type": "string", "description": "UART serial port (e.g., COM8). Required unless mock=true."},
                "baudrate": {"type": "integer", "minimum": 1, "default": 115200},
                "voltage_mv": {"type": "integer", "description": "Source voltage in integer mV (default from settings: 3300)."},
                "duration_s": {"type": "number", "exclusiveMinimum": 0, "maximum": _MAX_CAPTURE_DURATION_S},
                "out_dir": {"type": "string", "description": "Evidence bundle output directory."},
                "power_on": {"type": "boolean", "default": False, "description": "Explicitly command PPK2 DUT output ON."},
                "pretrigger_s": {"type": "number", "minimum": 0, "maximum": _MAX_PRETRIGGER_S, "default": 0.0},
                "label": {"type": "string", "default": ""},
                "mock": {"type": "boolean", "default": False},
            },
            "required": ["duration_s", "out_dir"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_test_session_status",
        "description": "Return live or final test-session status, recent UART lines, events, errors, and power-off command result.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "session_dir": {"type": "string"},
                "tail": {"type": "integer", "minimum": 1, "maximum": 200, "default": 20},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_test_session_mark",
        "description": "Record a manual user action note (e.g. button press or phone action) into the active test session.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "session_dir": {"type": "string"},
                "text": {"type": "string", "description": "Description of the manual action."},
            },
            "required": ["text"],
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_test_session_stop",
        "description": "Stop an active test session cleanly, command PPK2 output OFF, and return the summary/shutdown report.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "session_dir": {"type": "string"},
                "timeout_s": {"type": "number", "minimum": 0.5, "maximum": 30.0, "default": 5.0},
            },
            "additionalProperties": False,
        },
    },
    {
        "name": "ppk2_test_session_stats",
        "description": "Compute duration, avg/min/max/p95 current, and charge for a selected time window from raw evidence.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "session_dir": {"type": "string"},
                "t_start_s": {"type": "number"},
                "t_end_s": {"type": "number"},
            },
            "additionalProperties": False,
        },
    },
]


def _send_frame(payload: dict[str, Any]) -> None:
    line = json.dumps(payload, separators=(",", ":"), ensure_ascii=False)
    with _OUT_LOCK:
        _PROTO_OUT.write(line + "\n")
        _PROTO_OUT.flush()


def _send_result(msg_id: Any, result: dict[str, Any]) -> None:
    _send_frame({"jsonrpc": "2.0", "id": msg_id, "result": result})


def _send_error(msg_id: Any, code: int, message: str, data: Any = None) -> None:
    err: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        err["data"] = data
    _send_frame({"jsonrpc": "2.0", "id": msg_id, "error": err})


def _tool_response(payload: dict[str, Any], is_error: bool = False) -> dict[str, Any]:
    return {
        "content": [
            {
                "type": "text",
                "text": json.dumps(payload, ensure_ascii=False),
            }
        ],
        "isError": bool(is_error),
    }


def _dispatch_tool(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(arguments, dict):
        raise ValidationAutomationError("invalid_params", "Tool arguments must be a JSON object.")

    if name == "ppk2_list_ports":
        return list_ports(mock=bool(arguments.get("mock", False)))

    if name == "ppk2_status":
        return get_status()

    if name == "ppk2_check_voltage":
        if "mv" not in arguments:
            raise ValidationAutomationError("missing_argument", "Parameter 'mv' is required.")
        return check_voltage(
            mv=arguments["mv"],
            min_mv=arguments.get("min_mv"),
            max_mv=arguments.get("max_mv"),
        )

    if name == "ppk2_capture":
        if "duration_s" not in arguments:
            raise ValidationAutomationError("missing_argument", "Parameter 'duration_s' is required.")
        duration_s = float(arguments["duration_s"])
        if duration_s > _MAX_CAPTURE_DURATION_S:
            raise ValidationAutomationError(
                "duration_limit_exceeded",
                f"MCP ppk2_capture duration_s ({duration_s}) exceeds safe cap of {_MAX_CAPTURE_DURATION_S} s.",
                details={"duration_s": duration_s, "max_duration_s": _MAX_CAPTURE_DURATION_S},
            )
        pretrigger_s = float(arguments.get("pretrigger_s", 1.0))
        if pretrigger_s > _MAX_PRETRIGGER_S:
            raise ValidationAutomationError(
                "pretrigger_limit_exceeded",
                f"MCP ppk2_capture pretrigger_s ({pretrigger_s}) exceeds safe cap of {_MAX_PRETRIGGER_S} s.",
                details={"pretrigger_s": pretrigger_s, "max_pretrigger_s": _MAX_PRETRIGGER_S},
            )
        return run_capture(
            port=arguments.get("port"),
            mock=bool(arguments.get("mock", False)),
            duration_s=duration_s,
            voltage_mv=arguments.get("voltage_mv"),
            mode=str(arguments.get("mode", "source")),
            power_on=bool(arguments.get("power_on", False)),
            pretrigger_s=pretrigger_s,
            battery=arguments.get("battery"),
            capacity_mah=arguments.get("capacity_mah"),
            out_csv=arguments.get("out_csv"),
            out_summary=arguments.get("out_summary"),
            raw_npz=arguments.get("raw_npz"),
            max_waveform_points=int(arguments.get("max_waveform_points", 0)),
            cancel_event=_CANCEL_EVENT,
        )

    if name == "ppk2_simulate":
        if "mode" not in arguments or "battery" not in arguments:
            raise ValidationAutomationError("missing_argument", "Parameters 'mode' and 'battery' are required.")
        raw_dur = arguments.get("duration_s")
        if raw_dur is not None and float(raw_dur) > _MAX_SIM_DURATION_S:
            raise ValidationAutomationError(
                "duration_limit_exceeded",
                f"MCP ppk2_simulate duration_s ({raw_dur}) exceeds safe cap of {_MAX_SIM_DURATION_S} s.",
                details={"duration_s": raw_dur, "max_duration_s": _MAX_SIM_DURATION_S},
            )
        raw_max_dur = arguments.get("max_duration_s", _MAX_SIM_DURATION_S)
        max_dur = float(raw_max_dur)
        if max_dur > _MAX_SIM_DURATION_S or max_dur <= 0.0:
            raise ValidationAutomationError(
                "max_duration_limit_exceeded",
                f"MCP ppk2_simulate max_duration_s ({max_dur}) must be in (0, {_MAX_SIM_DURATION_S}] s.",
                details={"max_duration_s": max_dur, "cap_s": _MAX_SIM_DURATION_S},
            )
        return run_simulation(
            mode=str(arguments["mode"]),
            battery=str(arguments["battery"]),
            duration_s=float(raw_dur) if raw_dur is not None else None,
            max_duration_s=max_dur,
            initial_soc_pct=float(arguments.get("initial_soc_pct", 100.0)),
            effective_capacity_mah=arguments.get("effective_capacity_mah"),
            port=arguments.get("port"),
            mock=bool(arguments.get("mock", False)),
            power_on=bool(arguments.get("power_on", False)),
            out_dir=arguments.get("out_dir"),
            cancel_event=_CANCEL_EVENT,
        )

    if name == "ppk2_list_sessions":
        return list_sessions(limit=int(arguments.get("limit", 20)))

    if name == "ppk2_session_stats":
        if "session_id" not in arguments:
            raise ValidationAutomationError("missing_argument", "Parameter 'session_id' is required.")
        return get_session_stats(
            session_id=str(arguments["session_id"]),
            t_start_s=arguments.get("t_start_s"),
            t_end_s=arguments.get("t_end_s"),
        )

    if name == "ppk2_list_profiles":
        return list_profiles()

    if name == "ppk2_validate_profile":
        if "path" not in arguments:
            raise ValidationAutomationError("missing_argument", "Parameter 'path' is required.")
        return validate_profile(path=str(arguments["path"]))

    if name == "ppk2_test_session_start":
        if "duration_s" not in arguments or "out_dir" not in arguments:
            raise ValidationAutomationError("missing_argument", "Parameters 'duration_s' and 'out_dir' are required.")
        return start_test_session_async(
            ppk2_port=arguments.get("ppk2_port"),
            uart_port=arguments.get("uart_port"),
            baudrate=int(arguments.get("baudrate", 115200)),
            voltage_mv=arguments.get("voltage_mv"),
            duration_s=float(arguments["duration_s"]),
            out_dir=str(arguments["out_dir"]),
            power_on=bool(arguments.get("power_on", False)),
            pretrigger_s=float(arguments.get("pretrigger_s", 0.0)),
            mock=bool(arguments.get("mock", False)),
            label=str(arguments.get("label", "")),
        )

    if name == "ppk2_test_session_status":
        return get_test_session_status(
            session_dir=arguments.get("session_dir"),
            session_id=arguments.get("session_id"),
            tail=int(arguments.get("tail", 20)),
        )

    if name == "ppk2_test_session_mark":
        if "text" not in arguments:
            raise ValidationAutomationError("missing_argument", "Parameter 'text' is required.")
        return mark_test_session(
            text=str(arguments["text"]),
            session_dir=arguments.get("session_dir"),
            session_id=arguments.get("session_id"),
            source="mcp_assistant",
        )

    if name == "ppk2_test_session_stop":
        return stop_test_session(
            session_dir=arguments.get("session_dir"),
            session_id=arguments.get("session_id"),
            timeout_s=float(arguments.get("timeout_s", 5.0)),
        )

    if name == "ppk2_test_session_stats":
        return get_test_session_stats(
            session_dir=arguments.get("session_dir"),
            session_id=arguments.get("session_id"),
            t_start_s=arguments.get("t_start_s"),
            t_end_s=arguments.get("t_end_s"),
        )

    raise ValidationAutomationError("unknown_tool", f"Unknown tool: '{name}'.", details={"tool": name})


def _handle_request(msg: dict[str, Any]) -> None:
    has_id = "id" in msg
    msg_id = msg.get("id")
    method = msg.get("method")
    params = msg.get("params")

    if not isinstance(method, str):
        if has_id:
            _send_error(msg_id, -32600, "Invalid Request: missing or non-string 'method'.")
        return

    # Notifications (no id) NEVER receive a response per JSON-RPC 2.0 / MCP spec
    if not has_id:
        if method == "notifications/cancelled":
            _CANCEL_EVENT.set()
        return

    if method == "initialize":
        req_ver = params.get("protocolVersion") if isinstance(params, dict) else None
        proto_ver = str(req_ver) if isinstance(req_ver, str) and req_ver else _SUPPORTED_PROTOCOL_VERSION
        _send_result(
            msg_id,
            {
                "protocolVersion": proto_ver,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "ez-power-profiler", "version": APP_VERSION},
                "instructions": _SERVER_INSTRUCTIONS,
            },
        )
        return

    if method == "ping":
        _send_result(msg_id, {})
        return

    if method == "tools/list":
        _send_result(msg_id, {"tools": _TOOLS})
        return

    if method == "tools/call":
        if not isinstance(params, dict) or not isinstance(params.get("name"), str):
            _send_error(msg_id, -32602, "Invalid params: 'name' string is required.")
            return
        tool_name = params["name"]
        tool_args = params.get("arguments", {})
        if tool_args is None:
            tool_args = {}
        if not isinstance(tool_args, dict):
            _send_error(msg_id, -32602, "Invalid params: 'arguments' must be an object.")
            return
        # Clear any prior cancellation only before starting a fresh request
        _CANCEL_EVENT.clear()
        try:
            payload = _dispatch_tool(tool_name, tool_args)
            is_err = payload.get("ok") is False
            _send_result(msg_id, _tool_response(payload, is_error=is_err))
        except AutomationError as exc:
            _send_result(msg_id, _tool_response(exc.to_dict(), is_error=True))
        except (TypeError, ValueError) as exc:
            err = ValidationAutomationError("invalid_arguments", str(exc)).to_dict()
            _send_result(msg_id, _tool_response(err, is_error=True))
        except Exception as exc:
            logging.getLogger("mcp_server").exception("Tool '%s' failed", tool_name)
            err = {
                "ok": False,
                "error": {
                    "code": "unexpected_error",
                    "message": str(exc),
                    "details": {"type": type(exc).__name__},
                },
            }
            _send_result(msg_id, _tool_response(err, is_error=True))
        return

    _send_error(msg_id, -32601, f"Method not found: '{method}'.")


def _install_signal_handlers() -> None:
    def _handler(_signum, _frame) -> None:
        _CANCEL_EVENT.set()

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handler)
            except (OSError, ValueError):
                pass


def main() -> int:
    _install_signal_handlers()
    try:
        for raw_line in sys.stdin:
            if _CANCEL_EVENT.is_set():
                break
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                _send_error(None, -32700, f"Parse error: {exc.msg}")
                continue
            if not isinstance(msg, dict):
                _send_error(None, -32600, "Invalid Request: JSON payload must be an object.")
                continue
            _handle_request(msg)
    finally:
        _CANCEL_EVENT.set()
        shutdown_all_active_test_sessions("MCP server shutting down (EOF/signal)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
