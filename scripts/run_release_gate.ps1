<#
.SYNOPSIS
    Runs the complete automated EZ Power Profiler Release Quality Gate in a single command.
.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\run_release_gate.ps1
#>

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root

$python = Join-Path $root ".venv\Scripts\python.exe"
if (-not (Test-Path $python)) {
    $python = "python"
}

Write-Host "`n=== [1/4] Bytecode & Syntax Check (Intake) ===" -ForegroundColor Cyan
& $python -m compileall -q main.py cli.py mcp_server.py app_logging automation battery config gui hardware simulation storage tests
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
Write-Host "compileall: PASS" -ForegroundColor Green

Write-Host "`n=== [2/4] Full Automated Test Suite (82 tests, all warnings visible) ===" -ForegroundColor Cyan
$env:QT_QPA_PLATFORM = "offscreen"
& $python -m pytest -v -W default
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "`n=== [3/4] Real-Time Performance Benchmark (Gate 6) ===" -ForegroundColor Cyan
$benchCode = @'
import time, numpy as np
from PySide6.QtWidgets import QApplication
from ppk2_api.ppk2_api import PPK2_API
from hardware.ppk2_controller import PPK2Controller
from gui.plots import TelemetryPlotsWidget
from gui.theme import get_palette

app = QApplication([])
fake = object.__new__(PPK2_API)
fake.ser = None
fake.modifiers = {
    "R": {"0": 1031.64, "1": 101.65, "2": 10.15, "3": 0.94, "4": 0.043},
    "GS": {str(i): 1.0 for i in range(5)},
    "GI": {str(i): 1.0 for i in range(5)},
    "O": {str(i): 0.0 for i in range(5)},
    "S": {str(i): 0.0 for i in range(5)},
    "I": {str(i): 0.0 for i in range(5)},
    "UG": {str(i): 1.0 for i in range(5)},
}
fake.adc_mult = 1.8 / 163840.0
fake.current_vdd = 3000
fake.spike_filter_alpha = 0.18
fake.spike_filter_alpha5 = 0.06
fake.spike_filter_samples = 3

words = np.full(50000, (1500 & 0x3FFF) | (1 << 14) | (1 << 24), dtype="<u4")
words[20000:20800] = (2000 & 0x3FFF) | (2 << 14) | (2 << 24)
raw = words.tobytes()

c = PPK2Controller()
c._ppk2 = fake
c._voltage_mv = 3000
t0 = time.perf_counter()
c._decode_raw_numpy(raw)
decode_ms = (time.perf_counter() - t0) * 1000.0

p = TelemetryPlotsWidget(get_palette("dark"))
p.resize(1920, 1080)
p.show()
p.set_time_window(None)
rng = np.random.default_rng(7)
rt = []
for idx in range(50):
    noise = np.maximum(-0.15, rng.normal(0.3, 0.2, size=1000))
    p.append_batch(idx * 0.01 + 0.01, 3.3, noise, float(np.mean(noise)), float(np.max(noise)), 100.0, 0.0, np.zeros(1000, dtype=np.uint8), 0.01, idx * 0.01)
    t1 = time.perf_counter()
    p.refresh(respect_pacing=True)
    rt.append((time.perf_counter() - t1) * 1000.0)
p.close()

med_ms = float(np.median(rt))
p95_ms = float(np.percentile(rt, 95))
max_ms = float(np.max(rt))
print(f"50k PPK2 NumPy decode : {decode_ms:.2f} ms (budget < 250 ms)")
print(f"1080p noise refresh   : median {med_ms:.2f} ms | p95 {p95_ms:.2f} ms | max {max_ms:.2f} ms (budget < 25 ms)")
assert decode_ms < 250.0, f"Decode too slow: {decode_ms:.2f} ms"
assert med_ms < 25.0, f"Refresh too slow: {med_ms:.2f} ms"
'@
$benchCode | & $python -
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

Write-Host "`n=== [4/4] Hygiene, Secrets & Placeholder Scan ===" -ForegroundColor Cyan
git status -s
$hits = git grep -n -E "YOUR_BMC_USERNAME|API_KEY|SECRET|PASSWORD|TOKEN" -- ":!tests/*" ":!docs/RELEASE_GATE_PROMPT.md" ":!scripts/run_release_gate.ps1" 2>$null
if ($hits) {
    Write-Host "Placeholders/keywords found (review before tagging):" -ForegroundColor Yellow
    $hits | ForEach-Object { Write-Host "  $_" -ForegroundColor Yellow }
} else {
    Write-Host "No placeholders or secret keywords found." -ForegroundColor Green
}

Write-Host "`nRELEASE GATE: PASS (complete physical PPK2 bench check per docs/HARDWARE_VALIDATION.md before tagging)" -ForegroundColor Green
