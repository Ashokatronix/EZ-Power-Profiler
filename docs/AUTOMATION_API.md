# Backend Automation API — Headless CLI & MCP Server

EZ Power Profiler provides two zero-GUI, Python-stdlib automation interfaces backed by a single shared service (`automation/service.py`):

1. **Headless JSON CLI (`cli.py`)** — ideal for PowerShell/CI scripts, pytest, and shell-based agents.
2. **`stdio` MCP Server (`mcp_server.py`)** — ideal for AI development tools supporting the Model Context Protocol (Antigravity, Claude Desktop/Code, Cursor, VS Code MCP).

> **Exclusive serial port note:** A physical Nordic PPK2 USB CDC port (e.g. `COM10`) can only be owned by **one process at a time**. Close the desktop GUI before running `cli.py` or `mcp_server.py` against real hardware, or pass `--mock` / `mock: true` for safe offline tests.

---

## Safety Guarantees

- **Real hardware by default** (mock only when explicitly requested).
- **DUT power stays OFF** unless `--power-on` / `power_on: true` is explicitly passed in Source Meter mode.
- **Ampere Meter mode** rejects `power_on: true` with `invalid_power_mode_combination` (exit code `2`).
- **Strict voltage validation** rejects out-of-range voltages (`voltage_out_of_range`, exit code `2`) — never silently clamps.
- **Fail-safe cleanup:** DUT power is turned OFF, streaming stopped, and serial closed in `finally` on completion, timeout, `SIGINT`/`SIGTERM`/`SIGBREAK`, MCP EOF, or any error.

---

## JSON Envelope & Exit Codes

Success:
```json
{"ok": true, "...": "..."}
```

Error:
```json
{"ok": false, "error": {"code": "voltage_out_of_range", "message": "...", "details": {}}}
```

| Exit Code | Meaning |
| :---: | :--- |
| `0` | Success |
| `1` | Runtime / hardware / unexpected error |
| `2` | Invalid CLI args, validation failure, or safety rejection |
| `3` | Serial port missing or busy (`device_busy_or_missing`) |

---

## PowerShell CLI Examples

```powershell
# List ports (real OS scan vs synthetic mock)
.\.venv\Scripts\python.exe cli.py ports --pretty
.\.venv\Scripts\python.exe cli.py ports --mock --pretty

# Status & voltage safety pre-check (no hardware lock)
.\.venv\Scripts\python.exe cli.py status --pretty
.\.venv\Scripts\python.exe cli.py voltage-check --mv 3300 --pretty

# Capture 5 s of steady-state current after 1 s settling warmup (DUT ON on COM10)
.\.venv\Scripts\python.exe cli.py capture --port COM10 --duration 5 --voltage-mv 3300 --power-on --pretrigger-s 1.0 --out-csv data\ble_run.csv --out-summary data\ble_summary.json --pretty

# Offline mock capture with downsampled waveform
.\.venv\Scripts\python.exe cli.py capture --mock --duration 0.5 --power-on --pretrigger-s 0.2 --waveform-points 200 --pretty

# Inspect saved sessions & battery profiles
.\.venv\Scripts\python.exe cli.py sessions list --limit 10 --pretty
.\.venv\Scripts\python.exe cli.py sessions stats <SESSION_ID> --t-start 1.0 --t-end 5.0 --pretty
.\.venv\Scripts\python.exe cli.py profiles list --pretty
.\.venv\Scripts\python.exe cli.py profiles validate path\to\curve.csv --pretty
```

---

## Python CI Example (BLE Sleep-Current Gate)

```python
import json
import subprocess
import sys

proc = subprocess.run(
    [
        sys.executable,
        "cli.py",
        "capture",
        "--port", "COM10",        # or "--mock" for offline CI
        "--duration", "5.0",
        "--voltage-mv", "3300",
        "--power-on",
        "--pretrigger-s", "1.0",  # discard inrush before measuring steady-state
    ],
    capture_output=True,
    text=True,
    check=False,
)
result = json.loads(proc.stdout)
assert proc.returncode == 0 and result["ok"], result
print(f"avg={result['avg_ua']:.2f} uA, max={result['max_ua']:.2f} uA, est_life={result['est_life_days']} d")
assert result["avg_ua"] < 50.0, f"Sleep current regression: {result['avg_ua']:.2f} uA"
```

---

## MCP Client Configuration (`stdio`)

Add the following entry to your MCP client configuration (update paths if your checkout lives elsewhere):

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

### Exposed MCP Tools

| Tool | Purpose |
| :--- | :--- |
| `ppk2_list_ports` | List serial ports (real scan or `mock: true`). |
| `ppk2_status` | Version, limits, profile counts, latest saved session (no hardware lock). |
| `ppk2_check_voltage` | Validate voltage against PPK2 (800–5000 mV) and DUT limits. |
| `ppk2_capture` | Headless capture (cap `300 s`, `pretrigger_s <= 30 s`, explicit `power_on`). |
| `ppk2_simulate` | Time/capacity simulation (cap `max_duration_s <= 300 s`, explicit `power_on`). |
| `ppk2_list_sessions` | List saved session directories on disk. |
| `ppk2_session_stats` | Compute full or sliced (`t_start_s`, `t_end_s`) stats from CSV. |
| `ppk2_list_profiles` | List battery catalog entries and discharge profiles. |
| `ppk2_validate_profile` | Validate a CSV/JSON discharge curve file. |
| `ppk2_test_session_start` | Start a bounded concurrent PPK2 + UART test session in the background (returns `session_id` + `out_dir`). |
| `ppk2_test_session_status` | Read live/final session status, recent UART lines, events, errors, and power-off command result. |
| `ppk2_test_session_mark` | Record a manual user action note (e.g., button press, phone action) into the session timeline. |
| `ppk2_test_session_stop` | Stop an active session cleanly, command PPK2 output OFF, and return the summary & shutdown report. |
| `ppk2_test_session_stats` | Compute duration, avg/min/max/p95 current, and charge for a selected time range from raw evidence. |

