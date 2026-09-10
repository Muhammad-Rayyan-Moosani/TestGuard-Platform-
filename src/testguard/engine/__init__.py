"""Run orchestration: spec in, normalized results out."""

from .events import EventKind, EventSink, RunEvent
from .executor import RunOutcome, SuiteOutcome, execute_run

__all__ = [
    "EventKind",
    "EventSink",
    "RunEvent",
    "RunOutcome",
    "SuiteOutcome",
    "execute_run",
]
