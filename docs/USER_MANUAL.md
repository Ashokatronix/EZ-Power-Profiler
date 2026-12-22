# Coin Cell Battery Simulator — User Manual & Functional Flow

**Version:** 1.0.0  
**Hardware:** Nordic Semiconductor Power Profiler Kit II (PPK2) via `IRNAS/ppk2-api-python` (`ppk2-api 0.9.2`)  
**Platforms:** Windows & Linux (Python 3.11+)

> **Safety & Accuracy Reminders**
> - **DUT power is strictly `OFF`** on application launch and immediately after connecting. Power is only energized when you explicitly click **Enable DUT Power**.
> - The commanded PPK2 **voltage setpoint** is not automatically equal to actual DUT terminal voltage (lead resistance, decoupling, and load regulation apply).
> - **No manufacturer-specific discharge curves are fabricated.** Entries without imported/verified curves display *"Verified discharge profile unavailable."* Bundled curves are clearly labeled **`[ILLUSTRATIVE]`** and are intended only for software testing and demonstration.
> - In **Mock mode** (`--mock`), all measurements are synthetic BLE IoT load waveforms labeled **`MOCK (SIMULATED)`**.

---

## 1. Launching the Application

```powershell
# Windows — Mock mode (no PPK2 hardware required)
.\.venv\Scripts\python.exe main.py --mock

# Windows — Real Nordic PPK2 mode
.\.venv\Scripts\python.exe main.py

# Optional flags: --theme dark|light   --log-level DEBUG|INFO|WARNING|ERROR
```

```bash
# Linux
python3 main.py --mock
python3 main.py
```

On launch, a single window opens with:
- Top bar badges: Backend (`REAL PPK2` or `MOCK (SIMULATED)`), State (`DISCONNECTED`), Power (`DUT POWER: OFF`), Theme toggle, **Saved Sessions**, **Export CSV / JSON**, and the always-accessible red **EMERGENCY POWER OFF** button.
- Left rail (ordered by frequency of use):
  1. **1. Hardware Connection**
  2. **2. Simulation Controls**
  3. **3. Manual Voltage Control**
  4. **4. Selected Battery & Curve** (compact summary + **Select / View Curve…** popup)
- Right pane:
  - **5. Live Measurements** (8 KPI cards + progress bar)
  - **6. Real-Time Graphs** (`Live Capture: ON/OFF`, auto-scale indicator, **Reset / Fit Graphs**)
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
    READY --> RUNNING : Start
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
    A["Launch App (DUT POWER: OFF)"] --> B{"Mock or Real PPK2?"}
    B -->|Mock| C["Select MOCK://PPK2-SIM"]
    B -->|Real| D["Scan & select PPK2 serial port"]
    C --> E["Verify DUT Min/Max limits (800–5000 mV)"]
    D --> E
    E --> F["Click Connect -> CONNECTED / READY (DUT still OFF)"]
    F --> G{"Choose Operating Mode"}
    G -->|Manual Voltage Control| H["Set mV/V or Slider -> Apply Voltage -> Enable DUT Power"]
    H --> I["Monitor live current on graphs (Live Capture: ON)"]
    G -->|Time-Based Discharge| J["Open 'Select / View Curve...' -> pick battery & profile"]
    G -->|Capacity-Based Simulation| J
    J --> K["Set Duration / Start SOC / Effective Cap"]
    K --> L["Enable DUT Power (explicit safety step)"]
    L --> M["Click Start -> RUNNING (CSV logging starts)"]
    M --> N{"During Run"}
    N -->|Pause| O["PAUSED: timer & graph X-axis frozen, voltage held, CSV continues"]
    O -->|Resume| M
    N -->|Stop / Emergency Off| P["STOPPED: DUT OFF, graphs & KPI stats frozen"]
    N -->|Duration / Cutoff| Q["COMPLETED: DUT OFF, graphs & KPI stats frozen"]
    P --> R{"Next Action"}
    Q --> R
    R -->|Adjust settings & re-run| S["Click 'New Session' -> READY (clears graphs)"]
    R -->|Quick re-run with edits| T["Edit settings -> click 'Start New'"]
    R -->|Re-run identical config| U["Click 'Restart'"]
    S --> M
    T --> M
    U --> M
