# EZ Power Profiler (Coin Cell Battery Simulator) — User Manual & Functional Flow

**Version:** 1.0.0  
**Hardware:** Nordic Semiconductor Power Profiler Kit II (PPK2) via `IRNAS/ppk2-api-python` (`ppk2-api 0.9.2`)  
**Platforms:** Windows & Linux (Python 3.11+)

> **Safety & Accuracy Reminders**
> - **DUT power is strictly `OFF`** on application launch and immediately after connecting.
> - In **Manual mode**, power is energized only when you flip the **Enable power output** slider switch (or press `Alt+P`). It is decoupled from the **Start / Stop** graph recording button.
> - In **automated simulations**, clicking **Start** applies the validated initial voltage and waits through a **`1.0 s` pre-trigger baseline** before auto-enabling DUT power in Source Meter mode. **Stop / Completed / Emergency Off / Disconnect** disable DUT power.
> - The commanded PPK2 **voltage setpoint** is not automatically equal to actual DUT terminal voltage (lead resistance, decoupling, and load regulation apply).
> - **No manufacturer-specific discharge curves are fabricated.** Entries without imported/verified curves display *"Verified discharge profile unavailable."* Bundled curves are clearly labeled **`[ILLUSTRATIVE]`** and are intended only for software testing and demonstration.
> - **Real hardware by default:** The GUI always launches in **`REAL PPK2`** mode (no mock checkbox in the UI). Use `--mock` for synthetic BLE IoT load waveforms labeled **`MOCK (SIMULATED)`**.

---

## 1. Launching the Application

```powershell
# Windows — Real Nordic PPK2 mode (default)
.\.venv\Scripts\python.exe main.py

# Windows — Mock mode (no PPK2 hardware required)
.\.venv\Scripts\python.exe main.py --mock

# Optional flags: --theme dark|light   --log-level DEBUG|INFO|WARNING|ERROR
```

```bash
# Linux
python3 main.py --mock
python3 main.py
```

For headless scripting, CI/CD, and AI coding-tool integration (`cli.py` and `mcp_server.py`), see [AUTOMATION_API.md](AUTOMATION_API.md).

On launch, a single window opens with:
- Top bar badges: Backend (`REAL PPK2` or `MOCK (SIMULATED)`), State (`DISCONNECTED`), Power (`DUT POWER: OFF`), Theme toggle, **Saved Sessions**, **Export CSV / JSON**, and the always-accessible red **EMERGENCY POWER OFF** button.
- Left rail (ordered by frequency of use):
  1. **1. Hardware** (Port selector with dropdown chevron + **Scan**, DUT voltage limits, **Source Meter / Ampere Meter** mode toggle, **Connect / Disconnect**)
  2. **2. Simulation** (Mode, Duration, SOC/Cap, V/Log intervals, **Start**, single **Pause / Resume** toggle, **Stop**, **Restart**, **New Session**)
  3. **3. Manual Voltage** (default **`3300 mV`**, synchronized mV / V / Slider / `-` `+` step controls with debounced auto-apply, **Enable power output** slider switch, decoupled **Start / Stop** live recording button with vector Play/Stop icon)
  4. **4. Battery & Curve** (compact summary + **Select…** popup)
- Right pane:
  - **5. Live Measurements** (8 KPI cards + progress bar; `CURRENT` shows `-- µA (offline)` before connecting and `Live (DUT OFF)` in Source Meter mode when output is off; `SOC / LIFE` shows `Est: -- (offline)` / `Est: -- (DUT OFF)` so idle floor noise never skews battery life)
  - **6. Real-Time Graphs** (`Live Capture: ON/OFF`, auto-scale indicator, **Reset / Fit Graphs**) with two tabs:
    - **DATA LOGGER** — **60 FPS immediate-mode `QPainter`** workspace (`LiveCurrentCanvas` current chart + `LiveLogicStrip` `D0–D7` + `LiveOverviewStrip` full-capture minimap with draggable/resizable gray viewport box and click-to-jump, **Shift+Drag** region selection, `WIN` vs `SEL` stats, `100ms`–`All` presets, `Lock Y`, `Relative`/`Absolute` timestamps, `Minimap` & `D:` toggles, fixed-width rate readout, and PNG **Screenshot** export)
    - **DISCHARGE CURVES** — PyQtGraph full-run history (`t = 0` to live cursor) for Voltage Setpoint (with reference curve & live marker), SOC %, and Accumulated Capacity
  - **PPK2 Command Log** (resizable console showing exact `-> TX`, `<- RX`, `!! ERR`, and `** SYS` lines)

