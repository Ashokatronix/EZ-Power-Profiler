"""Automated tests for the headless backend service and JSON CLI (cli.py)."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import numpy as np
import pytest

from automation import service
from automation.service import (
    AutomationError,
    DeviceBusyOrMissingError,
    ValidationAutomationError,
)
from hardware.mock_controller import MockPPK2Controller

ROOT = Path(__file__).resolve().parent.parent
CLI = ROOT / "cli.py"


def _run_cli(*args: str) -> tuple[int, dict, str]:
    proc = subprocess.run(
        [sys.executable, str(CLI), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert proc.stdout.strip(), f"Empty stdout (rc={proc.returncode}, stderr={proc.stderr})"
    data = json.loads(proc.stdout)
    return proc.returncode, data, proc.stderr


def test_automation_modules_never_import_pyside6():
    code = (
        "import sys, automation.service, cli, mcp_server; "
        "qt = [m for m in sys.modules if 'PySide6' in m or 'PyQt' in m]; "
        "assert not qt, f'Unexpected Qt imports: {qt}'"
    )
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), capture_output=True, text=True, timeout=15)
    assert proc.returncode == 0, proc.stderr


def test_cli_ports_status_and_profiles_list():
    rc, data, _ = _run_cli("ports", "--mock")
    assert rc == 0 and data["ok"] is True
    assert data["is_simulated"] is True
    assert len(data["ports"]) >= 1 and data["ports"][0]["is_ppk2"] is True

    rc, data, _ = _run_cli("status")
    assert rc == 0 and data["ok"] is True
    assert "app_version" in data and "settings" in data
    assert data["settings"]["default_manual_voltage_mv"] == 3300

    rc, data, _ = _run_cli("profiles", "list")
    assert rc == 0 and data["ok"] is True
    assert data["battery_count"] > 0 and data["profile_count"] > 0


def test_cli_invalid_arguments_emit_json_and_exit_2():
    rc, data, _ = _run_cli("nonexistent-command")
    assert rc == 2
    assert data["ok"] is False
    assert data["error"]["code"] == "invalid_arguments"

    rc, data, _ = _run_cli("capture", "--duration", "1.0")  # missing --port/--mock
    assert rc == 2
    assert data["ok"] is False
    assert data["error"]["code"] == "invalid_arguments"


def test_cli_voltage_check_valid_and_rejects_unsafe_without_clamping():
    rc, data, _ = _run_cli("voltage-check", "--mv", "3300")
    assert rc == 0 and data["ok"] is True and data["voltage_mv"] == 3300

    # Above default DUT max (3600 mV)
    rc, data, _ = _run_cli("voltage-check", "--mv", "4200")
    assert rc == 2 and data["ok"] is False
    assert data["error"]["code"] == "voltage_out_of_range"

    # Below PPK2 min (800 mV)
    rc, data, _ = _run_cli("voltage-check", "--mv", "500")
    assert rc == 2 and data["ok"] is False
    assert data["error"]["code"] == "voltage_out_of_range"

    # Capture with unsafe voltage exits 2 before connecting
    rc, data, _ = _run_cli("capture", "--mock", "--duration", "0.2", "--voltage-mv", "4500")
    assert rc == 2 and data["ok"] is False
    assert data["error"]["code"] == "voltage_out_of_range"


def test_cli_ampere_mode_keeps_power_off_and_rejects_power_on():
    # Reject invalid combination (--mode ampere + --power-on)
    rc, data, _ = _run_cli("capture", "--mock", "--duration", "0.2", "--mode", "ampere", "--power-on")
    assert rc == 2 and data["ok"] is False
    assert data["error"]["code"] == "invalid_power_mode_combination"

    # Allowed without --power-on and keeps power_on=False
    rc, data, _ = _run_cli("capture", "--mock", "--duration", "0.2", "--mode", "ampere", "--pretrigger-s", "0.0")
    assert rc == 0 and data["ok"] is True
    assert data["mode"] == "ampere" and data["power_on"] is False
    assert data["sample_count"] > 0


def test_cli_capture_mock_outputs_files_and_waveform(tmp_path: Path):
    csv_path = tmp_path / "cap.csv"
    sum_path = tmp_path / "summary.json"
    npz_path = tmp_path / "wave.npz"
    rc, data, _ = _run_cli(
        "capture",
        "--mock",
        "--duration", "0.25",
        "--voltage-mv", "3300",
        "--power-on",
        "--pretrigger-s", "0.1",
        "--battery", "Panasonic:CR2032",
        "--out-csv", str(csv_path),
        "--out-summary", str(sum_path),
        "--raw-npz", str(npz_path),
        "--waveform-points", "64",
    )
    assert rc == 0 and data["ok"] is True
    assert data["is_simulated"] is True
    assert data["power_on"] is True
    assert data["pretrigger_s"] == 0.1
    assert data["sample_count"] > 0
    assert data["sample_rate_hz"] > 0
    assert data["est_life_days"] is not None and data["est_life_days"] > 0
    assert "waveform" in data and len(data["waveform"]["t_s"]) <= 64
    assert csv_path.exists() and csv_path.stat().st_size > 20
    assert sum_path.exists() and json.loads(sum_path.read_text(encoding="utf-8"))["ok"] is True
    assert npz_path.exists()
    with np.load(npz_path) as archive:
        assert "t_s" in archive and "i_ua" in archive and "dig" in archive
        assert archive["i_ua"].size > 0


def test_capture_pretrigger_discard_and_exception_cleanup_turns_dut_off(monkeypatch):
    """pretrigger_s must discard warmup samples, and exceptions must always turn DUT OFF."""
    ctrl = MockPPK2Controller()
    dut_history: list[bool] = []
    orig_set_power = ctrl.set_dut_power

    def _tracked_power(enabled: bool) -> None:
        dut_history.append(bool(enabled))
        orig_set_power(enabled)

    monkeypatch.setattr(ctrl, "set_dut_power", _tracked_power)
    monkeypatch.setattr(service, "_create_controller", lambda mock: ctrl)

    res = service.run_capture(
        mock=True,
        duration_s=0.15,
        voltage_mv=3300,
        power_on=True,
        pretrigger_s=0.15,
    )
    assert res["ok"] is True
    assert dut_history[0] is True
    assert dut_history[-1] is False
    assert ctrl.get_status().dut_power_on is False
    assert ctrl.get_status().connected is False

    # Now verify fail-safe DUT OFF even when cancel_event fires during measurement
    cancel = threading.Event()
    dut_history.clear()
    orig_read = ctrl.read_measurements
    calls = 0

    def _cancel_on_second_read():
        nonlocal calls
        calls += 1
        if calls >= 2:
            cancel.set()
        return orig_read()

    monkeypatch.setattr(ctrl, "read_measurements", _cancel_on_second_read)
    with pytest.raises(AutomationError) as exc_info:
        service.run_capture(
            mock=True,
            duration_s=1.0,
            voltage_mv=3300,
            power_on=True,
            pretrigger_s=0.0,
            cancel_event=cancel,
        )
    assert exc_info.value.code == "cancelled"
    assert dut_history[-1] is False
    assert ctrl.get_status().dut_power_on is False
    assert ctrl.get_status().connected is False


def test_cli_missing_port_returns_exit_3():
    rc, data, _ = _run_cli("capture", "--port", "COM_DEFINITELY_NOT_REAL_99", "--duration", "0.1")
    assert rc == 3 and data["ok"] is False
    assert data["error"]["code"] == "device_busy_or_missing"


def test_cli_simulate_sessions_list_and_stats_slicing(tmp_path: Path, monkeypatch):
    sessions_dir = tmp_path / "sessions"
    rc, sim_data, _ = _run_cli(
        "simulate",
        "--mode", "time",
        "--battery", "Panasonic:CR2032",
        "--mock",
        "--duration", "1.0",
        "--max-duration", "0.6",
        "--power-on",
        "--out-dir", str(sessions_dir),
    )
    assert rc == 0 and sim_data["ok"] is True
    assert sim_data["stopped_at_max_duration"] is True
    assert Path(sim_data["csv_path"]).exists()

    # Point SessionStore at tmp sessions_dir to test list & sliced stats deterministically
    import storage.session_store as ss
    orig_init = ss.SessionStore.__init__

    def _patched_init(self, sdir=None):
        orig_init(self, sessions_dir=sdir or sessions_dir)

    monkeypatch.setattr(ss.SessionStore, "__init__", _patched_init)

    listed = service.list_sessions(limit=5)
    assert listed["ok"] is True and listed["returned_count"] == 1
    sid = listed["sessions"][0]["session_id"]

    full_stats = service.get_session_stats(sid)
    assert full_stats["ok"] is True and full_stats["row_count"] >= 1
    assert full_stats["avg_ua"] >= 0.0

    with pytest.raises(ValidationAutomationError) as exc_info:
        service.get_session_stats(sid, t_start_s=5.0, t_end_s=1.0)
    assert exc_info.value.code == "invalid_slice_bounds"


def test_cli_profiles_validate_accept_and_reject(tmp_path: Path):
    valid_csv = tmp_path / "valid_curve.csv"
    valid_csv.write_text("soc_percent,voltage_v\n100,3.0\n50,2.9\n0,2.0\n", encoding="utf-8")
    rc, data, _ = _run_cli("profiles", "validate", str(valid_csv))
    assert rc == 0 and data["ok"] is True and data["valid"] is True and data["point_count"] == 3

    bad_csv = tmp_path / "bad_curve.csv"
    bad_csv.write_text("soc_percent,voltage_v\n100,NaN\n50,2.9\n", encoding="utf-8")
    rc, data, _ = _run_cli("profiles", "validate", str(bad_csv))
    assert rc == 2 and data["ok"] is False and data["error"]["code"] == "invalid_profile"
