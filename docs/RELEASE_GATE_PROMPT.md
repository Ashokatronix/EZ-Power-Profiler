# Release Quality Gate Prompt — EZ Power Profiler

Copy and paste the prompt below into any AI coding assistant (or use it as a manual QA checklist) before publishing a new release.

---

```text
Act as a Principal QA & Release Engineer for EZ Power Profiler (Python / PySide6 / PyQtGraph / Nordic PPK2).
Run a strict, automated Release Quality Gate against this repository before approving the release.
Do NOT skip any category, do NOT hide warnings, and report exact pass/fail evidence with file paths and metrics.

Execute ALL 7 test gates in order:

1. INTAKE / SMOKE TEST
   - Confirm Python syntax & bytecode compile cleanly across all packages (`compileall`).
   - Confirm every package imports without errors (`app_logging`, `battery`, `config`, `gui`, `hardware`, `simulation`, `storage`, `main`).
   - Confirm all release files exist (`README.md`, `LICENSE`, `CHANGELOG.md`, `CONTRIBUTING.md`, `requirements.txt`, `pyproject.toml`, `CoinCellSimulator.spec`, `.github/workflows/ci.yml`, `profiles/`).
   - Confirm `APP_VERSION` in `config/settings.py` matches `pyproject.toml`.
   - Confirm CLI `--help` exits cleanly with code 0.

2. SANITY CHECK
   - Cold launch (`python main.py` with no `--mock`) starts in REAL PPK2 mode even if `data/settings.json` has stale `"use_mock_mode": true`.
   - No mock checkbox or deprecated `Apply Voltage` button exists in production UI.
   - Single top-level window only; DUT power starts strictly OFF; manual logging starts strictly OFF.
   - Disconnected buttons (`Enable power output`, `▶ Start`, simulation `Start`) are disabled AND visibly styled with `:disabled`.

3. BLACK-BOX TESTING (user-visible inputs & outputs only)
   - Corrupt, empty, or invalid-type `settings.json` safely falls back to defaults without crashing.
   - Invalid battery CSV/JSON files (empty, malformed, NaN, duplicate X, out-of-range SOC/V) are rejected with clear errors.
   - Auto-apply manual voltage validates limits, shows inline error on unsafe voltage, and never silently clamps.
   - `Enable power output` toggle switch, `▶ Start` / `■ Stop` capture button, and `Alt+P` work independently of each other.
   - Simulation `Start` waits through the 1.0 s pre-trigger window before enabling DUT power; `Stop` / `Emergency Power Off` cancel it safely.
   - Dark/Light theme toggle, `Minimap`, `D:` digital strip, `Relative`/`Absolute`, `Lock Y`, `100ms`–`All` presets, `Screenshot` PNG export, and CSV/JSON export all succeed.

4. WHITE-BOX TESTING (internal algorithms, state & edge cases)
   - `PPK2Controller._decode_raw_numpy` matches `ppk2_api.get_samples()` to `1e-6` across unaligned byte splits, handles 0–3 byte partial frames, and handles range-4 transitions safely.
   - `PPK2Controller.read_measurements()` coalesces small `<4 KB` bursts (`<15 ms`) into ~10 ms batches at exact `100.0 kS/s` crystal rate and flushes small tails after `>= 15 ms`.
   - `_FloatArrayBuffer` and `_downsample_peak_envelope` handle empty arrays, odd lengths, `NaN`/`Inf` values, and emit `(min, max)` in true chronological order with non-decreasing timestamps.
   - `KpiCard.set_value()` caches value/color/subtitle and does NOT call `setStyleSheet()` on unchanged updates.
   - `_detect_plot_refresh_fps()` clamps invalid/extreme display rates (`0`, `15`, `59.94`, `120`, `999`) to `[30, 60]`.
   - `_plot_timer` stays non-`PreciseTimer` while single-shot `_dut_enable_timer` uses `PreciseTimer`.

5. GRAY-BOX TESTING (internal state + end-to-end UI interaction)
   - Time-Based & Capacity-Based simulation flows: Start -> pre-trigger -> auto DUT ON -> Pause -> Resume (monotonic time, no duplicate graph points) -> Stop (graph & stats frozen against idle noise) -> New Session (clean reset).
   - Corrupt/unclosed session directories recover or skip safely without crashing `SessionStore`.
   - Saved sessions reload cleanly into `TelemetryPlotsWidget.load_series()` with overview minimap, discharge curves, and `WIN` stats intact.
   - `Select` / Shift+Drag -> `Zoom` -> `Minimap` drag/click -> `Reset` preserves overall `WIN` stats, isolates `SEL` stats, auto-scales Y to visible window peak, pins floor at `0` when non-negative, and keeps mouse pan X-only.
   - Hardware mode switch (`Source Meter` <-> `Ampere Meter`) locks while simulation is active and keeps `dut_power_on` False in Ampere Mode.

6. REAL-TIME STRESS & RESPONSIVENESS
   - 50k+ dense `0.3 µA` noise samples in `1920x1080` `All` view: median `refresh(respect_pacing=True)` < 25 ms; `Enable power output`, `Stop`, and `Emergency Power Off` respond promptly (< 750 ms).
   - 200k-sample soak stream (`100 kS/s` equivalent with BLE bursts + digital logic): buffer stays bounded, zero backward timestamps, zero NaN stats, clean reset on `clear_live_data()`.
   - 50k-sample NumPy PPK2 decode completes in < 250 ms.

7. REGRESSION & RELEASE DECISION
   - Run the complete pytest suite (`pytest -v`) and require 100% pass (0 failed, 0 skipped due to bugs).
   - Verify `git status` has no unintended scratch/secret files and no stale mock defaults committed.
   - Summarize results in a PASS/FAIL table covering all 7 gates, list any remaining manual hardware checks (physical Nordic PPK2 bench verification per `docs/HARDWARE_VALIDATION.md`), and output a clear **GO / NO-GO** release recommendation.
```
