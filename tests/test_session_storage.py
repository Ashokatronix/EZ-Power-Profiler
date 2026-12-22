"""Tests for session logging fields, unique IDs, CSV/JSON export, and reopening saved sessions."""

from __future__ import annotations

import json
from pathlib import Path

from storage.session_logger import LOG_COLUMNS, SessionLogger, SessionMetadata
from storage.session_store import SessionStore


def test_session_logger_writes_all_required_fields_and_reopens(tmp_path: Path):
    logger = SessionLogger(sessions_dir=tmp_path, logging_interval_ms=100)
    meta = SessionMetadata(
        session_id="",
        created_at_utc="",
        manufacturer="Energizer",
        battery_model="CR2032",
        profile_id="generic_cr2032_illustrative_soc",
        profile_name="Generic CR2032 Illustrative (SOC)",
        simulation_mode="Time-Based Discharge",
        configured_duration_s=1800.0,
        initial_soc_percent=100.0,
        effective_capacity_mah=235.0,
        nominal_capacity_mah=235.0,
        cutoff_voltage_v=2.0,
        voltage_update_interval_ms=500,
        logging_interval_ms=100,
        is_mock_hardware=True,
    )
    session_dir = logger.start_session(meta)
    assert logger.session_id.startswith("sim_")

    wrote_1 = logger.log_row(
        elapsed_simulation_s=0.0,
        wall_clock_s=0.0,
        soc_percent=100.0,
        voltage_setpoint_mv=3000,
        measured_current_ua=15.0,
        consumed_capacity_mah=0.0,
        dut_power_on=True,
        simulation_state="RUNNING",
        event="Start",
        monotonic_now=1.0,
    )
    assert wrote_1 is True

    # Respects interval throttling when no event/force
    wrote_throttled = logger.log_row(
        elapsed_simulation_s=0.01,
        wall_clock_s=0.01,
        soc_percent=99.9,
        voltage_setpoint_mv=3000,
        measured_current_ua=16.0,
        consumed_capacity_mah=0.0001,
        dut_power_on=True,
        simulation_state="RUNNING",
        monotonic_now=1.01,
    )
    assert wrote_throttled is False

    wrote_2 = logger.log_row(
        elapsed_simulation_s=1.0,
        wall_clock_s=1.0,
        soc_percent=99.5,
        voltage_setpoint_mv=2990,
        measured_current_ua=25.0,
        consumed_capacity_mah=0.0005,
        dut_power_on=True,
        simulation_state="RUNNING",
        monotonic_now=2.0,
    )
    assert wrote_2 is True

    # Export CSV and JSON
    out_csv = tmp_path / "export.csv"
    out_json = tmp_path / "export.json"
    logger.export_csv(out_csv)
    logger.export_json(out_json)
    logger.close("COMPLETED")

    # Verify JSON structure and CSV columns
    bundle = json.loads(out_json.read_text(encoding="utf-8"))
    assert bundle["metadata"]["session_id"] == logger.session_id
    assert len(bundle["measurements"]) == 2
    assert list(bundle["measurements"][0].keys()) == list(LOG_COLUMNS)

    # Reopen via SessionStore
    store = SessionStore(sessions_dir=tmp_path)
    sessions = store.list_sessions()
    assert len(sessions) == 1
    assert sessions[0].session_dir == session_dir
    df = sessions[0].load_dataframe()
    assert len(df) == 2
    assert sessions[0].metadata.final_state == "COMPLETED"
    assert sessions[0].metadata.peak_current_ua == 25.0
