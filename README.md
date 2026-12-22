# Coin Cell Battery Simulator (Nordic PPK2)

Open-source, cross-platform (Windows & Linux) **PySide6** desktop application that uses the **Nordic Semiconductor Power Profiler Kit II (PPK2)** via [`IRNAS/ppk2-api-python`](https://github.com/IRNAS/ppk2-api-python) to simulate coin-cell battery discharge profiles for testing low-power embedded/BLE IoT devices.

> **Important Hardware & Data Notice**
> - **DUT power is NEVER enabled automatically** on startup or connect. Clicking **Start** on a simulation enables DUT power in Source Meter mode after applying the validated initial voltage setpoint, and **Stop / Completed / Emergency Off / Disconnect** disable it.
> - Commanded PPK2 **voltage setpoint** is not automatically equal to actual DUT terminal voltage (lead resistance, decoupling, and PPK2 load regulation apply).
> - **No manufacturer-specific discharge curves are fabricated.** Catalog entries include verified datasheet metadata (nominal voltage, rated capacity, cutoff voltage, test load, datasheet URL). Entries without imported curves display `"Verified discharge profile unavailable."` Generic illustrative profiles are provided solely for testing and are explicitly labeled `[ILLUSTRATIVE]`.

---

## Key Features

- **PPK2 Hardware Integration (`IRNAS/ppk2-api-python`)**: Auto-detection, manual serial port selection, Source Meter mode, validated 800–5000 mV output range + custom DUT safety limits, real-time current acquisition, USB disconnect detection, emergency power-off button, and safe exit cleanup.
- **Mock Hardware Mode (`--mock`)**: Full development & demo mode emitting synthetic BLE IoT sleep/TX burst current data, explicitly labeled `SIMULATED`. Supports fault injection for automated testing.
- **10-Manufacturer Coin-Cell Catalog**: Panasonic, Energizer, Duracell, Maxell, Renata, Murata, VARTA, GP Batteries, Sony (Historical), and Custom Manufacturer covering CR2016, CR2025, CR2032, CR2450, CR2477, and Custom battery.
- **Profile Management**: Import/export CSV & JSON discharge curves (`time_vs_voltage`, `capacity_vs_voltage`, `soc_vs_voltage`), strict validation, metadata editor, NumPy interpolation (no silent extrapolation), raw-data preservation, and multi-profile overlay comparison.
- **Three Simulation Modes**:
  1. **Time-Based Discharge** — Accelerated voltage-profile test scaled to any preset (5 min – 24 h) or custom duration using monotonic time.
  2. **Capacity-Based Simulation** — Trapezoidal integration of real measured current `Q_used (mAh) = ∫ I(mA) dt(h)` mapped to SOC and discharge curve (distinguishing nominal vs. estimated effective capacity).
  3. **Manual Voltage Control** — Synchronized mV/V inputs, slider, step size, increment/decrement buttons, explicit Apply Voltage & DUT Power toggle.
- **Explicit State Machine**: `DISCONNECTED`, `IDLE`, `READY`, `RUNNING`, `PAUSED`, `COMPLETED`, `STOPPED`, `ERROR`.
- **Real-Time Dashboard (Light & Dark Themes)**: 6 panels with 4 synchronized PyQtGraph plots (Voltage vs Time with reference curve overlay & position marker, Current vs Time, SOC vs Time, Accumulated Capacity vs Time).
- **Session Logging & Replay**: Unique session ID, bounded memory buffering, streaming CSV writer, JSON metadata/summary bundles, configurable logging interval, and a Saved Sessions Viewer dialog.

---

## Project Structure

```text
CoinCell Profiler/
├── main.py                      # Application entry point (--mock, --theme, --log-level)
├── pyproject.toml               # Project metadata & pytest config
├── requirements.txt             # Dependencies
├── CoinCellSimulator.spec       # PyInstaller packaging spec
├── config/                      # App constants, PPK2 limits, persistent settings
├── hardware/                    # Abstract controller, PPK2Controller, MockPPK2Controller, QThread worker
├── battery/                     # Models, 10-manufacturer catalog, ProfileManager (CSV/JSON/NumPy)
├── simulation/                  # Explicit state machine & pure-Python SimulationEngine
├── storage/                     # SessionLogger (streaming CSV + JSON) & SessionStore
├── app_logging/                 # Rotating file + console logging (avoids shadowing stdlib `logging`)
├── gui/                         # PySide6 MainWindow, Dark/Light themes, PyQtGraph dashboard, dialogs
├── profiles/                    # Clearly labeled generic illustrative example curves
├── docs/                        # Profile format spec & physical PPK2 validation checklist
└── tests/                       # Automated pytest suite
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

# Run in Mock mode (no PPK2 hardware needed)
python main.py --mock

# Run with physical PPK2 hardware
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

### Running Automated Tests

```bash
pytest
```

### Packaging with PyInstaller (Windows & Linux)

```bash
pip install pyinstaller
pyinstaller CoinCellSimulator.spec
```

The standalone executable will be generated in `dist/`.

---

## Connecting the Nordic PPK2

1. Connect the PPK2 **DATA/POWER** USB port to your PC.
2. In **Source Meter mode**, wire PPK2 `VOUT` to your DUT power input and `GND` to DUT ground.
3. Click **Scan**, select the `[PPK2]` serial port, verify your **DUT Limits** (e.g., 1800–3600 mV), and click **Connect**.
4. DUT power stays **OFF** until you explicitly click **Enable DUT Power**.

See [docs/USER_MANUAL.md](docs/USER_MANUAL.md) for the complete user manual and functional flow diagrams, [docs/HARDWARE_VALIDATION.md](docs/HARDWARE_VALIDATION.md) for the physical bench verification checklist, and [docs/PROFILE_FORMAT.md](docs/PROFILE_FORMAT.md) for the CSV/JSON discharge curve format.

---

## Battery Simulation Accuracy Levels

1. Fixed-voltage supply (**implemented** — Manual mode).
2. Time-compressed discharge curve (**implemented** — Time-Based mode).
3. Current-aware capacity model (**implemented** — Capacity-Based mode).
4. Realistic electrochemical battery emulator (`V_terminal = V_OCV(SOC) - I_load * R_internal(SOC, T)`, pulse recovery, temperature/aging effects) — **architected via `BatteryModelHook`**, intentionally disabled until PPK2 command latency and closed-loop stability are experimentally validated.

---

## Found an Issue?

If you run into any bug, crash, PPK2 capture anomaly, or UI glitch, please report it on GitHub so we can fix it:
- [Open a Bug Report](https://github.com/Ashokatronix/EZ-Power-Profiler/issues/new?template=bug_report.md)
- [Request a Feature](https://github.com/Ashokatronix/EZ-Power-Profiler/issues/new?template=feature_request.md)

Please include your OS, Python version, whether you used `--mock` or physical PPK2 hardware, steps to reproduce, and screenshots/logs from `data/logs/`.

---

## Contributing

Contributions from the community are very welcome — bug fixes, UI improvements, documentation, and real battery discharge profiles!
See [CONTRIBUTING.md](CONTRIBUTING.md) for setup instructions, testing guidelines, and how to submit a pull request.

---

## Support the Project

If **EZ Power Profiler** saved you time on the bench, consider supporting ongoing development:

[![Buy Me a Coffee](https://img.shields.io/badge/Buy%20Me%20a%20Coffee-Support%20Development-yellow?logo=buymeacoffee&logoColor=black)](https://buymeacoffee.com/YOUR_BMC_USERNAME)

*(Maintainer note: replace `YOUR_BMC_USERNAME` here and in `.github/FUNDING.yml` with your actual Buy Me a Coffee username before publishing the release.)*

---

## License

Released under the [MIT License](LICENSE). See [CHANGELOG.md](CHANGELOG.md) for release notes.
