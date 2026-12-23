"""Headless, Qt-free backend automation package for EZ Power Profiler."""

from automation.service import (
    AutomationError,
    DeviceBusyOrMissingError,
    RuntimeAutomationError,
    ValidationAutomationError,
    check_voltage,
    get_session_stats,
    get_status,
    list_ports,
    list_profiles,
    list_sessions,
    run_capture,
    run_simulation,
    validate_profile,
)

__all__ = [
    "AutomationError",
    "DeviceBusyOrMissingError",
    "RuntimeAutomationError",
    "ValidationAutomationError",
    "check_voltage",
    "get_session_stats",
    "get_status",
    "list_ports",
    "list_profiles",
    "list_sessions",
    "run_capture",
    "run_simulation",
    "validate_profile",
]
