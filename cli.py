"""Headless JSON CLI for EZ Power Profiler (zero GUI/PySide6 dependency).

Exit codes:
    0 = Success
    1 = Runtime / hardware / unexpected error
    2 = Invalid CLI arguments, input validation failure, or safety rejection
    3 = Serial port missing or busy (device_busy_or_missing)
"""

from __future__ import annotations

import argparse
import json
import logging
import signal
import sys
import threading
from typing import Any, NoReturn

# Preserve the real stdout strictly for JSON output; redirect global sys.stdout to stderr
# BEFORE importing backend modules so stray print() calls can never corrupt JSON output.
_REAL_STDOUT = sys.stdout
if hasattr(_REAL_STDOUT, "reconfigure"):
    try:
        _REAL_STDOUT.reconfigure(encoding="utf-8", errors="replace")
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
    run_test_session,
    stop_test_session,
)

_CANCEL_EVENT = threading.Event()


def _emit_json(payload: dict[str, Any], pretty: bool = False) -> None:
    text = json.dumps(payload, indent=2 if pretty else None, ensure_ascii=False)
    _REAL_STDOUT.write(text + "\n")
    _REAL_STDOUT.flush()


class _JsonArgumentParser(argparse.ArgumentParser):
    """ArgumentParser subclass that emits structured JSON errors and exits with code 2."""

    def error(self, message: str) -> NoReturn:
        _emit_json(
            {
                "ok": False,
                "error": {
                    "code": "invalid_arguments",
                    "message": message,
                    "details": {},
                },
            },
            pretty=False,
        )
        raise SystemExit(2)


def _add_pretty_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")


