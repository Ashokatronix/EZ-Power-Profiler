"""Explicit state machine for simulation and hardware lifecycle."""

from __future__ import annotations

from enum import Enum


class SimulationState(str, Enum):
    """Explicit operational states required by the application."""

    DISCONNECTED = "DISCONNECTED"
    IDLE = "IDLE"
    READY = "READY"
    RUNNING = "RUNNING"
    PAUSED = "PAUSED"
    COMPLETED = "COMPLETED"
    STOPPED = "STOPPED"
    ERROR = "ERROR"


# Valid state transitions
VALID_TRANSITIONS: dict[SimulationState, frozenset[SimulationState]] = {
    SimulationState.DISCONNECTED: frozenset({
        SimulationState.IDLE,
        SimulationState.ERROR,
        SimulationState.DISCONNECTED,
    }),
    SimulationState.IDLE: frozenset({
        SimulationState.READY,
        SimulationState.DISCONNECTED,
        SimulationState.ERROR,
        SimulationState.IDLE,
    }),
    SimulationState.READY: frozenset({
        SimulationState.RUNNING,
        SimulationState.IDLE,
        SimulationState.DISCONNECTED,
        SimulationState.ERROR,
        SimulationState.READY,
    }),
    SimulationState.RUNNING: frozenset({
        SimulationState.PAUSED,
        SimulationState.STOPPED,
        SimulationState.COMPLETED,
        SimulationState.ERROR,
        SimulationState.DISCONNECTED,
    }),
    SimulationState.PAUSED: frozenset({
        SimulationState.RUNNING,
        SimulationState.STOPPED,
        SimulationState.ERROR,
        SimulationState.DISCONNECTED,
    }),
    SimulationState.COMPLETED: frozenset({
        SimulationState.READY,
        SimulationState.IDLE,
        SimulationState.RUNNING,
        SimulationState.STOPPED,
        SimulationState.DISCONNECTED,
        SimulationState.ERROR,
    }),
    SimulationState.STOPPED: frozenset({
        SimulationState.READY,
        SimulationState.IDLE,
        SimulationState.RUNNING,
        SimulationState.DISCONNECTED,
        SimulationState.ERROR,
    }),
    SimulationState.ERROR: frozenset({
        SimulationState.IDLE,
        SimulationState.READY,
        SimulationState.STOPPED,
        SimulationState.DISCONNECTED,
        SimulationState.ERROR,
    }),
}


class InvalidStateTransitionError(RuntimeError):
    """Raised when attempting an illegal simulation state transition."""


class SimulationStateMachine:
    """Thread-safe-by-caller explicit state machine guarding all operations."""

    def __init__(self, initial: SimulationState = SimulationState.DISCONNECTED) -> None:
        self._state = initial

    @property
    def state(self) -> SimulationState:
        return self._state

    def can_transition(self, target: SimulationState) -> bool:
        return target in VALID_TRANSITIONS[self._state]

    def transition(self, target: SimulationState) -> SimulationState:
        if not self.can_transition(target):
            raise InvalidStateTransitionError(
                f"Invalid state transition: {self._state.value} -> {target.value}"
            )
        self._state = target
        return self._state

    @property
    def is_connected(self) -> bool:
        return self._state != SimulationState.DISCONNECTED

    @property
    def is_active(self) -> bool:
        """True when a simulation is running or paused (profile/battery locked)."""
        return self._state in (SimulationState.RUNNING, SimulationState.PAUSED)

    @property
    def can_start(self) -> bool:
        return self._state in (
            SimulationState.READY,
            SimulationState.STOPPED,
            SimulationState.COMPLETED,
        )

    @property
    def can_pause(self) -> bool:
        return self._state == SimulationState.RUNNING

    @property
    def can_resume(self) -> bool:
        return self._state == SimulationState.PAUSED

    @property
    def can_stop(self) -> bool:
        return self._state in (SimulationState.RUNNING, SimulationState.PAUSED)

    @property
    def can_restart(self) -> bool:
        return self._state in (
            SimulationState.RUNNING,
            SimulationState.PAUSED,
            SimulationState.STOPPED,
            SimulationState.COMPLETED,
            SimulationState.READY,
        )

    @property
    def can_manual_control(self) -> bool:
        """Manual voltage updates are disallowed while automatic simulation is active."""
        return self._state in (
            SimulationState.IDLE,
            SimulationState.READY,
            SimulationState.STOPPED,
            SimulationState.COMPLETED,
        )

    @property
    def can_change_battery(self) -> bool:
        return self._state not in (SimulationState.RUNNING, SimulationState.PAUSED)
