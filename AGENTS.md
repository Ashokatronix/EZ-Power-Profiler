# EZ Power Profiler — Guide for AI Coding Assistants

This repository provides a **PySide6 desktop GUI** (`main.py`) and a **headless, Qt-free Python automation backend** (`automation/`, `cli.py`, `mcp_server.py`) for the **Nordic Semiconductor Power Profiler Kit II (PPK2)** at `100.0 kS/s`.

Before running automated power tests, read [docs/AUTOMATION_API.md](docs/AUTOMATION_API.md) for full CLI flags, evidence schemas, and limitations.

---

## Capabilities

- **Headless JSON CLI (`cli.py`)**: Strict JSON on `stdout` (`--pretty` optional); logs and live `test-session` UART/event streams go to `stderr`.
  - Exit codes: `0` = OK, `1` = runtime/hardware/session error, `2` = invalid args/validation/safety rejection, `3` = port missing, busy, conflict, or disconnected.
- **`stdio` MCP Server (`mcp_server.py`)**: Stdlib-only newline-delimited JSON-RPC 2.0 server exposing **14 tools**:
  - Core: `ppk2_list_ports`, `ppk2_status`, `ppk2_check_voltage`, `ppk2_capture`, `ppk2_simulate`, `ppk2_list_sessions`, `ppk2_session_stats`, `ppk2_list_profiles`, `ppk2_validate_profile`
  - Concurrent PPK2 + UART test sessions: `ppk2_test_session_start`, `ppk2_test_session_status`, `ppk2_test_session_mark`, `ppk2_test_session_stop`, `ppk2_test_session_stats`
- **Test-session evidence bundle (`<out_dir>/`)**: Saves `config.json`, full-rate `samples_raw.f32` (`float32` µA), `digital_raw.u8` (`D0–D7`), `samples_index.jsonl`, `uart.log`, `uart.jsonl`, `events.jsonl`, `status.json`, and `summary.json` (with full-run `p95_ua` — exact up to `10M` samples, even stride above).

---

## Quick Commands

### Windows (PowerShell)

```powershell
# List ports / status / voltage safety check (no hardware lock for status & voltage-check)
.\.venv\Scripts\python.exe cli.py ports --pretty
.\.venv\Scripts\python.exe cli.py status --pretty
.\.venv\Scripts\python.exe cli.py voltage-check --mv 3300 --pretty

# Offline mock capture & concurrent PPK2 + UART mock test session
.\.venv\Scripts\python.exe cli.py capture --mock --duration 1.0 --power-on --pretrigger-s 0.2 --pretty
.\.venv\Scripts\python.exe cli.py test-session start --mock --voltage-mv 3300 --duration 5 --out-dir data\mock_run --pretty

# Check live/final status, record manual user action, stop, or slice stats
.\.venv\Scripts\python.exe cli.py test-session status --session-dir data\mock_run --tail 20 --pretty
.\.venv\Scripts\python.exe cli.py test-session mark --session-dir data\mock_run --text "pressed button" --pretty
.\.venv\Scripts\python.exe cli.py test-session stop --session-dir data\mock_run --pretty
.\.venv\Scripts\python.exe cli.py test-session stats --session-dir data\mock_run --t-start 0.5 --t-end 2.0 --pretty
```

### MCP Client Configuration (`stdio`)

Update paths if your checkout lives elsewhere:

```json
{
  "mcpServers": {
    "ez-power-profiler": {
      "command": "C:\\git\\EZ-Power-Profiler\\.venv\\Scripts\\python.exe",
      "args": ["C:\\git\\EZ-Power-Profiler\\mcp_server.py"],
      "cwd": "C:\\git\\EZ-Power-Profiler"
    }
  }
}
```

---

## Mandatory Safety & Honesty Rules

1. **Mock by default when testing offline:** Pass `--mock` / `mock: true` unless the user explicitly approves real hardware (`COMx` / `/dev/tty*`) and confirms which ports to use.
2. **Exclusive serial ports:** Only one process can open a physical PPK2 or UART port at a time. Ensure the GUI is closed before connecting via CLI/MCP.
3. **DUT power is OFF by default:** Never pass `--power-on` / `power_on: true` unless explicitly requested. Ampere Meter mode always keeps DUT power OFF and rejects `power_on: true`.
4. **Never silently clamp voltages:** Out-of-range voltages against PPK2 bounds (`800–5000 mV`) or DUT limits (`1800–3600 mV` default) are rejected with exit code `2`.
5. **Check failures explicitly:** Inspect `ok`, CLI exit code, MCP `isError`, `summary.json` `integrity.errors`, and `shutdown.succeeded`. For `test-session status`, `ok` reflects the status read while `session_ok` reflects the session's health.
6. **Never claim the DUT rail is physically 0 V:** `shutdown.dut_rail_physically_verified_off` is always `false` — SWD/UART backfeed or bulk capacitors can keep the rail powered after a PPK2 power-off command.
7. **Respect timing & modeling limits:**
   - UART timestamps reflect host OS arrival time, not firmware event time (`alignment_uncertain: true`).
   - `sample_start_index` is host-generated from decoded byte counts (`integrity.sample_index_source: "host_decoded_byte_count"`, `integrity.hardware_sample_loss_detectable: false`) — a clean gap check cannot prove no hardware/USB drops occurred.
   - Source Meter settings and generic SOC curves do not reproduce real coin-cell internal-resistance sag or pulse recovery.
   - Flashing/programming, button presses, and phone actions remain manual.

---

## Verification & Architecture Guardrails

- Keep `automation/`, `cli.py`, and `mcp_server.py` strictly free of `PySide6` / Qt imports and heavy third-party dependencies (stdlib + existing backend modules only).
- Run the full automated suite before committing changes:
  - Windows release gate: `powershell -ExecutionPolicy Bypass -File .\scripts\run_release_gate.ps1`
  - Cross-platform pytest: `python -m pytest -v` (105 tests)