```

---

## 3. Graph & Statistics Behavior by State

This rule prevents finished session charts from ever being overwritten by idle noise:

| State | Real-Time Graphs | Live Current KPI | Avg / Peak / Consumed KPIs | CSV Session Log |
|---|---|---|---|---|
| `DISCONNECTED` | No data | `--` | Frozen | Closed |
| `IDLE` / `READY` | Streams live from `t = 0` when **Live Capture: ON** | Live | Live manual preview | Closed |
| `RUNNING` | Appends simulation points when **Live Capture: ON** | Live | Accumulating | Writing |
| `PAUSED` | X-axis frozen (no vertical scratch lines stacked) | Live | Held (paused time excluded) | Continues logging |
| `STOPPED` | **Frozen & preserved** | Live hardware draw | **Frozen at stop values** | Flushed & closed |
| `COMPLETED` | **Frozen & preserved** | Live hardware draw | **Frozen at final values** | Flushed & closed |
| `ERROR` | **Frozen & preserved** | Live / `--` | **Frozen at error point** | Flushed & closed |

**Live Capture Toggle (`6. Real-Time Graphs` header):**
- **`Live Capture: ON` (green):** Streams live PPK2 points onto graphs during `IDLE`/`READY` (e.g., Manual mode) and `RUNNING`.
- **`Live Capture: OFF` (gray):** Freezes graph rendering so you can zoom, pan, and inspect current spikes while hardware acquisition and CSV logging continue uninterrupted.

**Auto-Scaling Units & Reset:**
- Current plot and current KPIs automatically switch between **`µA`** (peak ≤ 1 mA) and **`mA`** (peak > 1 mA).
- Consumed charge plot and KPI automatically switch between **`µAh`** (< 1 mAh) and **`mAh`** (≥ 1 mAh).
- Underlying CSV logs always store full precision in `µA` and `mAh`.
- Click **Reset / Fit Graphs** anytime to auto-fit all four plots back to full view.

---

## 4. Step-by-Step Workflows

### 4.1 Coin-Cell Time-Based Discharge Simulation Flow (Mode A)

Use this mode for **accelerated voltage-profile tests** (for example, testing BLE firmware brownout behavior across a 1000-hour CR2032 curve compressed into `1 minute`, `5 minutes`, or `30 minutes`).

1. **Connect hardware:** In Panel 1, check **Use Mock PPK2** (for testing) or scan and pick your `[PPK2]` serial port. Confirm **DUT Limits** (default `1800–3600 mV`, hard hardware bounds `800–5000 mV`). Click **Connect**. Wait for the green **`CONNECTED`** badge.
2. **Select battery & curve:** In Panel 4, click **Select / View Curve…** to open the selector popup:
   - Choose **Manufacturer** and **Model** (e.g., `Panasonic` → `CR2032`).
   - Check/uncheck **Include generic illustrative curves**.
   - Hover over any entry in **Profile** to view the **`When to use:`** recommendation, curve type, units, load, temperature, verification status, and notes.
   - Visually inspect the curve on the right-hand plot, then click **Use Selected Battery**.
3. **Configure simulation:** In Panel 2:
   - Set **Mode** to **`Time-Based Discharge`**.
   - Choose a **Duration** preset (`1 minute`, `5 minutes`, `15 minutes`, `30 minutes`, `1 hour`, `6 hours`, `24 hours`) or enter an exact duration in seconds.
   - Optionally set starting **SOC %** (`1–100%`) and **V / Log Int.** (voltage update interval & CSV logging interval).
4. **Energize DUT (explicit safety step):** In Panel 3, click **Apply Voltage** (optional pre-check) and **Enable DUT Power** so `DUT POWER: ON` turns green. *(If you click Start with DUT power OFF, the app logs a clear reminder in the Command Log and status bar.)*
5. **Run:** Click **Start**. The reference curve overlays as a dashed line, and the live setpoint marker advances monotonically.
6. **Pause / Resume (optional):**
   - Click **Pause** to freeze elapsed time, hold the current voltage, keep measuring current, and avoid stacking points on the graph. Paused time is excluded from simulation duration.
   - Click **Resume** to continue seamlessly from the paused position.
7. **Finish or Stop:**
   - Wait for **`COMPLETED`** or click **Stop** (or **EMERGENCY POWER OFF** anytime). DUT power turns **OFF** by default, and the graphs/stats freeze for inspection.
8. **Update & Start Another Session:**
   - Click **New Session** to clear graphs/counters and return to **`READY`**, adjust settings/battery, and click **Start**.
   - Or adjust settings directly while `STOPPED`/`COMPLETED` and click **Start New** (or **Restart** to re-run immediately).

> *Note:* Time-Based mode is an accelerated voltage-profile test, **not** a prediction of real coin-cell lifetime.

---

### 4.2 Capacity-Based Simulation Flow (Mode B)

Use this mode to estimate voltage from **real measured current consumption**:
- $Q_{\text{used}}\ (\text{mAh}) = \int I(\text{mA}) \, dt(\text{hours})$ (trapezoidal integration on monotonic timestamps)
- $\text{SOC}\ (\%) = \text{SOC}_{\text{initial}} - 100 \times \dfrac{Q_{\text{used}}}{C_{\text{effective}}}$

1. Connect and select a battery & curve (hover tooltip recommends **`soc_vs_voltage`** or **`capacity_vs_voltage`** curves for this mode).
2. In Panel 2, set **Mode** to **`Capacity-Based Simulation`**.
3. Set **Effective Cap.** (clearly distinguished from datasheet nominal capacity) and starting **SOC %**.
4. Enable **DUT Power** explicitly and click **Start**.
5. The simulation runs until the configured cutoff voltage or `0%` SOC is reached (`COMPLETED`), turning DUT power OFF automatically.

> *Note:* Capacity-Based simulation is an approximation unless load-dependent internal resistance ($V_{\text{terminal}} = V_{\text{OCV}} - I \cdot R_{\text{int}}$) and temperature effects are modeled and validated.

---

### 4.3 Manual Voltage Control & Live Capture Flow (Mode C)

Use this mode for bench power supply testing, quick current profiling, and brownout spot-checks:

1. Connect hardware (Panel 1). Confirm **`CONNECTED`** and **`DUT POWER: OFF`**.
2. Set **Mode** to **`Manual Voltage Control`** (automatic simulation updates are disabled).
3. Set voltage in **mV**, **V**, the **Slider**, or **`-` / `+`** buttons with your chosen **step size**.
4. Click **Apply Voltage** — the command is validated strictly against PPK2 (`800–5000 mV`) and DUT limits without silent clamping. Check the **PPK2 Command Log** for:
   ```text
   -> SET_SOURCE_VOLTAGE 3.000 V (3000 mV)
   <- OK voltage setpoint = 3.000 V (3000 mV)
   ```
5. Click **Enable DUT Power**.
6. With **`Live Capture: ON`**, live current, voltage setpoint, and charge stream immediately onto the 4 graphs. Toggle **`Live Capture: OFF`** whenever you want to freeze and inspect a spike.

---

### 4.4 Importing, Editing & Comparing Custom Profiles

1. Click **Select / View Curve…** → **Import CSV / JSON…** (or **Manage / Compare** from Panel 4).
2. Malformed files, missing/non-numeric values, duplicate or non-monotonic X values, and unsupported units are strictly rejected.
3. Original raw data points are preserved separately from normalized NumPy interpolation arrays.
4. Extrapolation beyond a profile's verified range is **blocked by default** unless you explicitly check **Allow extrapolation beyond profile bounds**.
5. In **Manage / Compare**, check two or more profiles and click **Compare Checked Curves** to overlay them.

See [PROFILE_FORMAT.md](PROFILE_FORMAT.md) for the exact CSV and JSON schema.

---

### 4.5 Saved Sessions & Data Export

- Every simulation creates a unique session directory under `data/sessions/<session_id>/` containing:
  - `measurements.csv` (streaming writer with bounded memory buffer)
  - `session.json` (full config, battery/profile metadata, summary stats, and event timeline)
- Click **Saved Sessions** in the top bar to browse, inspect metadata/events, replay all 4 recorded graphs, and export CSV or JSON bundles.
- Use **Export CSV** / **Export JSON** in the top bar to export the most recent session directly.

---

### 4.6 PPK2 Command Log & Emergency Power Off

- The **PPK2 Command Log** at the bottom-right shows timestamped hardware traffic:
  - `->` **TX** command sent (e.g., `SCAN_PORTS`, `CONNECT`, `USE_SOURCE_METER`, `SET_SOURCE_VOLTAGE`, `TOGGLE_DUT_POWER`, `START_MEASURING`, `EMERGENCY_POWER_OFF`)
  - `<-` **RX** confirmation/response
  - `!!` **ERR** validation rejection or communication/USB failure
  - `**` **SYS** lifecycle events and safety reminders (e.g., DUT power OFF reminder)
- Click **Clear** to clear the log display (application log files in `data/logs/` continue recording).
- **EMERGENCY POWER OFF** (red top-right button) stays accessible in every mode and state. It drains pending voltage commands, issues immediate stop + DUT power-off, and freezes the current graph for post-mortem inspection.

---

## 5. Verified Test Coverage Matrix

All software flows documented in this manual are verified automatically via `pytest` (**33 passing tests**):

| Area | Test Module | Verified Behaviors |
|---|---|---|
| Cold launch & UI safety | `tests/test_gui_flows.py` | Single top-level window, `MOCK (SIMULATED)` badge, `DUT POWER: OFF`, `DISCONNECTED` |
| Manual mode & Live Capture | `tests/test_gui_flows.py` | Connect → `CONNECTED`/`READY`, apply 3000 mV, DUT power ON, Command Log TX/RX, Live Capture ON/OFF/ON |
| Time-Based lifecycle & graph preservation | `tests/test_gui_flows.py` | Battery dialog toggle & tooltips, `1 minute` preset, `Pause` (no X-axis stacking), monotonic `Resume`, `Stop` preserves graph & avg current, `New Session` reset, `Emergency Power Off`, Saved Sessions replay |
| Voltage safety & auto-scaling | `tests/test_gui_flows.py` | Rejects out-of-DUT-range voltage, `µA`→`mA` at 1 mA, `µAh`→`mAh` at 1 mAh, Reset/Fit Graphs |
| Hardware validation & mocks | `tests/test_hardware_validation.py` | 800–5000 mV bounds, DUT bounds, non-int/bool rejection, no auto-power-on, fault/disconnect injection |
| Battery database & profiles | `tests/test_battery_profiles.py` | 10 manufacturers, zero fabricated curves, interpolation, no silent extrapolation, CSV/JSON roundtrip, malformed rejection |
| Simulation math & state machine | `tests/test_simulation_engine.py`, `tests/test_state_machine.py` | Pause-excluded monotonic timing, trapezoidal capacity integration, cutoff stop, locked controls, valid/invalid transitions |
| Session logging & export | `tests/test_session_storage.py` | Unique session ID, all required columns, interval throttling, CSV/JSON export & reload |

Before connecting a production DUT to physical hardware, also complete the bench checklist in [HARDWARE_VALIDATION.md](HARDWARE_VALIDATION.md).
