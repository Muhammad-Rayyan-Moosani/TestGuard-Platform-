"""Events emitted while a run is in progress.

The executor knows nothing about who is listening. The CLI prints these; the
Celery worker will publish the identical stream to Redis for the dashboard's
WebSocket. One event type, two transports.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any


class EventKind(StrEnum):
    RUN_STARTED = "run_started"
    SUITE_STARTED = "suite_started"
    PHASE_STARTED = "phase_started"
    LOG = "log"
    SUITE_FINISHED = "suite_finished"
    RUN_FINISHED = "run_finished"
    WARNING = "warning"


@dataclass(frozen=True)
class RunEvent:
    kind: EventKind
    run_id: str
    message: str = ""
    suite: str | None = None
    stream: str | None = None
    data: dict[str, Any] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    def as_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind.value,
            "run_id": self.run_id,
            "message": self.message,
            "suite": self.suite,
            "stream": self.stream,
            "data": self.data,
            "timestamp": self.timestamp,
        }


EventSink = Callable[[RunEvent], None]


def noop_sink(event: RunEvent) -> None:
    """Default sink: discard everything."""