def _build_parser() -> _JsonArgumentParser:
    parser = _JsonArgumentParser(
        prog="cli.py",
        description="EZ Power Profiler headless automation CLI (JSON stdout, zero GUI).",
    )
    parser.add_argument("--pretty", action="store_true", help="Pretty-print JSON output.")
    sub = parser.add_subparsers(dest="command", required=True)

    # ports
    p_ports = sub.add_parser("ports", help="List detected serial ports and flag likely PPK2 devices.")
    p_ports.add_argument("--mock", action="store_true", help="Return synthetic Mock PPK2 port.")
    _add_pretty_arg(p_ports)

    # status
    p_status = sub.add_parser("status", help="Show version, limits, catalog counts, and latest session.")
    _add_pretty_arg(p_status)

    # voltage-check
    p_vc = sub.add_parser("voltage-check", help="Validate voltage against PPK2 and DUT limits without connecting.")
    p_vc.add_argument("--mv", type=int, required=True, help="Voltage in integer millivolts.")
    p_vc.add_argument("--min", dest="min_mv", type=int, default=None, help="Override DUT min limit (mV).")
    p_vc.add_argument("--max", dest="max_mv", type=int, default=None, help="Override DUT max limit (mV).")
    _add_pretty_arg(p_vc)

    # capture
    p_cap = sub.add_parser("capture", help="Run a headless current capture on PPK2 or mock.")
    target_cap = p_cap.add_mutually_exclusive_group(required=True)
    target_cap.add_argument("--port", type=str, help="Serial port (e.g. COM10).")
    target_cap.add_argument("--mock", action="store_true", help="Use synthetic Mock PPK2 backend.")
    p_cap.add_argument("--duration", type=float, required=True, help="Measurement window duration (seconds).")
    p_cap.add_argument("--voltage-mv", type=int, default=None, help="Source voltage in mV (default from settings: 3300).")
    p_cap.add_argument("--mode", choices=("source", "ampere"), default="source", help="PPK2 measurement mode.")
    p_cap.add_argument("--power-on", action="store_true", help="Explicitly energize DUT output (Source mode only).")
    p_cap.add_argument(
        "--pretrigger-s",
        type=float,
        default=1.0,
        help="Warmup/settling discard window (seconds) after power-on and before measurement.",
    )
    p_cap.add_argument("--battery", type=str, default=None, help="Battery spec 'Manufacturer:Model' for life estimate.")
    p_cap.add_argument("--capacity-mah", type=float, default=None, help="Override battery capacity (mAh) for life estimate.")
    p_cap.add_argument("--out-csv", type=str, default=None, help="Write streamed CSV measurements to this path.")
    p_cap.add_argument("--out-summary", type=str, default=None, help="Write JSON summary to this path.")
    p_cap.add_argument("--raw-npz", type=str, default=None, help="Write NumPy .npz waveform archive to this path.")
    p_cap.add_argument("--waveform-points", type=int, default=0, help="Include downsampled waveform points in JSON.")
    _add_pretty_arg(p_cap)

    # simulate
    p_sim = sub.add_parser("simulate", help="Run an automated battery discharge simulation.")
    p_sim.add_argument("--mode", choices=("time", "capacity"), required=True, help="Simulation mode.")
    p_sim.add_argument("--battery", type=str, required=True, help="Battery spec 'Manufacturer:Model'.")
    target_sim = p_sim.add_mutually_exclusive_group(required=True)
    target_sim.add_argument("--port", type=str, help="Serial port (e.g. COM10).")
    target_sim.add_argument("--mock", action="store_true", help="Use synthetic Mock PPK2 backend.")
    p_sim.add_argument("--duration", type=float, default=None, help="Duration in seconds (required for time mode).")
    p_sim.add_argument("--max-duration", type=float, default=None, help="Safety wall-clock cap in seconds.")
    p_sim.add_argument("--soc", type=float, default=100.0, help="Initial state of charge percent (0-100].")
    p_sim.add_argument("--effective-capacity-mah", type=float, default=None, help="Override effective capacity (mAh).")
    p_sim.add_argument("--power-on", action="store_true", help="Explicitly energize DUT output.")
    p_sim.add_argument("--out-dir", type=str, default=None, help="Override output sessions directory.")
    _add_pretty_arg(p_sim)

    # sessions
    p_sess = sub.add_parser("sessions", help="List or inspect saved simulation sessions.")
    sess_sub = p_sess.add_subparsers(dest="sessions_command", required=True)
    p_slist = sess_sub.add_parser("list", help="List recent saved sessions.")
    p_slist.add_argument("--limit", type=int, default=20, help="Maximum sessions to return.")
    _add_pretty_arg(p_slist)
    p_sstats = sess_sub.add_parser("stats", help="Compute full-run or sliced stats for a session.")
    p_sstats.add_argument("session_id", type=str, help="Session ID folder name.")
    p_sstats.add_argument("--t-start", type=float, default=None, help="Slice start time (seconds).")
    p_sstats.add_argument("--t-end", type=float, default=None, help="Slice end time (seconds).")
    _add_pretty_arg(p_sstats)

    # profiles
    p_prof = sub.add_parser("profiles", help="List or validate battery discharge profiles.")
    prof_sub = p_prof.add_subparsers(dest="profiles_command", required=True)
    p_plist = prof_sub.add_parser("list", help="List bundled and user battery profiles.")
    _add_pretty_arg(p_plist)
    p_pval = prof_sub.add_parser("validate", help="Validate a CSV/JSON discharge curve file.")
    p_pval.add_argument("path", type=str, help="Path to CSV or JSON profile file.")
    _add_pretty_arg(p_pval)

    # test-session (EZTag concurrent PPK2 + UART evidence capture)
    p_ts = sub.add_parser("test-session", help="Run/monitor/stop bounded concurrent PPK2 + UART EZTag test sessions.")
    ts_sub = p_ts.add_subparsers(dest="ts_command", required=True)

    p_ts_start = ts_sub.add_parser("start", help="Start a bounded concurrent PPK2 + UART test session.")
    p_ts_start.add_argument("--ppk2-port", type=str, default=None, help="PPK2 serial port (e.g. COM10). Required unless --mock.")
    p_ts_start.add_argument("--uart-port", type=str, default=None, help="UART serial port (e.g. COM8). Required unless --mock.")
    p_ts_start.add_argument("--baud", type=int, default=115200, help="UART baudrate (default: 115200).")
    p_ts_start.add_argument("--voltage-mv", type=int, default=None, help="Source voltage in mV (default from settings: 3300).")
    p_ts_start.add_argument("--duration", type=float, required=True, help="Bounded capture duration in seconds (max 300).")
    p_ts_start.add_argument("--out-dir", type=str, required=True, help="Evidence bundle output directory.")
    p_ts_start.add_argument("--power-on", action="store_true", help="Explicitly command PPK2 DUT output ON (OFF by default).")
    p_ts_start.add_argument("--pretrigger-s", type=float, default=0.0, help="Optional warmup/settling discard window (seconds).")
    p_ts_start.add_argument("--label", type=str, default="", help="Optional human label for the test run.")
    p_ts_start.add_argument("--mock", action="store_true", help="Use synthetic mock PPK2 + UART streams (no real hardware).")
    _add_pretty_arg(p_ts_start)

    p_ts_status = ts_sub.add_parser("status", help="Read live or final status, recent UART lines, and events.")
    t_st_grp = p_ts_status.add_mutually_exclusive_group(required=True)
    t_st_grp.add_argument("--session-dir", type=str, default=None, help="Evidence bundle directory.")
    t_st_grp.add_argument("--session-id", type=str, default=None, help="Active session ID.")
    p_ts_status.add_argument("--tail", type=int, default=20, help="Number of recent UART lines/events to return.")
    _add_pretty_arg(p_ts_status)

    p_ts_mark = ts_sub.add_parser("mark", help="Record a manual user action note (e.g. button press, phone action).")
    t_mk_grp = p_ts_mark.add_mutually_exclusive_group(required=True)
    t_mk_grp.add_argument("--session-dir", type=str, default=None, help="Evidence bundle directory.")
    t_mk_grp.add_argument("--session-id", type=str, default=None, help="Active session ID.")
    p_ts_mark.add_argument("--text", type=str, required=True, help="Note text describing manual action.")
    _add_pretty_arg(p_ts_mark)

    p_ts_stop = ts_sub.add_parser("stop", help="Request clean stop and report PPK2 power-off command result.")
    t_sp_grp = p_ts_stop.add_mutually_exclusive_group(required=True)
    t_sp_grp.add_argument("--session-dir", type=str, default=None, help="Evidence bundle directory.")
    t_sp_grp.add_argument("--session-id", type=str, default=None, help="Active session ID.")
    p_ts_stop.add_argument("--timeout-s", type=float, default=5.0, help="Max seconds to wait for summary.json.")
    _add_pretty_arg(p_ts_stop)

    p_ts_stats = ts_sub.add_parser("stats", help="Compute duration, avg/min/max/p95 current, and charge for a time range.")
    t_sa_grp = p_ts_stats.add_mutually_exclusive_group(required=True)
    t_sa_grp.add_argument("--session-dir", type=str, default=None, help="Evidence bundle directory.")
    t_sa_grp.add_argument("--session-id", type=str, default=None, help="Active session ID.")
    p_ts_stats.add_argument("--t-start", type=float, default=None, help="Slice start time (seconds).")
    p_ts_stats.add_argument("--t-end", type=float, default=None, help="Slice end time (seconds).")
    _add_pretty_arg(p_ts_stats)

    return parser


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


