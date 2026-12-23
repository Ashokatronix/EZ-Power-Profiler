# Physical Nordic PPK2 Hardware Validation Checklist

Use this checklist before connecting a production Device Under Test (DUT). Automated unit tests only validate software logic and `MockPPK2Controller`.

## 1. Wiring (Source Meter Mode)

1. Connect the PPK2 **DATA/POWER** micro-USB port to the host PC (use the DATA port, not USB power-only if using a single cable; verify enumeration).
2. Leave the DUT disconnected during the initial bench check.
3. Connect a calibrated Digital Multimeter (DMM) or oscilloscope across PPK2 `VOUT` and `GND`.

## 2. GUI Safety Verification Steps

1. Launch the application in **real PPK2 mode**: `.\.venv\Scripts\python.exe main.py` (no `--mock` flag; there is no mock checkbox in the UI).
2. Click **Scan** and verify the PPK2 serial port is detected (e.g., `COM10 [PPK2]`).
3. Click **Connect**. Confirm:
   - Status badge changes from `DISCONNECTED` to `READY` / `CONNECTED`.
   - `DUT POWER: OFF` badge stays OFF automatically and `CURRENT` reads `Live (DUT OFF)`.
   - DMM reads ~0 V.
4. Confirm manual voltage defaults to `3300 mV` (auto-applied while connected) and no command error appears in the PPK2 Command Log.
5. Flip the **Enable power output** slider switch ON (or press `Alt+P`). Measure `VOUT` on the DMM and record the delta between commanded setpoint and actual terminal voltage.
6. Test **Start / Stop** live graph recording: confirm the waveform updates smoothly at ~60 FPS, `WIN` / `SEL` stats update cleanly, and clicking **Stop** freezes the waveform and logs `STOP_MEASURING` cleanly.
7. Test **Emergency Power Off**: verify `VOUT` drops immediately and DUT power badge switches to `OFF`.
8. Test **Voltage Limit Enforcement**: attempt to set `700 mV`, `5200 mV`, or a voltage outside configured DUT limits (default `1800–3600 mV`). Each must show an inline validation error and never silently clamp.
9. Test **Unexpected USB Disconnect**: unplug USB during an active run; confirm the application detects the loss, stops the simulation safely, logs the event, and transitions to `DISCONNECTED`/`ERROR`.
10. Test **Graceful Shutdown**: close the app while DUT power is ON; confirm `VOUT` turns OFF on exit.

## 3. Headless CLI & MCP Verification (Close GUI First)

```powershell
.\.venv\Scripts\python.exe cli.py ports --pretty
.\.venv\Scripts\python.exe cli.py capture --port COM10 --duration 1.0 --voltage-mv 3300 --pretrigger-s 0.2 --pretty
.\.venv\Scripts\python.exe cli.py capture --port COM10 --duration 2.0 --voltage-mv 3300 --power-on --pretrigger-s 0.5 --battery Panasonic:CR2032 --pretty
.\.venv\Scripts\python.exe cli.py voltage-check --mv 4200
.\.venv\Scripts\python.exe cli.py capture --port COM10 --duration 0.5 --mode ampere --power-on
```

### Recorded Live `COM10` Check (`ppk2-api 0.9.2`, 2026-12-23)

- `cli.py ports`: Detected `COM10 — nRF Connect USB CDC ACM (COM10) [PPK2]`.
- `cli.py capture` (`1.0 s`, DUT OFF, `3300 mV`): `110,592` samples @ `100.0 kS/s`, `avg = 0.12 µA`, clean disconnect.
- `cli.py capture` (`2.0 s`, DUT ON, `3300 mV`, `0.5 s` warmup): `211,456` samples @ `100.0 kS/s`, `avg = 1,656.14 µA`, `est_life = 5.66 days` (CR2032).
- `cli.py capture` follow-up (`0.5 s`, DUT OFF): `39,936` samples @ `100.0 kS/s`, `avg = -0.27 µA` (confirmed DUT returned OFF & port released).
- `mcp_server.py` `ppk2_capture` (`1.0 s`, DUT ON, `3300 mV`, `0.3 s` warmup, `max_waveform_points = 16`): `isError: false`, `117,248` samples @ `100.0 kS/s`, `avg = 1,606.66 µA`, clean EOF exit `0`.
- `cli.py capture` (`60.0 s`, `Panasonic:CR2032`, `3300 mV`, DUT ON, `1.0 s` warmup): `6,001,152` samples @ `100.0 kS/s`, `avg = 1,356.44 µA`, exact `p95 = 4,885.72 µA`, `max = 598,080.16 µA` (`7 ms` burst @ `16.13 s`), `est_life = 6.91 days`.
- Safety checks (`--mv 4200`, `--mode ampere --power-on`): both rejected with exit code `2` before opening `COM10`.

## 4. Accuracy Notes

- Verify PPK2 command latency and output settling step response on an oscilloscope before considering any future closed-loop `V_terminal = V_OCV(SOC) - I * R_internal` model.
- Always distinguish commanded **voltage setpoint** from actual **measured DUT terminal voltage**.
- When running real PPK2 captures via CLI/MCP, prefer `pretrigger_s >= 0.5–1.0 s` so initial USB CDC buffer drain / inrush settles before the measurement window starts.
