"""A tiny library with a deliberately breakable surface.

Used by the TestGuard demo: flip BROKEN to True to simulate a regression and watch
the engine report it against the recorded baseline.
"""

import time

BROKEN = False
SLOW = False


def add(a: float, b: float) -> float:
    return a + b


def subtract(a: float, b: float) -> float:
    # The regression: an off-by-one that only shows up against a green baseline.
    return a - b - 1 if BROKEN else a - b


def divide(a: float, b: float) -> float:
    if b == 0:
        raise ZeroDivisionError("cannot divide by zero")
    return a / b


def summarize(values: list[float]) -> dict[str, float]:
    if SLOW:
        time.sleep(0.4)  # the performance regression
    if not values:
        return {"count": 0, "total": 0.0, "mean": 0.0}
    total = sum(values)
    return {"count": len(values), "total": total, "mean": total / len(values)}
