"""Tests for explicit simulation state machine valid/invalid transitions."""

from __future__ import annotations

import pytest

from simulation.state_machine import (
    InvalidStateTransitionError,
    SimulationState,
    SimulationStateMachine,
)


def test_happy_path_lifecycle():
    fsm = SimulationStateMachine()
    assert fsm.state == SimulationState.DISCONNECTED
    assert not fsm.can_start

    fsm.transition(SimulationState.IDLE)
    fsm.transition(SimulationState.READY)
    assert fsm.can_start
    assert fsm.can_manual_control

    fsm.transition(SimulationState.RUNNING)
    assert not fsm.can_manual_control
    assert not fsm.can_change_battery
    assert fsm.can_pause

    fsm.transition(SimulationState.PAUSED)
    assert fsm.can_resume
    fsm.transition(SimulationState.RUNNING)
    fsm.transition(SimulationState.COMPLETED)
    assert fsm.can_manual_control


def test_invalid_transitions_rejected():
    fsm = SimulationStateMachine()
    with pytest.raises(InvalidStateTransitionError):
        fsm.transition(SimulationState.RUNNING)

    fsm.transition(SimulationState.IDLE)
    with pytest.raises(InvalidStateTransitionError):
        fsm.transition(SimulationState.PAUSED)
    with pytest.raises(InvalidStateTransitionError):
        fsm.transition(SimulationState.COMPLETED)