def main(argv: list[str] | None = None) -> int:
    _install_signal_handlers()
    parser = _build_parser()
    args = parser.parse_args(argv)
    pretty = bool(getattr(args, "pretty", False))

    try:
        if args.command == "ports":
            result = list_ports(mock=bool(args.mock))
        elif args.command == "status":
            result = get_status()
        elif args.command == "voltage-check":
            result = check_voltage(mv=args.mv, min_mv=args.min_mv, max_mv=args.max_mv)
        elif args.command == "capture":
            result = run_capture(
                port=args.port,
                mock=bool(args.mock),
                duration_s=args.duration,
                voltage_mv=args.voltage_mv,
                mode=args.mode,
                power_on=bool(args.power_on),
                pretrigger_s=args.pretrigger_s,
                battery=args.battery,
                capacity_mah=args.capacity_mah,
                out_csv=args.out_csv,
                out_summary=args.out_summary,
                raw_npz=args.raw_npz,
                max_waveform_points=args.waveform_points,
                cancel_event=_CANCEL_EVENT,
            )
        elif args.command == "simulate":
            result = run_simulation(
                mode=args.mode,
                battery=args.battery,
                duration_s=args.duration,
                max_duration_s=args.max_duration,
                initial_soc_pct=args.soc,
                effective_capacity_mah=args.effective_capacity_mah,
                port=args.port,
                mock=bool(args.mock),
                power_on=bool(args.power_on),
                out_dir=args.out_dir,
                cancel_event=_CANCEL_EVENT,
            )
        elif args.command == "sessions":
            if args.sessions_command == "list":
                result = list_sessions(limit=args.limit)
            else:
                result = get_session_stats(
                    session_id=args.session_id,
                    t_start_s=args.t_start,
                    t_end_s=args.t_end,
                )
        elif args.command == "profiles":
            if args.profiles_command == "list":
                result = list_profiles()
            else:
                result = validate_profile(path=args.path)
        elif args.command == "test-session":
            if args.ts_command == "start":
                def _stream_to_stderr(line: str) -> None:
                    sys.stderr.write(line + "\n")
                    sys.stderr.flush()

                result = run_test_session(
                    ppk2_port=args.ppk2_port,
                    uart_port=args.uart_port,
                    voltage_mv=args.voltage_mv,
                    duration_s=args.duration,
                    out_dir=args.out_dir,
                    baudrate=args.baud,
                    power_on=bool(args.power_on),
                    pretrigger_s=args.pretrigger_s,
                    mock=bool(args.mock),
                    label=args.label,
                    cancel_event=_CANCEL_EVENT,
                    on_live=_stream_to_stderr,
                )
            elif args.ts_command == "status":
                result = get_test_session_status(
                    session_dir=args.session_dir,
                    session_id=args.session_id,
                    tail=args.tail,
                )
            elif args.ts_command == "mark":
                result = mark_test_session(
                    text=args.text,
                    session_dir=args.session_dir,
                    session_id=args.session_id,
                    source="cli_user",
                )
            elif args.ts_command == "stop":
                result = stop_test_session(
                    session_dir=args.session_dir,
                    session_id=args.session_id,
                    timeout_s=args.timeout_s,
                )
            else:
                result = get_test_session_stats(
                    session_dir=args.session_dir,
                    session_id=args.session_id,
                    t_start_s=args.t_start,
                    t_end_s=args.t_end,
                )
        else:
            _emit_json(
                {
                    "ok": False,
                    "error": {
                        "code": "unknown_command",
                        "message": f"Unknown command: {args.command}",
                        "details": {},
                    },
                },
                pretty=pretty,
            )
            return 2

        _emit_json(result, pretty=pretty)
        if result.get("ok") is False:
            err_code = str((result.get("error") or {}).get("code", ""))
            if err_code in (
                "device_busy_or_missing",
                "uart_port_busy_or_missing",
                "ppk2_port_busy",
                "port_conflict",
                "device_disconnected",
            ):
                return 3
            return 1
        return 0
    except AutomationError as exc:
        _emit_json(exc.to_dict(), pretty=pretty)
        return exc.exit_code
    except KeyboardInterrupt:
        _CANCEL_EVENT.set()
        _emit_json(
            {
                "ok": False,
                "error": {
                    "code": "cancelled",
                    "message": "Interrupted by user (DUT power disabled).",
                    "details": {},
                },
            },
            pretty=pretty,
        )
        return 1
    except Exception as exc:
        logging.getLogger("cli").exception("Unhandled CLI error")
        _emit_json(
            {
                "ok": False,
                "error": {
                    "code": "unexpected_error",
                    "message": str(exc),
                    "details": {"type": type(exc).__name__},
                },
            },
            pretty=pretty,
        )
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