---

## 2. State Machine & Functional Flow

### 2.1 Explicit Application State Machine

```mermaid
stateDiagram-v2
    [*] --> DISCONNECTED
    DISCONNECTED --> IDLE : Connect (no curve)
    DISCONNECTED --> READY : Connect (curve or Manual mode)
    IDLE --> READY : Select profile / Manual mode
    READY --> RUNNING : Start (1.0 s pre-trigger, then DUT ON in Source mode)
    RUNNING --> PAUSED : Pause
    PAUSED --> RUNNING : Resume
    RUNNING --> COMPLETED : Duration elapsed or cutoff reached
    RUNNING --> STOPPED : Stop / Emergency Power Off
    PAUSED --> STOPPED : Stop / Emergency Power Off
    COMPLETED --> READY : New Session
    STOPPED --> READY : New Session
    COMPLETED --> RUNNING : Start New / Restart
    STOPPED --> RUNNING : Start New / Restart
    RUNNING --> ERROR : Comm / USB failure
    PAUSED --> ERROR : Comm / USB failure
    ERROR --> READY : New Session (after reconnect)
    ERROR --> DISCONNECTED : Disconnect
    READY --> DISCONNECTED : Disconnect
```

### 2.2 End-to-End Operational Flow

```mermaid
flowchart TD
    A["Launch App (REAL PPK2, DUT POWER: OFF, Default 3300 mV)"] --> B["Scan & select PPK2 serial port (or launch with --mock)"]
    B --> C["Verify DUT Min/Max limits (default 1800–3600 mV; HW 800–5000 mV)"]
    C --> D["Click Connect -> CONNECTED / READY (DUT still OFF)"]
    D --> E{"Choose Operating Mode"}
    E -->|Manual Voltage Control| F["Adjust mV/V/Slider (auto-applies) -> Flip Enable power output (Alt+P)"]
    F --> G["Click Start (vector Play) to record graphs; Stop freezes view"]
    E -->|Time-Based Discharge| H["Open 'Select…' -> pick battery & profile"]
    E -->|Capacity-Based Simulation| H
    H --> I["Set Duration / Start SOC / Effective Cap"]
    I --> J["Click Start -> RUNNING (1.0 s baseline -> DUT ON in Source mode)"]
    J --> K{"During Run"}
    K -->|Pause| L["PAUSED: timer & graph X-axis frozen, button becomes Resume, voltage held"]
    L -->|Resume| J
    K -->|Stop / Emergency Off| M["STOPPED: DUT OFF, graphs & KPI stats frozen"]
    K -->|Duration / Cutoff| N["COMPLETED: DUT OFF, graphs & KPI stats frozen"]
    M --> O{"Next Action"}
    N --> O
    O -->|Adjust settings & re-run| P["Click 'New Session' -> READY (clears graphs)"]
    O -->|Quick re-run with edits| Q["Edit settings -> click 'Start New'"]
    O -->|Re-run identical config| R["Click 'Restart'"]
    P --> J
    Q --> J
    R --> J
```

---

## 3. Graph & Statistics Behavior by State

| State | Real-Time Graphs | Live Current KPI | Avg / Peak / Consumed / Est. Life KPIs | CSV Session Log |
|---|---|---|---|---|
| `DISCONNECTED` | Empty | `-- µA` (`offline`) | `--` / `Est: -- (offline)` | Closed |
| `IDLE` / `READY` (DUT OFF, Source) | Streams only when **Start** recording is active | `Live (DUT OFF)` noise floor | Not polluted by idle noise (`Est: -- (DUT OFF)`) | Closed |
| `IDLE` / `READY` (recording w/ load) | Streams live from `t = 0` at 60 FPS | Live | Accumulating | Closed |
| `RUNNING` | Appends `100.0 kS/s` peak-envelope batches | Live | Accumulating | Writing |
| `PAUSED` | X-axis frozen (no vertical scratch lines stacked) | Live | Held (paused time excluded) | Continues logging |
| `STOPPED` | **Frozen & preserved** | Live hardware draw | **Frozen at stop values** | Flushed & closed |
| `COMPLETED` | **Frozen & preserved** | Live hardware draw | **Frozen at final values** | Flushed & closed |
| `ERROR` | **Frozen & preserved** | Live / `--` | **Frozen at error point** | Flushed & closed |

