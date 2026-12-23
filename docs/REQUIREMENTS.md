# Requirements Specification — Coin Cell Battery Simulator & PPK2 Power Profiler

**Document Version:** 1.0  
**Reference Benchmark:** Nordic Semiconductor nRF Connect Power Profiler **v4.4.1** (`pc-nrfconnect-ppk`), Qoitech Otii Arc/Ace Pro (+ Battery Toolbox), Joulescope JS220/JS320, Monsoon Power Monitor  
**Target Hardware:** Nordic PPK2 (`ppk2-api 0.9.2`) & Virtual Simulator (`MockPPK2Controller`)

Status Legend: **IMPL** = Implemented & verified | **PARTIAL** = Partially implemented | **GAP** = Roadmap improvement (not yet implemented)

---

## 1. Hardware Integration & PPK2 Power Profiler Modes (`REQ-HW`)

| ID | Priority | Requirement | Benchmark Ref | Status |
|---|---|---|---|---|
| `REQ-HW-001` | MUST | Auto-detect connected PPK2 serial devices on Windows & Linux and list all available serial ports with manual selection. | nRF PP v4.4.1 | **IMPL** |
| `REQ-HW-002` | MUST | Connect/disconnect cleanly via a dedicated background worker thread without freezing the GUI. | nRF PP v4.4.1 | **IMPL** |
| `REQ-HW-003` | MUST | Prevent concurrent multi-process serial access (exclusive port lock on POSIX; single worker owns I/O handle). | PPK2 / Safety | **IMPL** |
| `REQ-HW-004` | MUST | Operate in **Source Meter Mode** supplying validated voltages from **800 mV to 5000 mV**. | nRF PP v4.4.1 | **IMPL** |
| `REQ-HW-005` | SHOULD | Operate in **Ampere Meter Mode** (inline current measurement with external DUT supply 0.8–5.0 V). | nRF PP v4.4.1 | **IMPL** |
| `REQ-HW-006` | MUST | Detect unexpected USB disconnection and serial errors, stop active simulation safely, and update UI state. | PPK2 / Safety | **IMPL** |
| `REQ-HW-007` | SHOULD | Capture and display **8 digital logic channels (D0–D7)** synchronized with current samples for firmware event correlation. | nRF PP v4.4.1 | **IMPL** |
| `REQ-HW-008` | SHOULD | Support high-rate raw sample capture (PPK2 **100 kS/s**) with vectorized NumPy decoding, 4 MB RX buffer, crystal sample-count timing, and 60 FPS `QPainter` display. | nRF PP v4.4.1 | **IMPL** |
| `REQ-HW-009` | COULD | Support **analog (rising/falling edge) and digital triggers** with configurable **pre-trigger offset**. | nRF PP v4.3–4.4.1 | **GAP** |
| `REQ-HW-010` | COULD | Read/display PPK2 hardware calibration modifiers (`R`, `GS`, `GI`, `O`, `S`, `I`, `UG`, `HW`) and firmware info. | nRF PP v4.4.1 | **PARTIAL** |

---

## 2. Hardware Safety & Command Validation (`REQ-SAFE`)

| ID | Priority | Requirement | Status |
|---|---|---|---|
| `REQ-SAFE-001` | MUST | Never enable DUT power automatically on launch or connect. | **IMPL** |
| `REQ-SAFE-002` | MUST | Require an explicit user action to toggle DUT power ON/OFF (and reject ON if no voltage setpoint is configured). | **IMPL** |
| `REQ-SAFE-003` | MUST | Strictly validate every voltage command against both PPK2 range (**800–5000 mV**) and configured DUT limits without silently clamping or substituting. | **IMPL** |
| `REQ-SAFE-004` | MUST | Provide an always-accessible **Emergency Power Off** control that bypasses queued voltage commands and halts output immediately. | **IMPL** |
| `REQ-SAFE-005` | MUST | Reject non-numeric, boolean, or fractional-mV voltage inputs. | **IMPL** |
| `REQ-SAFE-006` | MUST | Clearly distinguish commanded **voltage setpoint** from actual measured DUT terminal voltage. | **IMPL** |
| `REQ-SAFE-007` | MUST | Disable DUT power and safely close serial port on application exit (`closeEvent`). | **IMPL** |
| `REQ-SAFE-008` | SHOULD | Support global keyboard shortcut **`Alt + P`** (Win/Linux) / **`Option + P`** (macOS) to toggle DUT power rapidly. *(nRF PP v4.4.0)* | **IMPL** |

---

## 3. Battery Database & Discharge Profile Management (`REQ-PROF`)