---

## EZTag Concurrent Test-Session Workflow (PPK2 + UART)

Designed for interactive firmware testing where flashing, button presses, and phone actions remain **manual** while PPK2 current and UART logs are captured together into one reproducible evidence bundle.

### Exact CLI Commands

```powershell
# 1. Run a bounded concurrent session (mock first; replace --mock with --ppk2-port COM10 --uart-port COM8 after approval)
# Live UART & session events stream to stderr; stdout emits the final JSON summary.
.\.venv\Scripts\python.exe cli.py test-session start --mock --voltage-mv 3300 --duration 30 --out-dir data\eztag_run1 --label button_wake --pretty

# Power stays OFF unless --power-on is explicitly passed:
.\.venv\Scripts\python.exe cli.py test-session start --ppk2-port COM10 --uart-port COM8 --baud 115200 --voltage-mv 3300 --power-on --duration 30 --out-dir data\eztag_run1 --label button_wake --pretty

# 2. Check live/final status from another terminal
.\.venv\Scripts\python.exe cli.py test-session status --session-dir data\eztag_run1 --tail 20 --pretty

# 3. Record a manual user action during capture (button press / phone action)
.\.venv\Scripts\python.exe cli.py test-session mark --session-dir data\eztag_run1 --text "pressed EZTag button" --pretty

# 4. Stop an active session cleanly (writes stop.request and waits for summary.json)
.\.venv\Scripts\python.exe cli.py test-session stop --session-dir data\eztag_run1 --pretty

# 5. Calculate duration, avg/min/max/p95 current, and charge for a selected window
.\.venv\Scripts\python.exe cli.py test-session stats --session-dir data\eztag_run1 --t-start 2.0 --t-end 10.0 --pretty
```

### Evidence Bundle Contents (`<out_dir>/`)

| File | Contents |
| :--- | :--- |
| `config.json` | Ports, baudrate, voltage setpoint, `power_on_requested`, duration, `is_simulated`, timing limitations. |
| `samples_raw.f32` | Full-rate raw current samples (`float32` little-endian, µA) — zero downsampling loss. |
| `digital_raw.u8` | Full-rate digital channel bytes (`D0–D7`, `uint8`). |
| `samples_index.jsonl` | Per-batch offsets, crystal `sample_start_index`, `t_start_s`/`t_end_s`, host arrival timestamps, `dut_power_on`, mean/min/max. |
| `uart.log` / `uart.jsonl` | Timestamped UART output (human-readable + structured JSONL). |
| `events.jsonl` | Chronological events: start, port open, voltage set, power commands, manual `user_mark`, `sample_gap_suspected`, errors, stop, cleanup. |
| `status.json` | Atomically updated live status snapshot (`state`, counts, recent UART/events, errors, power-off status). |
| `summary.json` | Final totals (`p95_method`, `p95_sample_count`, `p95_covers_full_run` — exact across the full saved file up to 10M samples, even stride above), `ok` (`false` if any capture/UART/power-off error occurred; CLI exits non-zero and MCP sets `isError: true`), `power_commands`, `shutdown` report, `integrity` (`suspected_sample_gaps`, `sample_index_source`, `hardware_sample_loss_detectable`, `host_vs_crystal_delta_s`, `alignment_uncertain`), and limitations. |

### Timing, Power-Off & Modeling Limitations (Read Carefully)

- **UART arrival time ≠ firmware event time:** Host OS USB buffering and scheduling add variable latency.
- **Host-buffered PPK2 samples do not prove µs trigger timing:** Exact cross-correlation between a UART character and a short current pulse is always marked `alignment_uncertain: true`.
- **Host-generated sample indices:** `sample_start_index` is incremented on the host from decoded byte counts (`integrity.sample_index_source: "host_decoded_byte_count"`, `integrity.hardware_sample_loss_detectable: false`). The PPK2 USB stream does not embed hardware frame sequence numbers, so a clean gap report cannot prove no hardware/USB samples were dropped.
- **PPK2 source setting / generic SOC curve ≠ real coin cell:** Does not reproduce CR2032 internal resistance voltage sag, temperature derating, or pulse recovery.
- **Power-off command ≠ verified 0 V rail:** `summary.json` reports `shutdown.attempted`, `shutdown.succeeded`, and `shutdown.dut_rail_physically_verified_off: false`. Programmer/SWD/UART backfeed or bulk capacitors can keep the DUT rail powered—verify physically with a DMM or oscilloscope.
- **Manual boundaries & extra hardware needed:**
  - Flashing/programming, button presses, and phone actions remain manual (`mark` records when you performed them).
  - Automatic power cuts triggered by short current pulses are **not** implemented (host polling cannot provide hardware-timed cutoff).
  - Capabilities requiring **additional hardware**: verifying true 0 V DUT rail (DMM/oscilloscope), µs-accurate firmware-to-current alignment (wiring a DUT GPIO to PPK2 `D0–D7` or a logic analyzer), and true coin-cell sag emulation (real cell characterization / hardware battery emulator).