**Data Logger Controls (`6. Real-Time Graphs` → `DATA LOGGER`):**
- **60 FPS Immediate-Mode `QPainter` Rendering:** Current chart, `D0–D7` logic strip, and overview minimap render without PyQtGraph scene-graph overhead.
- **Pan / Zoom / Selection:** Left-drag pans X only (time); mouse wheel zooms X anchored at the cursor; **Shift+Drag** creates a selection window (drag left/right edges to resize); **Overview minimap** gray box drags/resizes the viewport and clicks outside jump directly.
- **Visible-Window Auto-Scale & Units:** Y-axis auto-scales to the peak inside the visible X window (floor pinned at `0` when all readings are non-negative) and switches **`µA ↔ mA`** automatically. Individual **KPI / `WIN` / `SEL`** readings format independently in their best unit (e.g., `0.3 µA`, `398.0 µA`, `176.076 mA`).
- **Toolbar:** `Lock Y`, `Relative`/`Absolute` (`HH:MM:SS`), fixed-width monospace `Rate:` (`100.0 kS/s`), presets (`100ms`, `1s`, `5s`, `10s`, `30s`, `1min`, `All`), `Minimap`, `Screenshot` (PNG), `D:` digital master toggle + `0–7` channel pills.
- **Live Capture Toggle:** Green `Live Capture: ON` streams live updates; `OFF` freezes the viewport for inspection while acquisition and logging continue.

---

## 4. Step-by-Step Workflows

### 4.1 Time-Based Discharge Simulation (Mode A)

Use this mode for **accelerated voltage-profile tests** (e.g., compressing a CR2032 discharge curve into `1 minute`, `5 minutes`, or `30 minutes`).

1. **Connect hardware:** Scan and pick your `[PPK2]` serial port (or launch with `--mock`). Confirm **DUT Limits** (default `1800–3600 mV`, hard hardware bounds `800–5000 mV`). Click **Connect**.
2. **Select battery & curve:** Click **Select…** in Panel 4, pick **Manufacturer** and **Model** (e.g., `Panasonic` → `CR2032`), inspect the curve and tooltip (`When to use:`), and click **Use Selected Battery**.
3. **Configure simulation:** Set **Mode** to **`Time-Based Discharge`**, choose a **Duration** preset (`1 minute`–`24 hours`) or exact seconds, and set starting **SOC %** and **V / Log Int.**
4. **Run:** Click **Start**. In Source Meter mode, the app applies the initial voltage, captures a **`1.0 s` pre-trigger baseline**, and then auto-enables DUT power ON.
5. **Pause / Resume (optional):** Click **Pause** (button switches to blue **Resume**) to freeze active elapsed time, hold voltage, and avoid stacking X-axis points. Click **Resume** (switches back to amber **Pause**) to continue monotonically.
6. **Finish or Stop:** Wait for **`COMPLETED`** or click **Stop** / **EMERGENCY POWER OFF**. DUT power turns **OFF** automatically and graphs/stats freeze for inspection.
7. **Start Another Session:** Click **New Session** to clear graphs and return to **`READY`**, edit directly and click **Start New**, or click **Restart**.

> *Note:* Time-Based mode is an accelerated voltage-profile test, **not** a prediction of real coin-cell lifetime.

---

### 4.2 Capacity-Based Simulation (Mode B)

Estimates voltage from **real measured current consumption**:
- $Q_{\text{used}}\ (\text{mAh}) = \int I(\text{mA}) \, dt(\text{hours})$ (trapezoidal integration on monotonic timestamps)
- $\text{SOC}\ (\%) = \text{SOC}_{\text{initial}} - 100 \times \dfrac{Q_{\text{used}}}{C_{\text{effective}}}$

1. Connect and select a battery & curve (`soc_vs_voltage` or `capacity_vs_voltage` recommended).
2. Set **Mode** to **`Capacity-Based Simulation`**, set **Effective Cap.** and starting **SOC %**.
3. Click **Start** (applies voltage, captures `1.0 s` pre-trigger baseline, enables DUT power in Source Meter mode).
4. Runs until cutoff voltage or `0%` SOC is reached (`COMPLETED`), turning DUT power OFF automatically.

---

### 4.3 Manual Voltage Control & Live Capture (Mode C)

1. Connect hardware (DUT power starts **OFF**).
2. Set voltage in **mV**, **V**, the **Slider**, or **`-` / `+`** step buttons (default **`3300 mV`**). Values **auto-apply** with a short debounce while connected—unsafe values show an inline error and are **never** silently clamped.
3. Flip the **Enable power output** slider switch (or press `Alt+P`). Graphs do **not** start recording automatically.
4. Click the **Start** capture button (crisp vector Play icon) to begin streaming at 60 FPS; click **Stop** anytime to freeze the waveform while optionally keeping DUT power ON. Clicking **Stop** also sends `STOP_MEASURING` cleanly to the PPK2.

