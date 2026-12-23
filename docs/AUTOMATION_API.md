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