| ID | Priority | Requirement | Status |
|---|---|---|---|
| `REQ-PROF-001` | MUST | Provide catalog across 10 manufacturers (Panasonic, Energizer, Duracell, Maxell, Renata, Murata, VARTA, GP Batteries, Sony Historical, Custom) and models CR2016/CR2025/CR2032/CR2450/CR2477/Custom. | **IMPL** |
| `REQ-PROF-002` | MUST | Never fabricate manufacturer-specific discharge curves; display `"Verified discharge profile unavailable."` when unavailable. | **IMPL** |
| `REQ-PROF-003` | MUST | Label generic example curves explicitly as **`[ILLUSTRATIVE]`** and never treat them as certified manufacturer data. | **IMPL** |
| `REQ-PROF-004` | MUST | Import/export profiles in **JSON** and **CSV** supporting `time_vs_voltage`, `capacity_vs_voltage`, and `soc_vs_voltage` while preserving raw points and units separately from normalized arrays. | **IMPL** |
| `REQ-PROF-005` | MUST | Reject malformed files, <2 points, missing/non-finite values, duplicate or non-monotonic X values, and implausible voltages. | **IMPL** |
| `REQ-PROF-006` | MUST | Interpolate curves using NumPy and block extrapolation outside profile bounds unless explicitly enabled by the user. | **IMPL** |
| `REQ-PROF-007` | MUST | Provide metadata editor, single-curve preview popup, `"When to use:"` hover tooltips, and multi-profile overlay comparison. | **IMPL** |
| `REQ-PROF-008` | COULD | Provide **Battery Profiler / Recorder** wizard to characterize a real coin cell directly via load test (like Otii Battery Toolbox). | **GAP** |

---

## 4. Discharge Simulation Modes & State Machine (`REQ-SIM`)

| ID | Priority | Requirement | Status |
|---|---|---|---|
| `REQ-SIM-001` | MUST | Implement **Time-Based Discharge** mode scaling any discharge curve to presets (**1 min**, 5 min, 15 min, 30 min, 1 h, 6 h, 24 h) or custom duration using monotonic elapsed time. | **IMPL** |
| `REQ-SIM-002` | MUST | Implement **Capacity-Based Simulation** integrating measured current `Q_used = ∫ I(mA) dt(h)` on actual timestamps to derive remaining SOC and voltage, stopping at cutoff. | **IMPL** |
| `REQ-SIM-003` | MUST | Implement **Manual Voltage Control** (default `3300 mV`) with synchronized mV/V inputs, slider, `+/-` step buttons, debounced auto-apply (no Apply button), `Enable power output` toggle switch, and decoupled `Start`/`Stop` recording button. | **IMPL** |
| `REQ-SIM-004` | MUST | Implement explicit state machine: `DISCONNECTED`, `IDLE`, `READY`, `RUNNING`, `PAUSED`, `COMPLETED`, `STOPPED`, `ERROR` with guarded transitions. | **IMPL** |
| `REQ-SIM-005` | MUST | **Pause** (single **Pause / Resume** toggle button) freezes active elapsed time, holds voltage, excludes paused time from duration, continues CSV logging, and avoids stacking duplicate X-axis points. | **IMPL** |
| `REQ-SIM-006` | MUST | **Resume** (same toggle button) continues seamlessly from the paused position without resetting curves or counters. | **IMPL** |
| `REQ-SIM-007` | MUST | **Stop / Completed / Error** preserves graphs and summary stats (`avg`, `peak`, `consumed`) without overwriting them with idle data; unlocks settings for **New Session**, **Start New**, or **Restart**. | **IMPL** |
| `REQ-SIM-008` | MUST | Prevent changing battery/profile or applying manual voltage while automatic simulation is active (`RUNNING` / `PAUSED`). | **IMPL** |
| `REQ-SIM-009` | COULD | Support validated **dynamic internal resistance** model `V_terminal = V_OCV(SOC) - I_load * R_int(SOC, T)` with pulse recovery & temperature scaling (like Otii Battery Toolbox) once PPK2 latency is validated. | **PARTIAL** |
| `REQ-SIM-010` | COULD | Provide **Expected Battery Life Estimator** widget projecting hours/days/months/years from measured average current + self-discharge rate. | **IMPL** |

---

## 5. GUI Dashboard & Usability (`REQ-UI`)

