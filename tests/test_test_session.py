"""Mock-only tests for the concurrent PPK2 + UART EZTag test-session workflow.

No real serial ports or PPK2 hardware are opened anywhere in this module.
"""

from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path

import numpy as np
import pytest

from automation import test_session as ts
from automation.service import DeviceBusyOrMissingError, ValidationAutomationError
from hardware.base import MeasurementBatch, VoltageLimits
from hardware.mock_controller import MockPPK2Controller

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "cli.py"
MCP_SERVER = ROOT / "mcp_server.py"


def _run_cli(*args: str) -> tuple[int, dict, str]:
    proc = subprocess.run(
        [sys.executable, str(CLI), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.stdout.strip(), f"Empty stdout (rc={proc.returncode}, stderr={proc.stderr})"
    return proc.returncode, json.loads(proc.stdout), proc.stderr


def test_test_session_module_never_imports_pyside6():
    code = (
        "import sys, automation.test_session; "
        "qt = [m for m in sys.modules if 'PySide6' in m or 'PyQt' in m]; "
        "assert not qt, f'Unexpected Qt imports: {qt}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr


def test_cli_test_session_concurrent_capture_evidence_and_slice_stats(tmp_path: Path):
    out_dir = tmp_path / "eztag_run"
    rc, summary, stderr = _run_cli(
        "test-session", "start",
        "--mock",
        "--voltage-mv", "3300",
        "--duration", "0.5",
        "--out-dir", str(out_dir),
        "--label", "smoke_btn",
        "--pretty",
    )
    assert rc == 0 and summary["ok"] is True
    assert summary["state"] == "completed"
    assert summary["power_on_requested"] is False
    assert summary["is_simulated"] is True
    assert summary["sample_count"] > 0
    assert summary["uart_line_count"] > 0
    assert summary["shutdown"]["attempted"] is True
    assert summary["shutdown"]["succeeded"] is True
    # Must NEVER claim physical DUT rail is verified 0 V!
    assert summary["shutdown"]["dut_rail_physically_verified_off"] is False
    assert "backfeed" in summary["shutdown"]["warning"].lower()
    # Timing limitations & uncertain alignment must be reported explicitly
    assert summary["integrity"]["alignment_uncertain"] is True
    assert len(summary["timing_and_model_limitations"]) >= 4
    # Live UART and session events streamed to stderr (stdout stayed pure JSON)
    assert "[UART" in stderr and "[EVENT" in stderr

    # Verify complete evidence bundle files exist
    for key in (
        "config", "samples_raw_f32", "digital_raw_u8", "samples_index",
        "uart_log", "uart_jsonl", "events", "status", "summary",
    ):
        assert Path(summary["files"][key]).exists(), f"Missing evidence file: {key}"

    # Verify raw binary sample count matches summary and full-run p95 matches raw file exactly
    raw_arr = np.fromfile(out_dir / "samples_raw.f32", dtype="<f4")
    assert raw_arr.size == summary["sample_count"]
    assert summary["p95_method"] == "exact_full_run"
    assert summary["p95_covers_full_run"] is True
    assert summary["p95_sample_count"] == raw_arr.size
    assert summary["p95_ua"] == pytest.approx(float(np.percentile(raw_arr, 95)), abs=1e-2)
    # Verify honest host-generated sample-index disclosure
    assert summary["integrity"]["sample_index_source"] == "host_decoded_byte_count"
    assert summary["integrity"]["hardware_sample_loss_detectable"] is False

    # CLI status reads completed bundle cleanly
    rc_st, st, _ = _run_cli("test-session", "status", "--session-dir", str(out_dir), "--tail", "5")
    assert rc_st == 0 and st["state"] == "completed"
    assert len(st["recent_uart"]) <= 5

    # CLI stats full-run & sliced window
    rc_full, st_full, _ = _run_cli("test-session", "stats", "--session-dir", str(out_dir))
    assert rc_full == 0 and st_full["sample_count"] == summary["sample_count"]
    assert st_full["alignment_uncertain"] is True

    dur = summary["captured_duration_s"]
    rc_sl, st_sl, _ = _run_cli(
        "test-session", "stats", "--session-dir", str(out_dir),
        "--t-start", "0.05", "--t-end", str(max(0.15, dur * 0.6)),
    )
    assert rc_sl == 0 and st_sl["sample_count"] > 0 and st_sl["sample_count"] <= st_full["sample_count"]

    # Invalid slice bounds rejected with exit 2
    rc_bad, bad, _ = _run_cli(
        "test-session", "stats", "--session-dir", str(out_dir),
        "--t-start", "2.0", "--t-end", "0.5",
    )
    assert rc_bad == 2 and bad["error"]["code"] == "invalid_slice_bounds"


def test_test_session_port_conflicts_and_unsafe_voltage(tmp_path: Path, monkeypatch):
    # Verify port normalization handles Windows COM names case-insensitively on all OSes
    # while keeping POSIX /dev/tty* paths case-sensitive.
    assert ts._norm_port("COM10") == ts._norm_port("com10")
    monkeypatch.setattr(ts.os, "name", "posix")
    assert ts._norm_port("COM10") == ts._norm_port("com10")
    assert ts._norm_port("/dev/ttyACM0") != ts._norm_port("/dev/ttyacm0")
    monkeypatch.undo()

    # Same PPK2 & UART port rejected
    with pytest.raises(ValidationAutomationError) as exc_same:
        ts.run_test_session(
            ppk2_port="COM10",
            uart_port="com10",
            voltage_mv=3300,
            duration_s=1.0,
            out_dir=str(tmp_path / "same_port"),
            mock=False,
        )
    assert exc_same.value.code == "port_conflict"

    # Unsafe voltage rejected before opening any port
    with pytest.raises(ValidationAutomationError) as exc_v:
        ts.run_test_session(
            mock=True,
            voltage_mv=4200,
            duration_s=1.0,
            out_dir=str(tmp_path / "bad_v"),
        )
    assert exc_v.value.code == "voltage_out_of_range"

    # Concurrent session while first holds resources must report busy/conflict
    started = ts.start_test_session_async(
        mock=True,
        voltage_mv=3300,
        duration_s=5.0,
        out_dir=str(tmp_path / "sess_a"),
    )
    sid = started["session_id"]
    try:
        with pytest.raises(DeviceBusyOrMissingError) as exc_busy:
            ts.start_test_session_async(
                mock=True,
                voltage_mv=3300,
                duration_s=1.0,
                out_dir=str(tmp_path / "sess_b"),
            )
        assert exc_busy.value.code in ("ppk2_port_busy", "port_conflict")
    finally:
        res = ts.stop_test_session(session_id=sid, timeout_s=5.0)
        assert res["state"] == "stopped"
        assert res["shutdown"]["attempted"] is True


def test_test_session_reports_power_off_failure_uart_error_and_sample_gap(tmp_path: Path):
    """When UART fails, a sample gap happens, and power-off throws, summary must report ALL truthfully."""
    ctrl = MockPPK2Controller()
    orig_set_power = ctrl.set_dut_power
    orig_read = ctrl.read_measurements
    read_calls = 0

    def _fail_off(enabled: bool) -> None:
        if not enabled:
            raise RuntimeError("Simulated PPK2 USB power-off failure")
        orig_set_power(enabled)

    def _gap_read():
        nonlocal read_calls
        batch = orig_read()
        if batch is not None:
            read_calls += 1
            if read_calls == 2:
                # Simulate a 5000-sample host buffer gap jump on the 2nd real batch
                return MeasurementBatch(
                    timestamp_monotonic=batch.timestamp_monotonic,
                    wall_time_iso=batch.wall_time_iso,
                    samples_ua=batch.samples_ua,
                    mean_current_ua=batch.mean_current_ua,
                    min_current_ua=batch.min_current_ua,
                    max_current_ua=batch.max_current_ua,
                    sample_count=batch.sample_count,
                    voltage_setpoint_mv=batch.voltage_setpoint_mv,
                    dut_power_on=batch.dut_power_on,
                    is_simulated=True,
                    sample_rate_hz=batch.sample_rate_hz or 100_000.0,
                    samples_ua_np=batch.samples_ua_np,
                    digital_samples_np=batch.digital_samples_np,
                    sample_start_index=(batch.sample_start_index or 0) + 5000,
                )
        return batch

    class _FailingUART:
        def __init__(self, *_a):
            self.calls = 0

        def readline(self) -> bytes:
            self.calls += 1
            time.sleep(0.03)
            if self.calls == 2:
                raise OSError("Simulated UART USB unplug")
            return b"EZTAG:BEFORE_ERROR\n"

        def close(self) -> None:
            return

    ctrl.set_dut_power = _fail_off  # type: ignore[method-assign]
    ctrl.read_measurements = _gap_read  # type: ignore[method-assign]

    cfg = ts.TestSessionConfig(
        ppk2_port="MOCK://PPK2-ERR",
        uart_port="MOCK://UART-ERR",
        voltage_mv=3300,
        duration_s=0.35,
        out_dir=tmp_path / "err_run",
        power_on=True,
        mock=True,
    )
    runner = ts.TestSessionRunner(
        cfg,
        VoltageLimits(dut_min_mv=1800, dut_max_mv=3600),
        controller_factory=lambda _m: ctrl,
        uart_factory=lambda p, b, m: _FailingUART(p, b, m),
    )
    summary = runner.run()
    assert summary["ok"] is False
    assert "error" in summary and summary["error"]["code"]
    assert summary["shutdown"]["attempted"] is True
    assert summary["shutdown"]["succeeded"] is False
    assert "Simulated PPK2 USB power-off failure" in (summary["shutdown"]["error"] or "")
    assert summary["shutdown"]["dut_rail_physically_verified_off"] is False
    assert summary["integrity"]["suspected_gap_count"] >= 1
    assert any(e["source"] == "uart" for e in summary["integrity"]["errors"])
    assert any(e["code"] == "power_command_failed" for e in summary["integrity"]["errors"])
    # Status query succeeds (ok=True) while explicitly flagging session_ok=False!
    st = ts.get_test_session_status(session_dir=str(tmp_path / "err_run"))
    assert st["ok"] is True and st["session_ok"] is False


def test_compute_summary_p95_strided_covers_tail_not_just_first_chunk(tmp_path: Path, monkeypatch):
    """Above _EXACT_SUMMARY_P95_LIMIT, p95 must stride evenly across the entire file instead of truncating."""
    raw_path = tmp_path / "samples_raw.f32"
    # First half: 10 uA; second half: 1000 uA -> truncating to first half would wrongly yield 10 uA!
    arr = np.concatenate([np.full(500, 10.0, dtype="<f4"), np.full(500, 1000.0, dtype="<f4")])
    arr.tofile(raw_path)
    monkeypatch.setattr(ts, "_EXACT_SUMMARY_P95_LIMIT", 200)
    monkeypatch.setattr(ts, "_STRIDED_P95_TARGET_SAMPLES", 100)
    p95_val, method, used_n, covers_full = ts._compute_summary_p95(raw_path, int(arr.size))
    assert method == "strided_full_run_estimate"
    assert covers_full is False
    assert used_n >= 100
    assert p95_val == pytest.approx(1000.0, abs=1.0)


def test_cli_non_zero_exit_code_when_test_session_fails(tmp_path: Path):
    """CLI test-session start must exit non-zero (never 0) when ok is False (e.g., busy/missing port)."""
    rc, data, _ = _run_cli(
        "test-session", "start",
        "--ppk2-port", "COM_NOT_REAL_98",
        "--uart-port", "COM_NOT_REAL_99",
        "--voltage-mv", "3300",
        "--duration", "0.2",
        "--out-dir", str(tmp_path / "fail_cli"),
    )
    assert rc == 3
    assert data["ok"] is False
    assert "error" in data


def test_test_session_external_stop_and_mark_files(tmp_path: Path):
    out_dir = tmp_path / "ext_stop"
    started = ts.start_test_session_async(
        mock=True,
        voltage_mv=3300,
        duration_s=10.0,
        out_dir=str(out_dir),
    )
    sid = started["session_id"]
    time.sleep(0.15)
    # Write external mark queue entry & stop.request file (cross-process CLI path)
    (out_dir / "marks.incoming.jsonl").write_text(
        json.dumps({"text": "pressed EZTag button", "source": "external_cli"}) + "\n",
        encoding="utf-8",
    )
    time.sleep(0.15)
    (out_dir / "stop.request").write_text("user_stop", encoding="utf-8")
    summary = ts.stop_test_session(session_id=sid, timeout_s=5.0)
    assert summary["state"] == "stopped"
    assert summary["shutdown"]["succeeded"] is True
    events_txt = (out_dir / "events.jsonl").read_text(encoding="utf-8")
    assert "pressed EZTag button" in events_txt


def test_mcp_test_session_end_to_end(tmp_path: Path):
    proc = subprocess.Popen(
        [sys.executable, str(MCP_SERVER)],
        cwd=str(ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    out_dir = tmp_path / "mcp_ts"

    def send(obj: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    def recv() -> dict:
        assert proc.stdout is not None
        line = proc.stdout.readline()
        assert line, "Unexpected EOF from MCP server"
        return json.loads(line)

    try:
        send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "pytest", "version": "1.0"}}})
        assert recv()["id"] == 1
        send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        # Check all 5 new tools appear in tools/list
        send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = {t["name"] for t in recv()["result"]["tools"]}
        assert {
            "ppk2_test_session_start",
            "ppk2_test_session_status",
            "ppk2_test_session_mark",
            "ppk2_test_session_stop",
            "ppk2_test_session_stats",
        }.issubset(tools)

        # Start mock session (background thread inside MCP server)
        send({
            "jsonrpc": "2.0", "id": 3, "method": "tools/call",
            "params": {
                "name": "ppk2_test_session_start",
                "arguments": {"mock": True, "voltage_mv": 3300, "duration_s": 5.0, "out_dir": str(out_dir), "label": "mcp_eztag"},
            },
        })
        start_res = recv()
        assert start_res["result"]["isError"] is False
        start_data = json.loads(start_res["result"]["content"][0]["text"])
        sid = start_data["session_id"]

        time.sleep(0.25)

        # Mark a manual button press
        send({
            "jsonrpc": "2.0", "id": 4, "method": "tools/call",
            "params": {"name": "ppk2_test_session_mark", "arguments": {"session_id": sid, "text": "pressed EZTag button"}},
        })
        mk_res = recv()
        assert mk_res["result"]["isError"] is False

        # Poll live status until both samples and UART lines have arrived
        deadline = time.monotonic() + 2.0
        st_data: dict = {}
        while time.monotonic() < deadline:
            send({
                "jsonrpc": "2.0", "id": 5, "method": "tools/call",
                "params": {"name": "ppk2_test_session_status", "arguments": {"session_id": sid, "tail": 10}},
            })
            st_res = recv()
            st_data = json.loads(st_res["result"]["content"][0]["text"])
            if st_data.get("sample_count", 0) > 0 and st_data.get("uart_line_count", 0) > 0:
                break
            time.sleep(0.1)
        assert st_data["state"] == "running"
        assert st_data["sample_count"] > 0
        assert st_data["uart_line_count"] > 0

        # Stop cleanly & inspect shutdown truth
        send({
            "jsonrpc": "2.0", "id": 6, "method": "tools/call",
            "params": {"name": "ppk2_test_session_stop", "arguments": {"session_id": sid}},
        })
        sp_res = recv()
        sp_data = json.loads(sp_res["result"]["content"][0]["text"])
        assert sp_data["state"] == "stopped"
        assert sp_data["shutdown"]["succeeded"] is True
        assert sp_data["shutdown"]["dut_rail_physically_verified_off"] is False

        # Slice stats from saved raw evidence
        send({
            "jsonrpc": "2.0", "id": 7, "method": "tools/call",
            "params": {"name": "ppk2_test_session_stats", "arguments": {"session_id": sid, "t_start_s": 0.0}},
        })
        sa_res = recv()
        sa_data = json.loads(sa_res["result"]["content"][0]["text"])
        assert sa_data["ok"] is True and sa_data["sample_count"] > 0

        assert proc.stdin is not None
        proc.stdin.close()
        assert proc.stdout is not None and proc.stdout.read() == ""
        assert proc.wait(timeout=10) == 0
    finally:
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5)
