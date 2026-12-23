# Contributing to EZ Power Profiler

Thank you for helping improve **EZ Power Profiler (Coin Cell Battery Simulator)**!
Whether you are reporting a bug, sharing a real PPK2 capture, adding a verified battery discharge profile, or submitting code, contributions are welcome.

## Reporting Bugs & Issues

Found a problem? Please [open a Bug Report](https://github.com/Ashokatronix/EZ-Power-Profiler/issues/new?template=bug_report.md) and include:
- OS & Python version (e.g., Windows 11, Python 3.12)
- Hardware mode (`Mock --mock` or physical Nordic PPK2 + COM/tty port)
- Steps to reproduce, expected behavior, and actual behavior
- Screenshots and relevant lines from `data/logs/` (if available)

> **Safety tip:** Never share secrets, tokens, or sensitive DUT identifiers in logs or screenshots.

## Requesting Features

Have an idea for a new feature or UI improvement? [Open a Feature Request](https://github.com/Ashokatronix/EZ-Power-Profiler/issues/new?template=feature_request.md).

## Contributing Code

1. **Fork** the repository on GitHub and clone your fork:
   ```bash
   git clone https://github.com/<your-username>/EZ-Power-Profiler.git
   cd EZ-Power-Profiler
   ```
2. **Create a virtual environment and install dependencies:**
   - **Windows (PowerShell):**
     ```powershell
     python -m venv .venv
     Set-ExecutionPolicy -ExecutionPolicy Bypass -Scope Process
     .\.venv\Scripts\Activate.ps1
     python -m pip install --upgrade pip
     pip install -r requirements.txt pytest
     ```
   - **Linux / macOS:**
     ```bash
     python3 -m venv .venv
     source .venv/bin/activate
     python -m pip install --upgrade pip
     pip install -r requirements.txt pytest
     ```
3. **Create a branch** for your change:
   ```bash
   git checkout -b fix/short-description
   ```
4. **Make focused, well-scoped changes** and run the automated test suite / release gate:
   ```powershell
   # Windows single-command release gate (compileall + pytest + performance benchmark + hygiene)
   powershell -ExecutionPolicy Bypass -File .\scripts\run_release_gate.ps1
   ```
   ```bash
   # Linux / macOS
   QT_QPA_PLATFORM=offscreen pytest -v
   ```
   - All hardware-dependent tests should work cleanly in **Mock mode** (`QT_QPA_PLATFORM=offscreen`).
   - Keep `automation/`, `cli.py`, and `mcp_server.py` strictly free of `PySide6` / Qt imports and heavy external dependencies.
   - Do **not** auto-enable DUT power on startup or connect, and do **not** bypass voltage limit validation.
   - Do **not** fabricate manufacturer-specific battery discharge curves — see [docs/PROFILE_FORMAT.md](docs/PROFILE_FORMAT.md).
5. **Commit and push** your branch, then open a **Pull Request** describing:
   - What changed and why
   - How you tested it (Mock mode and/or physical PPK2 hardware)
   - Before/after screenshots for UI changes

## Contributing Battery Profiles

If you have measured or datasheet-sourced discharge curves, follow [docs/PROFILE_FORMAT.md](docs/PROFILE_FORMAT.md), include the source URL/conditions (temperature, load, cutoff), and mark unverified/estimated curves explicitly as illustrative.