| ID | Priority | Requirement | Status |
|---|---|---|---|
| `REQ-UI-001` | MUST | Provide clean Light and Dark themes with no clipped headers or stray top-level windows. | **IMPL** |
| `REQ-UI-002` | MUST | Provide two-tab workspace: **60 FPS immediate-mode `QPainter` Data Logger** (`Current`, `D0–D7`, `Overview` minimap, `Screenshot`) and full-run **Discharge Curves** (Voltage w/ ref curve & marker, SOC, Capacity) with **Reset / Fit Graphs**. | **IMPL** |
| `REQ-UI-003` | MUST | Auto-scale current Y-axis to the visible window peak (floor pinned at `0` when non-negative), switching **`µA ↔ mA`** automatically; format KPI / `WIN` / `SEL` readings independently and charge between **`µAh`** and **`mAh`**. | **IMPL** |
| `REQ-UI-004` | MUST | Provide **Live Capture: ON/OFF** toggle to stream live waveforms in Manual/READY mode or freeze graphs for inspection while logging continues. | **IMPL** |
| `REQ-UI-005` | MUST | Provide live **PPK2 Command Log** displaying timestamped `-> TX`, `<- RX`, `!! ERR`, and `** SYS` commands (e.g., `SET_SOURCE_VOLTAGE 3.000 V (3000 mV)`). | **IMPL** |
| `REQ-UI-006` | SHOULD | Provide **drag-to-select time window** on current graph computing region-specific `I_avg`, `I_min`, `I_max`, duration, charge (`µAh`/`mAh`), and energy (`mWh`/`J`). *(nRF PP v4.4.1)* | **IMPL** |
| `REQ-UI-007` | SHOULD | Provide **relative vs. absolute wall-clock timestamp** X-axis toggle (avoiding v4.4.1 bug where relative values showed under absolute mode). *(nRF PP v4.4.1)* | **IMPL** |
| `REQ-UI-008` | COULD | Display **instantaneous Power (mW) & cumulative Energy (mWh)** KPI cards and optional **UART/serial log sync** marker overlay (like Otii Arc/Ace). | **PARTIAL** |

---

## 6. Data Logging, Export & Recovery (`REQ-LOG`)

| ID | Priority | Requirement | Status |
|---|---|---|---|
| `REQ-LOG-001` | MUST | Assign unique session IDs and stream measurements to CSV + metadata/events JSON with configurable logging interval and bounded memory buffer. | **IMPL** |
| `REQ-LOG-002` | MUST | Support exporting sessions to **CSV** and **JSON** bundles (preserving full configuration & profile metadata). | **IMPL** |
| `REQ-LOG-003` | MUST | Provide **Saved Sessions** viewer to reopen previous runs and replay all 4 graphs. | **IMPL** |
| `REQ-LOG-004` | COULD | Support **crash/unexpected-shutdown session recovery** on next launch. *(nRF PP v4.3.0)* | **IMPL** |
| `REQ-LOG-005` | COULD | Support exporting/importing **nRF Power Profiler `.ppk` / compatible CSV** captures for interoperability. | **GAP** |

---

## 7. Virtual Simulation & Testing (`REQ-SIMTEST`)

| ID | Priority | Requirement | Status |
|---|---|---|---|
| `REQ-SIMTEST-001` | MUST | Provide `MockPPK2Controller` simulating BLE sleep/advertising bursts, voltage commands, power toggle, and fault injection (disconnect & command rejection). | **IMPL** |
| `REQ-SIMTEST-002` | MUST | Clearly label all synthetic readings as `SIMULATED` / `MOCK (SIMULATED)` in GUI badges, KPIs, and saved session metadata. | **IMPL** |

---

## 8. Headless Backend Automation & MCP (`REQ-AUTO`)

| ID | Priority | Requirement | Status |
|---|---|---|---|
| `REQ-AUTO-001` | MUST | Provide a shared, Qt-free backend service (`automation/service.py`) reusing existing hardware, simulation, battery, and storage modules with zero `PySide6` imports. | **IMPL** |
| `REQ-AUTO-002` | MUST | Provide headless JSON CLI (`cli.py`) with strict stdout JSON, deterministic exit codes (`0`/`1`/`2`/`3`), `pretrigger_s` warmup discard, streaming CSV/`.npz`/summary export, and signal cancellation. | **IMPL** |
| `REQ-AUTO-003` | SHOULD | Provide stdlib-only `stdio` MCP server (`mcp_server.py`, JSON-RPC 2.0) exposing 9 `ppk2_*` tools with notification compliance, `300 s` safety caps, and clean EOF shutdown. | **IMPL** |
| `REQ-AUTO-004` | MUST | Preserve all safety interlocks in automation: real hardware default, explicit `power_on`, `mode="ampere"` + `power_on=True` rejection, strict voltage limits, exclusive COM lock, and DUT OFF in `finally`. | **IMPL** |
