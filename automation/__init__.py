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
from automation.test_session import (
    get_test_session_stats,
    get_test_session_status,
    mark_test_session,
    run_test_session,
    shutdown_all_active_test_sessions,
    start_test_session_async,
    stop_test_session,
)

__all__ = [
    "AutomationError",
    "DeviceBusyOrMissingError",
    "RuntimeAutomationError",
    "ValidationAutomationError",
    "check_voltage",
    "get_session_stats",
    "get_status",
    "get_test_session_stats",
    "get_test_session_status",
    "list_ports",
    "list_profiles",
    "list_sessions",
    "mark_test_session",
    "run_capture",
    "run_simulation",
    "run_test_session",
    "shutdown_all_active_test_sessions",
    "start_test_session_async",
    "stop_test_session",
    "validate_profile",
]
