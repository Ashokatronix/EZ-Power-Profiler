# Changelog

All notable changes to **EZ Power Profiler (Coin Cell Battery Simulator)** are documented here.
This project follows [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- **Headless JSON CLI (`cli.py`)** and **stdlib-only `stdio` MCP Server (`mcp_server.py`)** backed by a shared Qt-free service layer (`automation/service.py`) exposing port discovery, status, voltage validation, `100.0 kS/s` capture (with `pretrigger_s` warmup discard, streaming CSV, `.npz`, summary JSON, optional downsampled waveform), automated simulations, saved-session slicing, and profile validation.
- **Documentation:** Added [docs/AUTOMATION_API.md](docs/AUTOMATION_API.md) and [docs/RELEASE_GATE_PROMPT.md](docs/RELEASE_GATE_PROMPT.md).
- **Automated Release Gate:** Added `scripts/run_release_gate.ps1`, `tests/test_release_gate_matrix.py`, `tests/test_release_regression.py`, `tests/test_ui_responsiveness.py`, `tests/test_cli_backend.py`, and `tests/test_mcp_server.py` (**95 passing tests**).
- **Live hardware verification:** Validated `cli.py` and `mcp_server.py` on physical Nordic PPK2 (`COM10`, `ppk2-api 0.9.2`) including 1 s DUT-OFF, 2 s DUT-ON, 1 s MCP capture, and 60 s `Panasonic:CR2032` @ `3300 mV` (`6,001,152` samples @ `100.0 kS/s`).
- **Dark/Light QComboBox SVG chevron assets** (`gui/assets/chevron_down_dark.svg`, `chevron_down_light.svg`), bundled in `EZ-Power-Profiler.spec`.

### Changed
- **True 60 FPS Data Logger:** Replaced PyQtGraph on Tab 1 with immediate-mode `QPainter` canvases (`gui/live_current_canvas.py`: `LiveCurrentCanvas`, `LiveLogicStrip`, `LiveOverviewStrip`), cutting real-display frame times from `~50–92 ms` to `~15.5 ms` median (`64.4 FPS` headroom) and `offscreen` 1080p noise refresh to `0.08 ms` median.
- **Visible-window unit auto-switching:** Current chart Y-axis switches automatically between `µA` and `mA` based on the *visible* window peak, and KPI / `WIN` / `SEL` values format independently in their best unit.
- **Manual Voltage & Control UX:**
  - Removed the `Mock PPK2` checkbox from the UI (cold launch always starts in `REAL PPK2` mode; `--mock` CLI flag retained).
  - Removed `Apply Voltage` button; manual voltage now defaults to **`3300 mV`** and auto-applies with debounce while connected.
  - Replaced DUT power button with a sleek `Enable power output` `ToggleSwitch` decoupled from the **Start / Stop** live recording button (with crisp vector `QPainter` Play/Stop icon).
  - Combined separate `Pause` and `Resume` buttons into a single dynamic **Pause / Resume** toggle button.
  - Gated `avg` / `peak` / `Est. life` KPIs and shortened the `SOC / LIFE` subtitle so DUT-OFF idle floor noise never skews or clips battery life estimates.

### Fixed
- **PPK2 connect & responsiveness:** Drained stale binary frames and retried `get_modifiers()` on `UnicodeDecodeError` (`0x82`), coalesced serial reads to reduce GIL pressure, drained all queued worker commands before polling, ensured `Stop` unconditionally queues `STOP_MEASURING` when connected, cached `KpiCard` styles, and used a non-overlapping display-synced single-shot plot timer.
- **CI workflow:** Added `compileall` check across all packages including `automation`, `cli.py`, and `mcp_server.py`.

## [1.0.0] - 2026-12-22

First public release milestone.

### Added
- **Nordic PPK2 hardware support** via `IRNAS/ppk2-api-python` with auto-detection, Source Meter & Ampere Meter modes, strict DUT voltage safety limits (800–5000 mV hardware bounds), USB disconnect detection, and Emergency Power Off.
- **Vectorized NumPy 100 kS/s PPK2 decoder** (`hardware/ppk2_controller.py`) with 4 MB Windows serial RX buffer, 4-byte-aligned frame buffering, exact `100.0 kS/s` crystal sample-count timing, and range-switch spike filtering matching `ppk2-api` calibration math.
- **Mock hardware mode (`--mock`)** with synthetic 100 kS/s BLE IoT load waveforms and fault injection for hardware-free testing.
- **Data Logger workspace (nRF Power Profiler-inspired)**:
  - High-resolution peak-preserving current waveform (up to 400k points) and aligned digital logic channels (`D0`–`D7`).
  - Full-capture overview **Minimap** with draggable/resizable gray viewport box and click-to-jump navigation.
  - **Shift+Drag** region selection with dedicated `SEL` stats vs. overall `WIN` capture stats (avg, max, time, charge, energy).
  - Zoom presets (`100ms`, `1s`, `5s`, `10s`, `30s`, `1min`, `All`), `Lock Y`, `Relative`/`Absolute` timestamps, `Minimap` toggle, `D:` digital channels toggle, fixed-width monospace rate readout, and PNG `Screenshot` export.
- **Battery Simulation & Discharge Curves tab**:
  - Time-Based, Capacity-Based, and Manual Voltage modes with explicit state machine.
  - 10-manufacturer coin-cell catalog with honest datasheet metadata (no fabricated curves) and CSV/JSON profile import/export/comparison.
  - Full-run Discharge Curves history so the solid Setpoint, SOC, and Capacity lines remain drawn from `t = 0` to the live cursor.
  - Automatic DUT power enable when starting a simulation in Source Meter mode (DUT power remains strictly OFF on connect, stop, completion, disconnect, and emergency off).
- **Session logging, crash recovery, and replay**: streaming CSV + JSON metadata bundles, unclosed session recovery, Saved Sessions viewer, Light/Dark themes, and `Alt+P` power shortcut.
- **Community & release infrastructure**: `CONTRIBUTING.md`, `CHANGELOG.md`, GitHub issue templates, funding config, and CI/release workflow.
