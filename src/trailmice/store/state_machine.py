"""Allowed inquiry state transitions (SPEC §3.2)."""

from __future__ import annotations

from trailmice.domain import Outcome, State

ALLOWED: dict[State, set[State]] = {
    State.RECEIVED: {State.PROCESSING},
    # PROCESSING -> PROCESSING is a lease takeover after a crashed run.
    State.PROCESSING: {
        State.PROCESSING,
        State.PENDING_REVIEW,
        State.ESCALATED,
        State.CLOSED_SPAM,
        State.FAILED,
    },
    State.FAILED: {State.PROCESSING},
    State.PENDING_REVIEW: {State.APPROVED, State.REJECTED},
    State.APPROVED: {State.HANDED_OFF},
    State.ESCALATED: set(),
    State.CLOSED_SPAM: set(),
    State.REJECTED: set(),
    State.HANDED_OFF: set(),
}

OUTCOME_TO_STATE: dict[Outcome, State] = {
    Outcome.PROPOSAL: State.PENDING_REVIEW,
    Outcome.CLARIFY: State.PENDING_REVIEW,
    Outcome.DECLINE: State.PENDING_REVIEW,
    Outcome.ESCALATE: State.ESCALATED,
    Outcome.SPAM: State.CLOSED_SPAM,
}


class InvalidTransition(Exception):
    def __init__(self, current: State, target: State) -> None:
        super().__init__(f"cannot move inquiry from {current} to {target}")
        self.current = current
        self.target = target


def check_transition(current: State, target: State) -> None:
    if target not in ALLOWED[current]:
        raise InvalidTransition(current, target)
