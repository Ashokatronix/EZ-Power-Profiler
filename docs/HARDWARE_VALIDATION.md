# Physical Nordic PPK2 Hardware Validation Checklist

Use this checklist before connecting a production Device Under Test (DUT). Automated unit tests only validate software logic and `MockPPK2Controller`.

## 1. Wiring (Source Meter Mode)

1. Connect the PPK2 **DATA/POWER** micro-USB port to the host PC (use the DATA port, not USB power-only if using a single cable; verify enumeration).
2. Leave the DUT disconnected during the initial bench check.
3. Connect a calibrated Digital Multimeter (DMM) or oscilloscope across PPK2 `VOUT` and `GND`.

## 2. Safety Verification Steps

1. Launch the application in **real PPK2 mode** (uncheck Mock mode).
2. Click **Scan** and verify the PPK2 serial port is detected (`[PPK2]`).
3. Click **Connect**. Confirm:
   - Status badge changes from `DISCONNECTED` to `IDLE` / `READY`.
   - `DUT POWER: OFF` badge stays OFF automatically.
   - DMM reads ~0 V.
4. Set manual voltage to `3000 mV`, click **Apply Voltage**, and verify no command error occurs.
5. Explicitly click **Enable DUT Power**. Measure `VOUT` on the DMM and record the delta between commanded setpoint and actual terminal voltage.
6. Test **Emergency Power Off**: verify `VOUT` drops immediately and DUT power badge switches to `OFF`.
7. Test **Voltage Limit Enforcement**: attempt to apply `700 mV` and `5200 mV` (both must be rejected with an error). Test a voltage outside configured DUT limits (must also be rejected).
8. Test **Unexpected USB Disconnect**: unplug USB while running a mock-load test; confirm the application detects the loss, stops the simulation safely, logs the event, and transitions to `DISCONNECTED`/`ERROR`.
9. Test **Graceful Shutdown**: close the app while DUT power is ON; confirm `VOUT` turns OFF on exit.

## 3. Accuracy Notes

- Verify PPK2 command latency and output settling step response on an oscilloscope before considering any future closed-loop `V_terminal = V_OCV(SOC) - I * R_internal` model.
- Always distinguish commanded **voltage setpoint** from actual **measured DUT terminal voltage**.
