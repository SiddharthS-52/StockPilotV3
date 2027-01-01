"""The approval workflow's state machine (plan step 3.2). Pure: which state an item may move to, and who may move it.

    draft --submit--> pending_approval --approve--> approved --execute--> executed
      ^                   |   |                        |  ^
      +-----withdraw------+   +--reject--> rejected    +--fail--> failed --retry--> approved
    draft / pending_approval / failed --cancel--> cancelled

`executed`, `rejected` and `cancelled` are final. Approving and executing are separate steps so that a failed execution can be seen,
explained and retried without asking for a second approval; the database refuses any move not in this table as well.
"""
from __future__ import annotations

from enum import Enum


class State(str, Enum):
    DRAFT = "draft"
    PENDING = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTED = "executed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class InvalidTransition(ValueError):
    pass


TRANSITIONS: dict[str, tuple[frozenset[State], State]] = {
    "submit": (frozenset({State.DRAFT}), State.PENDING),
    "withdraw": (frozenset({State.PENDING}), State.DRAFT),
    "approve": (frozenset({State.PENDING}), State.APPROVED),
    "reject": (frozenset({State.PENDING}), State.REJECTED),
    "execute": (frozenset({State.APPROVED}), State.EXECUTED),
    "fail": (frozenset({State.APPROVED}), State.FAILED),
    "retry": (frozenset({State.FAILED}), State.APPROVED),
    "cancel": (frozenset({State.DRAFT, State.PENDING, State.FAILED}), State.CANCELLED),
}
FINAL = frozenset({State.EXECUTED, State.REJECTED, State.CANCELLED})
EDITABLE = frozenset({State.DRAFT})
ALLOWED_PAIRS = sorted((src.value, dest.value) for sources, dest in TRANSITIONS.values() for src in sources)


def next_state(current: State | str, action: str) -> State:
    """The state after `action`, or InvalidTransition saying why not."""
    state = State(current)
    if action not in TRANSITIONS:
        raise InvalidTransition(f"unknown action {action!r}")
    sources, dest = TRANSITIONS[action]
    if state not in sources:
        raise InvalidTransition(f"cannot {action} an item that is {state.value}" + (" (it is final)" if state in FINAL else ""))
    return dest
