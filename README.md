# EZ Power Profiler (Coin Cell Battery Simulator)

Open-source, cross-platform (Windows & Linux) **PySide6** desktop application and **headless CLI / MCP backend** for the **Nordic Semiconductor Power Profiler Kit II (PPK2)** via [`IRNAS/ppk2-api-python`](https://github.com/IRNAS/ppk2-api-python). Profile low-power BLE/IoT devices at **`100.0 kS/s`**, simulate coin-cell battery discharge curves, or run automated power checks from scripts and AI development tools.

![EZ Power Profiler — Dark Theme Data Logger](docs/images/ez_power_profiler_dark.png)

<details>
<summary><b>Preview Light Theme</b></summary>

![EZ Power Profiler — Light Theme Data Logger](docs/images/ez_power_profiler_light.png)

</details>

*Screenshots captured in `--mock` mode (`MOCK (SIMULATED)`) showing 100.0 kS/s BLE-style bursts, aligned `D0`/`D1` logic traces, overview minimap, and Shift+Drag region statistics (`WIN` vs `SEL`).*

> **Important Hardware & Data Notice**
> - **DUT power is strictly OFF** on launch and connect. In Manual mode, flip the **Enable power output** slider switch (or press `Alt+P`); it is decoupled from the **Start / Stop** graph recording button. In automated simulations, clicking **Start** applies the validated initial voltage and waits through a `1.0 s` pre-trigger baseline before enabling DUT power in Source Meter mode. **Stop / Completed / Emergency Off / Disconnect** disable DUT power.
> - Commanded PPK2 **voltage setpoint** is not automatically equal to actual DUT terminal voltage (lead resistance, decoupling, and PPK2 load regulation apply).
> - **No manufacturer-specific discharge curves are fabricated.** Catalog entries include verified datasheet metadata (nominal voltage, rated capacity, cutoff voltage, test load, datasheet URL). Entries without imported curves display `"Verified discharge profile unavailable."` Generic illustrative profiles are provided solely for testing and are explicitly labeled `[ILLUSTRATIVE]`.
> - **Real hardware by default:** The GUI always launches in **`REAL PPK2`** mode (no mock checkbox in the UI). Use `--mock` (or `mock: true` in MCP) for synthetic testing without hardware.

---

## Key Features

- **Nordic PPK2 Integration (`100.0 kS/s`)**: Auto-detection, manual serial port selection, **Source Meter** (800–5000 mV with configurable DUT limits) & **Ampere Meter** modes, vectorized NumPy decoder matching `ppk2-api` calibration math, 4 MB Windows serial RX buffer, stale binary stream flush/retry on connect (`0x82`), crystal sample-count timing, USB disconnect detection, Emergency Power Off, and safe exit cleanup.
- **60 FPS Immediate-Mode `QPainter` Data Logger**:
  - Dedicated `LiveCurrentCanvas`, `LiveLogicStrip` (`D0–D7`), and `LiveOverviewStrip` (full-capture minimap with draggable/resizable viewport box & click-to-jump).
  - Peak-preserving chronological envelope downsampling (up to 400k waveform points) with X-only drag pan, cursor-anchored wheel zoom, and **Shift+Drag** region selection (plus resizable selection edge handles).
  - **`WIN` vs `SEL` statistics** (avg, max, time, charge, energy) and **visible-window Y-axis auto-scaling** (zero floor when non-negative, automatic **`µA ↔ mA`** switching, and per-value KPI unit formatting).
  - Quick presets (`100ms`, `1s`, `5s`, `10s`, `30s`, `1min`, `All`), `Lock Y`, `Relative`/`Absolute` wall-clock timestamps, `Minimap` & `D:` toggles, fixed-width monospace rate readout, and PNG **Screenshot** export.
- **Battery Simulation & Full-Run Discharge Curves**:
  - **10-Manufacturer Coin-Cell Catalog** (Panasonic, Energizer, Duracell, Maxell, Renata, Murata, VARTA, GP Batteries, Sony Historical, Custom) covering CR2016, CR2025, CR2032, CR2450, CR2477, and Custom.
  - **Time-Based Discharge** (`1 min`–`24 h` or custom duration), **Capacity-Based Simulation** (`Q_used = ∫ I dt`), and **Manual Voltage Control** (default **`3300 mV`**, debounced auto-apply with inline validation, `Enable power output` toggle switch, decoupled **Start / Stop** vector button).
  - Single dynamic **Pause / Resume** toggle button, explicit state machine (`DISCONNECTED`, `IDLE`, `READY`, `RUNNING`, `PAUSED`, `COMPLETED`, `STOPPED`, `ERROR`), and full-run **Discharge Curves** history (`t = 0` to live tip).
  - DUT-OFF gating on `Est. life` / `avg` / `CURRENT` KPIs so idle floor noise does not skew battery life estimates.
- **Profile Management & Session Replay**: Import/export CSV & JSON curves (`time_vs_voltage`, `capacity_vs_voltage`, `soc_vs_voltage`), strict validation, NumPy interpolation (no silent extrapolation), multi-profile overlay comparison, streaming CSV + JSON session bundles, crash/unclosed session recovery, Saved Sessions viewer, and Dark/Light themes with crisp SVG dropdown chevrons.
- **Headless Automation CLI & `stdio` MCP Server**: Zero-GUI, Python-stdlib-only `cli.py` and `mcp_server.py` sharing `automation/service.py` so CI scripts and AI coding tools can discover ports, validate voltages, run `100.0 kS/s` captures (with warmup discard and fail-safe DUT-OFF cleanup), run simulations, slice saved sessions, and validate profiles. See [docs/AUTOMATION_API.md](docs/AUTOMATION_API.md).
- **Mock Hardware Mode (`--mock`)**: Synthetic `100.0 kS/s` BLE IoT sleep/TX load waveforms explicitly labeled `SIMULATED`, with fault injection for automated testing.

---

## Project Structure

```text
EZ-Power-Profiler/
├── main.py                      # GUI entry point (--mock, --theme, --log-level)
├── cli.py                       # Headless JSON CLI (exit codes 0/1/2/3, zero GUI)
├── mcp_server.py                # Stdlib-only stdio MCP server (JSON-RPC 2.0, 14 tools)
├── pyproject.toml               # Project metadata & pytest config
├── requirements.txt             # Dependencies
├── EZ-Power-Profiler.spec       # PyInstaller packaging spec (bundles profiles & gui/assets)
├── automation/                  # Shared Qt-free backend & test-session service for CLI & MCP
├── config/                      # App constants, PPK2 limits, persistent settings (default 3300 mV)
├── hardware/                    # Abstract controller, PPK2Controller, MockPPK2Controller, QThread worker
├── battery/                     # Models, 10-manufacturer catalog, ProfileManager (CSV/JSON/NumPy)
├── simulation/                  # Explicit state machine, SimulationEngine, R_int & life estimator
├── storage/                     # SessionLogger (streaming CSV + JSON) & SessionStore (crash recovery)
├── app_logging/                 # Rotating file + console logging
├── gui/                         # PySide6 MainWindow, Dark/Light themes, QPainter canvases, PyQtGraph curves
│   ├── live_current_canvas.py   # 60 FPS LiveCurrentCanvas, LiveLogicStrip, LiveOverviewStrip
│   └── assets/                  # Dark/Light QComboBox SVG chevron icons
├── profiles/                    # Clearly labeled generic illustrative example curves
├── scripts/
│   └── run_release_gate.ps1     # Single-command compileall + pytest + Gate 6 bench + hygiene check
├── docs/                        # User manual, Automation API, profile spec, validation & QA docs
└── tests/                       # Automated pytest suite (105 tests)
```

---

## Installation & Startup

### Windows (PowerShell)

```powershell
python -m venv .venv
Set-ExecutionPolicy -ExecutionPolicy Bypass -Scope Process
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install -r requirements.txt

# Run GUI in Mock mode (no PPK2 hardware needed)
python main.py --mock

# Run GUI with physical PPK2 hardware (default)
python main.py
```

### Linux (bash)

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
pip install -r requirements.txt

# Grant serial port permission for PPK2 (log out/in after adding group)
sudo usermod -aG dialout $USER

# Run
python3 main.py --mock
```

### Headless CLI & MCP Server

```powershell
# List ports and check status
.\.venv\Scripts\python.exe cli.py ports --pretty
.\.venv\Scripts\python.exe cli.py status --pretty

# Capture 10 s at 3300 mV with 1 s settling warmup (close GUI first for real COM10)
.\.venv\Scripts\python.exe cli.py capture --port COM10 --duration 10 --voltage-mv 3300 --power-on --pretrigger-s 1.0 --battery Panasonic:CR2032 --out-csv run.csv --out-summary summary.json --pretty

# Concurrent PPK2 + UART test session (mock example; live logs stream to stderr)
.\.venv\Scripts\python.exe cli.py test-session start --mock --voltage-mv 3300 --duration 10 --out-dir data\eztag_run --label button_wake --pretty

# Run MCP stdio server (for AI development tools)
.\.venv\Scripts\python.exe mcp_server.py
```

See [docs/AUTOMATION_API.md](docs/AUTOMATION_API.md) for Python CI examples, concurrent `test-session` evidence bundles, timing/power-off limitations, and ready-to-paste MCP client configuration. AI coding assistants opening this repository can also read [AGENTS.md](AGENTS.md).

### Running Automated Tests & Release Gate

```powershell
# Single-command release gate on Windows (compileall + 105 tests + Gate 6 benchmark + hygiene)
powershell -ExecutionPolicy Bypass -File .\scripts\run_release_gate.ps1

# Or pytest directly (Windows / Linux)
pytest -v
```

### Pre-Built Downloads (GitHub Releases)

Download the latest standalone Windows (`.zip`) or Linux (`.tar.gz`) executable (no Python required) from [GitHub Releases](https://github.com/Ashokatronix/EZ-Power-Profiler/releases).

### Packaging with PyInstaller (Windows & Linux)

```bash
pip install pyinstaller
pyinstaller EZ-Power-Profiler.spec
```

The standalone executable will be generated in `dist/`.

---

## Connecting the Nordic PPK2

1. Connect the PPK2 **DATA/POWER** USB port to your PC.
2. In **Source Meter mode**, wire PPK2 `VOUT` to your DUT power input and `GND` to DUT ground.
3. Click **Scan**, select the `[PPK2]` serial port (e.g., `COM10`), verify your **DUT Limits** (default `1800–3600 mV`), and click **Connect**.
4. Set your target voltage (default `3300 mV`, auto-applied while connected), then flip **Enable power output** (or press `Alt+P`) when ready. Use the **Start / Stop** button to record live graphs independently of DUT power.

> **Exclusive serial port note:** Only one process can open `COMx` at a time. Close the GUI before running `cli.py` or `mcp_server.py` against physical hardware.

### Documentation

- [docs/USER_MANUAL.md](docs/USER_MANUAL.md) — Complete GUI manual & state/flow diagrams
- [docs/AUTOMATION_API.md](docs/AUTOMATION_API.md) — Headless CLI & `stdio` MCP server guide
- [docs/HARDWARE_VALIDATION.md](docs/HARDWARE_VALIDATION.md) — Physical PPK2 bench checklist
- [docs/PROFILE_FORMAT.md](docs/PROFILE_FORMAT.md) — CSV/JSON discharge curve format spec
- [docs/REQUIREMENTS.md](docs/REQUIREMENTS.md) — Requirements traceability
- [docs/TEST_CASES.md](docs/TEST_CASES.md) — Automated & manual test case matrix
- [docs/RELEASE_GATE_PROMPT.md](docs/RELEASE_GATE_PROMPT.md) — Reusable 7-gate QA prompt

---

## Battery Simulation Accuracy Levels

1. Fixed-voltage supply (**implemented** — Manual mode).
2. Time-compressed discharge curve (**implemented** — Time-Based mode).
3. Current-aware capacity model (**implemented** — Capacity-Based mode).
4. Realistic electrochemical battery emulator (`V_terminal = V_OCV(SOC) - I_load * R_internal(SOC, T)`, pulse recovery, temperature/aging effects) — **architected via `BatteryModelHook` / `InternalResistanceModel`**, intentionally disabled until PPK2 command latency and closed-loop stability are experimentally validated.

---

## Found an Issue?

If you run into any bug, crash, PPK2 capture anomaly, or UI glitch, please report it on GitHub:
- [Open a Bug Report](https://github.com/Ashokatronix/EZ-Power-Profiler/issues/new?template=bug_report.md)
- [Request a Feature](https://github.com/Ashokatronix/EZ-Power-Profiler/issues/new?template=feature_request.md)

Please include your OS, Python version, whether you used `--mock` or physical PPK2 hardware, steps to reproduce, and screenshots/logs from `data/logs/`.

---

## Contributing

Contributions from the community are very welcome — bug fixes, UI improvements, documentation, and verified battery discharge profiles! See [CONTRIBUTING.md](CONTRIBUTING.md) for setup instructions, testing guidelines, and how to submit a pull request.

---

## Support the Project

If **EZ Power Profiler** saved you time on the bench, consider supporting ongoing development:

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-Support%20Development-yellow?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/ashokatronix)

Support [Ashok Kumar Kumawat](https://buymeacoffee.com/ashokatronix) on Buy Me a Coffee.

---

## License

Released under the [MIT License](LICENSE). See [CHANGELOG.md](CHANGELOG.md) for release notes.
