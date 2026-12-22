# Changelog

All notable changes to **EZ Power Profiler (Coin Cell Battery Simulator)** are documented here.
This project follows [Semantic Versioning](https://semver.org/).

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
