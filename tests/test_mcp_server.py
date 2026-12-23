"""End-to-end stdio JSON-RPC 2.0 tests for mcp_server.py."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MCP_SERVER = ROOT / "mcp_server.py"


def _send(proc: subprocess.Popen[str], obj: dict | str) -> None:
    assert proc.stdin is not None
    raw = obj if isinstance(obj, str) else json.dumps(obj)
    proc.stdin.write(raw + "\n")
    proc.stdin.flush()


def _recv(proc: subprocess.Popen[str]) -> dict:
    assert proc.stdout is not None
    line = proc.stdout.readline()
    assert line, "Unexpected EOF from mcp_server.py stdout"
    parsed = json.loads(line)
    assert isinstance(parsed, dict)
    assert parsed.get("jsonrpc") == "2.0"
    return parsed


def test_mcp_server_full_stdio_lifecycle_and_safety(tmp_path: Path):
    proc = subprocess.Popen(
        [sys.executable, str(MCP_SERVER)],
        cwd=str(ROOT),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
    )
    try:
        # 1. initialize
        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2024-11-05",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
            },
        )
        init_res = _recv(proc)
        assert init_res["id"] == 1
        assert "tools" in init_res["result"]["capabilities"]
        assert "exclusive" in init_res["result"]["instructions"].lower()

        # 2. notifications/initialized -> MUST emit NO response!
        _send(proc, {"jsonrpc": "2.0", "method": "notifications/initialized"})

        # 3. ping (its response MUST be the very next line on stdout!)
        _send(proc, {"jsonrpc": "2.0", "id": 2, "method": "ping"})
        ping_res = _recv(proc)
        assert ping_res["id"] == 2 and ping_res["result"] == {}

        # 4. tools/list
        _send(proc, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        list_res = _recv(proc)
        assert list_res["id"] == 3
        tool_names = {t["name"] for t in list_res["result"]["tools"]}
        assert {
            "ppk2_list_ports",
            "ppk2_status",
            "ppk2_check_voltage",
            "ppk2_capture",
            "ppk2_simulate",
            "ppk2_list_sessions",
            "ppk2_session_stats",
            "ppk2_list_profiles",
            "ppk2_validate_profile",
        }.issubset(tool_names)

        # 5. ppk2_status
        _send(proc, {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "ppk2_status", "arguments": {}}})
        st_res = _recv(proc)
        assert st_res["id"] == 4 and st_res["result"]["isError"] is False
        st_payload = json.loads(st_res["result"]["content"][0]["text"])
        assert st_payload["ok"] is True

        # 6. ppk2_list_ports (mock=True)
        _send(proc, {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "ppk2_list_ports", "arguments": {"mock": True}}})
        lp_res = _recv(proc)
        assert lp_res["id"] == 5 and lp_res["result"]["isError"] is False
        lp_payload = json.loads(lp_res["result"]["content"][0]["text"])
        assert lp_payload["ok"] is True and lp_payload["is_simulated"] is True

        # 7. ppk2_check_voltage valid & unsafe
        _send(proc, {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "ppk2_check_voltage", "arguments": {"mv": 3300}}})
        cv_ok = _recv(proc)
        assert cv_ok["id"] == 6 and cv_ok["result"]["isError"] is False

        _send(proc, {"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "ppk2_check_voltage", "arguments": {"mv": 4500}}})
        cv_bad = _recv(proc)
        assert cv_bad["id"] == 7 and cv_bad["result"]["isError"] is True
        assert json.loads(cv_bad["result"]["content"][0]["text"])["error"]["code"] == "voltage_out_of_range"

        # 8. ppk2_capture (mock=True, short duration, with waveform points)
        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "tools/call",
                "params": {
                    "name": "ppk2_capture",
                    "arguments": {
                        "mock": True,
                        "duration_s": 0.2,
                        "pretrigger_s": 0.05,
                        "power_on": True,
                        "max_waveform_points": 32,
                    },
                },
            },
        )
        cap_res = _recv(proc)
        assert cap_res["id"] == 8 and cap_res["result"]["isError"] is False
        cap_payload = json.loads(cap_res["result"]["content"][0]["text"])
        assert cap_payload["ok"] is True and cap_payload["sample_count"] > 0
        assert len(cap_payload["waveform"]["t_s"]) <= 32

        # 9. ppk2_capture without waveform_points + duration cap rejection + ampere/power_on rejection
        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 9,
                "method": "tools/call",
                "params": {"name": "ppk2_capture", "arguments": {"mock": True, "duration_s": 0.1, "pretrigger_s": 0.0}},
            },
        )
        cap_no_wf = _recv(proc)
        assert cap_no_wf["id"] == 9 and "waveform" not in json.loads(cap_no_wf["result"]["content"][0]["text"])

        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {"name": "ppk2_capture", "arguments": {"mock": True, "duration_s": 999.0}},
            },
        )
        cap_over = _recv(proc)
        assert cap_over["id"] == 10 and cap_over["result"]["isError"] is True
        assert json.loads(cap_over["result"]["content"][0]["text"])["error"]["code"] == "duration_limit_exceeded"

        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "ppk2_capture", "arguments": {"mock": True, "duration_s": 0.2, "mode": "ampere", "power_on": True}},
            },
        )
        amp_bad = _recv(proc)
        assert amp_bad["id"] == 11 and amp_bad["result"]["isError"] is True
        assert json.loads(amp_bad["result"]["content"][0]["text"])["error"]["code"] == "invalid_power_mode_combination"

        # 10. ppk2_simulate (mock=True, max_duration_s cap enforced)
        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 12,
                "method": "tools/call",
                "params": {
                    "name": "ppk2_simulate",
                    "arguments": {
                        "mode": "capacity",
                        "battery": "Panasonic:CR2032",
                        "mock": True,
                        "max_duration_s": 0.3,
                        "out_dir": str(tmp_path / "mcp_sessions"),
                    },
                },
            },
        )
        sim_res = _recv(proc)
        assert sim_res["id"] == 12 and sim_res["result"]["isError"] is False
        sim_payload = json.loads(sim_res["result"]["content"][0]["text"])
        assert sim_payload["stopped_at_max_duration"] is True

        _send(
            proc,
            {
                "jsonrpc": "2.0",
                "id": 13,
                "method": "tools/call",
                "params": {
                    "name": "ppk2_simulate",
                    "arguments": {"mode": "capacity", "battery": "Panasonic:CR2032", "mock": True, "max_duration_s": 999.0},
                },
            },
        )
        sim_over = _recv(proc)
        assert sim_over["id"] == 13 and sim_over["result"]["isError"] is True
        assert json.loads(sim_over["result"]["content"][0]["text"])["error"]["code"] == "max_duration_limit_exceeded"

        # 11. ppk2_list_profiles
        _send(proc, {"jsonrpc": "2.0", "id": 14, "method": "tools/call", "params": {"name": "ppk2_list_profiles", "arguments": {}}})
        prof_res = _recv(proc)
        assert prof_res["id"] == 14 and prof_res["result"]["isError"] is False

        # 12. unknown method (-32601)
        _send(proc, {"jsonrpc": "2.0", "id": 15, "method": "does/not/exist"})
        unk_res = _recv(proc)
        assert unk_res["id"] == 15 and unk_res["error"]["code"] == -32601

        # 13. malformed JSON (-32700)
        _send(proc, "{not valid json")
        parse_res = _recv(proc)
        assert parse_res["error"]["code"] == -32700

        # Close stdin -> server must exit cleanly with code 0 and zero stray stdout
        assert proc.stdin is not None
        proc.stdin.close()
        assert proc.stdout is not None
        leftover = proc.stdout.read()
        assert leftover == "", f"Unexpected stray stdout: {leftover!r}"
        rc = proc.wait(timeout=10)
        assert rc == 0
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
