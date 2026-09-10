"""Regression analysis: turning two runs into a list of things worth acting on.

A raw pass/fail count is not actionable. What a developer needs to know is what
*changed*: which tests broke that used to pass, which got fixed, which are simply
unreliable, and which quietly got slower. That diff is computed here, as pure
functions over parsed results so it can be unit tested without Docker.
"""

from __future__ import annotations

import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from .junit import TestCaseResult, TestStatus

#: A slowdown must add at least this much wall-clock time before it is reported.
#:
#: This is an *absolute delta*, deliberately, rather than a floor on how slow the
#: test used to be. Gating on baseline magnitude looks equivalent and is not: it
#: silently exempts exactly the worst regressions, where a fast test becomes a slow
#: one. A test going from 0.1ms to 400ms is a 4000x blowup that a baseline-magnitude
#: floor would discard as "too fast to measure".
DEFAULT_MIN_DELTA_MS = 50.0
#: How much slower than baseline counts as a regression.
DEFAULT_SLOWDOWN_FACTOR = 1.5


@dataclass(frozen=True)
class PerfRegression:
    test_id: str
    baseline_ms: float
    current_ms: float

    @property
    def factor(self) -> float:
        return self.current_ms / self.baseline_ms if self.baseline_ms else float("inf")

    @property
    def delta_ms(self) -> float:
        return self.current_ms - self.baseline_ms


@dataclass
class RegressionReport:
    """The actionable diff between a baseline run and the current one."""

    new_failures: list[TestCaseResult] = field(default_factory=list)
    fixed: list[TestCaseResult] = field(default_factory=list)
    still_failing: list[TestCaseResult] = field(default_factory=list)
    new_tests: list[TestCaseResult] = field(default_factory=list)
    removed_tests: list[str] = field(default_factory=list)
    perf_regressions: list[PerfRegression] = field(default_factory=list)
    flaky: list[str] = field(default_factory=list)
    had_baseline: bool = True

    @property
    def is_regression(self) -> bool:
        """Whether this run should be treated as a regression.

        Flaky tests are excluded deliberately: a test that cannot make up its mind
        is a problem with the test, not evidence that this change broke anything.
        Blocking on flakes trains people to ignore the tool.
        """
        flaky = set(self.flaky)
        return any(c.test_id not in flaky for c in self.new_failures) or bool(
            self.perf_regressions
        )

    def summary(self) -> str:
        if not self.had_baseline:
            return "no baseline yet -- this run becomes the baseline"
        parts: list[str] = []
        if self.new_failures:
            parts.append(f"{len(self.new_failures)} new failure(s)")
        if self.fixed:
            parts.append(f"{len(self.fixed)} fixed")
        if self.perf_regressions:
            parts.append(f"{len(self.perf_regressions)} slower")
        if self.flaky:
            parts.append(f"{len(self.flaky)} flaky")
        if self.new_tests:
            parts.append(f"{len(self.new_tests)} new test(s)")
        return ", ".join(parts) if parts else "no change from baseline"


def _by_id(cases: Iterable[TestCaseResult]) -> dict[str, TestCaseResult]:
    return {c.test_id: c for c in cases}


def baseline_durations(
    history: Sequence[Sequence[TestCaseResult]],
) -> dict[str, float]:
    """Build per-test duration expectations from a window of previous runs.

    Uses the **median**, not a mean and not a high percentile. Both alternatives
    are actively harmful here:

    * A mean lets one pathologically slow sample drag the expectation up.
    * A high percentile is worse still at realistic window sizes -- p95 of ten
      samples *is* the slowest sample, so a single noisy CI node would raise the
      bar permanently and mask the very regressions this is meant to catch.

    The median ignores outliers in both directions; tolerance for ordinary jitter
    comes from ``slowdown_factor`` in :func:`compare`, where it is explicit.
    """
    collected: dict[str, list[float]] = {}
    for run in history:
        for case in run:
            if case.status is TestStatus.PASSED:
                collected.setdefault(case.test_id, []).append(case.duration_ms)

    return {
        test_id: statistics.median(samples)
        for test_id, samples in collected.items()
        if samples
    }


def compare(
    baseline: Sequence[TestCaseResult] | None,
    current: Sequence[TestCaseResult],
    *,
    expected_durations: Mapping[str, float] | None = None,
    flaky: Iterable[str] = (),
    slowdown_factor: float = DEFAULT_SLOWDOWN_FACTOR,
    min_delta_ms: float = DEFAULT_MIN_DELTA_MS,
) -> RegressionReport:
    """Diff *current* against *baseline* and report what changed."""
    report = RegressionReport(flaky=sorted(set(flaky)), had_baseline=baseline is not None)

    if baseline is None:
        report.new_tests = list(current)
        return report

    old = _by_id(baseline)
    new = _by_id(current)

    for test_id, case in new.items():
        previous = old.get(test_id)
        if previous is None:
            report.new_tests.append(case)
            continue
        if case.status.is_failure and not previous.status.is_failure:
            report.new_failures.append(case)
        elif not case.status.is_failure and previous.status.is_failure:
            report.fixed.append(case)
        elif case.status.is_failure and previous.status.is_failure:
            report.still_failing.append(case)

    report.removed_tests = sorted(set(old) - set(new))

    # Performance is only meaningful for tests that passed on both sides -- a test
    # that failed fast is not "faster", and one that timed out is not "slower".
    expectations = dict(expected_durations or {})
    if not expectations:
        expectations = {c.test_id: c.duration_ms for c in baseline if c.status is TestStatus.PASSED}

    for test_id, case in new.items():
        if case.status is not TestStatus.PASSED:
            continue
        expected = expectations.get(test_id)
        if expected is None:
            continue
        # Both gates must trip: proportionally slower *and* slower by an amount a
        # human would notice. The ratio alone flags jitter on microsecond tests;
        # the delta alone flags slow tests that merely got slightly slower.
        if (
            case.duration_ms > expected * slowdown_factor
            and case.duration_ms - expected >= min_delta_ms
        ):
            report.perf_regressions.append(
                PerfRegression(test_id=test_id, baseline_ms=expected, current_ms=case.duration_ms)
            )

    report.perf_regressions.sort(key=lambda p: p.factor, reverse=True)
    return report


def classify_flakes(attempts: Sequence[Sequence[TestCaseResult]]) -> list[str]:
    """Identify tests that produced inconsistent outcomes across repeated attempts.

    TestGuard reruns failures rather than trusting a single red result; a test that
    both passed and failed within one run is flaky by definition and gets
    quarantined instead of failing the build.
    """
    if len(attempts) < 2:
        return []

    outcomes: dict[str, set[bool]] = {}
    for attempt in attempts:
        for case in attempt:
            if case.status is TestStatus.SKIPPED:
                continue
            outcomes.setdefault(case.test_id, set()).add(case.status.is_failure)

    return sorted(test_id for test_id, seen in outcomes.items() if len(seen) > 1)


def stability_score(history: Sequence[Sequence[TestCaseResult]], test_id: str) -> float:
    """Fraction of recent runs in which *test_id* passed, ignoring skips.

    Surfaced in the dashboard so a chronically unreliable test is visible before
    someone wastes an afternoon on it.
    """
    seen = [
        case
        for run in history
        for case in run
        if case.test_id == test_id and case.status is not TestStatus.SKIPPED
    ]
    if not seen:
        return 1.0
    return round(statistics.fmean(0.0 if c.status.is_failure else 1.0 for c in seen), 4)