---

### 4.4 Importing, Editing & Comparing Custom Profiles

1. Click **Select…** → **Import CSV / JSON…** (or **Manage / Compare** from Panel 4).
2. Malformed files, missing/non-numeric values, duplicate or non-monotonic X values, and unsupported units are strictly rejected.
3. Original raw data points are preserved separately from normalized NumPy interpolation arrays.
4. Extrapolation beyond a profile's verified range is **blocked by default** unless you check **Allow extrapolation beyond profile bounds**.

See [PROFILE_FORMAT.md](PROFILE_FORMAT.md) for the exact CSV and JSON schema.

---

### 4.5 Saved Sessions, Recovery & Data Export

- Every simulation creates `data/sessions/<session_id>/` containing `measurements.csv` and `session.json`.
- Unclosed sessions from unexpected shutdowns are automatically detected and recovered (`final_state: "RECOVERED"`).
- Click **Saved Sessions** to browse, inspect metadata/events, reload waveforms into the Data Logger + Overview minimap + Discharge Curves, and export CSV/JSON bundles.

---

### 4.6 PPK2 Command Log & Emergency Power Off

- Shows timestamped `-> TX`, `<- RX`, `!! ERR`, and `** SYS` hardware traffic.
- **EMERGENCY POWER OFF** (red top-right button) cancels any pending pre-trigger timer, drains queued voltage commands, immediately disables DUT power, and freezes graphs for inspection.

---

## 5. Verified Test Coverage Matrix

Verified via `powershell -ExecutionPolicy Bypass -File .\scripts\run_release_gate.ps1` (**95 passing tests**, 0 failed, 0 warnings):

| Area | Test Module | Verified Behaviors |
|---|---|---|
| Cold launch & UI flows | `tests/test_gui_flows.py` | Single window, `DUT POWER: OFF`, auto-apply voltage, decoupled `Start`/`Stop`, `1.0 s` pre-trigger, single `Pause`/`Resume` toggle, monotonic resume, post-Stop freeze |
| Release regression | `tests/test_release_regression.py` | Real PPK2 default (even with stale `use_mock_mode: true`), no mock checkbox, pre-trigger cancel safety, capacity simulation export/reload, 50k decoder throughput & PNG screenshot |
| 7-gate matrix & 200k soak | `tests/test_release_gate_matrix.py` | Package imports, release files, CLI `--help`, corrupt `settings.json` recovery, FPS `[30, 60]` clamp, corrupt session dir, hw mode switch, select/zoom/reset, 200k-sample soak |
| UI responsiveness & PPK2 RX | `tests/test_ui_responsiveness.py` | Stale binary stream flush + `0x82` retry, read coalescing, `KpiCard` caching, `:disabled` styling, `1080p` 50k dense noise responsiveness, visible-window `mA ↔ µA` switching |
| Headless CLI backend | `tests/test_cli_backend.py` | Zero-`PySide6` imports, every CLI subcommand in `--mock` mode, JSON error exit codes `0/2/3`, ampere+power_on rejection, `pretrigger_s` warmup & cancel cleanup, session slicing, profile validation |
| `stdio` MCP server | `tests/test_mcp_server.py` | Real-pipe JSON-RPC 2.0 lifecycle, silent notifications, all 9 tools, `300 s` caps, `-32601` / `-32700` errors, clean EOF exit with zero stray stdout |
| Hardware validation & mocks | `tests/test_hardware_validation.py` | 800–5000 mV bounds, DUT bounds, non-int/bool rejection, no auto-power-on, fault/disconnect injection |
| Battery database & profiles | `tests/test_battery_profiles.py`, `tests/test_requirements_traceability.py` | 10 manufacturers, zero fabricated curves, interpolation, no silent extrapolation, CSV/JSON roundtrip, malformed rejection |
| Simulation math & state machine | `tests/test_simulation_engine.py`, `tests/test_state_machine.py` | Pause-excluded monotonic timing, trapezoidal capacity integration, cutoff stop, locked controls, valid/invalid transitions |
| Session logging & gap features | `tests/test_session_storage.py`, `tests/test_gap_features.py` | Unique ID, schema, throttling, crash recovery, Ampere mode, `R_int` model, battery life estimator, `Alt+P`, `QPainter` Data Logger overview & peak-envelope chronological order |

For physical Nordic PPK2 bench verification (including live `COM10` CLI/MCP results), see [HARDWARE_VALIDATION.md](HARDWARE_VALIDATION.md).
