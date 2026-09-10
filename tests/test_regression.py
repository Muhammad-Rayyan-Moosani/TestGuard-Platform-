"""Regression-analysis tests -- the logic that decides what a developer is told."""

import pytest

from testguard.core.junit import TestCaseResult, TestStatus
from testguard.core.regression import (
    baseline_durations,
    classify_flakes,
    compare,
    stability_score,
)


def case(test_id, status=TestStatus.PASSED, duration_ms=100.0):
    return TestCaseResult(
        test_id=test_id,
        name=test_id.split("::")[-1],
        classname=test_id.split("::")[0],
        status=status,
        duration_ms=duration_ms,
    )


def test_new_failure_is_the_headline():
    baseline = [case("m::a"), case("m::b")]
    current = [case("m::a"), case("m::b", TestStatus.FAILED)]

    report = compare(baseline, current)

    assert [c.test_id for c in report.new_failures] == ["m::b"]
    assert report.is_regression


def test_already_failing_test_is_not_a_new_regression():
    baseline = [case("m::a", TestStatus.FAILED)]
    current = [case("m::a", TestStatus.FAILED)]

    report = compare(baseline, current)

    assert not report.new_failures
    assert [c.test_id for c in report.still_failing] == ["m::a"]
    assert not report.is_regression


def test_fixed_tests_are_reported():
    report = compare([case("m::a", TestStatus.FAILED)], [case("m::a")])
    assert [c.test_id for c in report.fixed] == ["m::a"]
    assert not report.is_regression


def test_errors_count_as_failures():
    report = compare([case("m::a")], [case("m::a", TestStatus.ERROR)])
    assert len(report.new_failures) == 1


def test_new_and_removed_tests_are_tracked():
    report = compare([case("m::a"), case("m::gone")], [case("m::a"), case("m::fresh")])

    assert [c.test_id for c in report.new_tests] == ["m::fresh"]
    assert report.removed_tests == ["m::gone"]
    assert not report.is_regression


def test_no_baseline_means_everything_is_new_and_nothing_regressed():
    report = compare(None, [case("m::a"), case("m::b", TestStatus.FAILED)])

    assert not report.had_baseline
    assert len(report.new_tests) == 2
    assert not report.is_regression
    assert "baseline" in report.summary()


def test_flaky_new_failures_do_not_fail_the_build():
    """A test that cannot make up its mind is a test problem, not a regression."""
    baseline = [case("m::a")]
    current = [case("m::a", TestStatus.FAILED)]

    report = compare(baseline, current, flaky=["m::a"])

    assert report.new_failures, "still reported to the developer"
    assert not report.is_regression, "but does not block"


def test_slowdown_beyond_threshold_is_a_perf_regression():
    baseline = [case("m::a", duration_ms=100)]
    current = [case("m::a", duration_ms=300)]

    report = compare(baseline, current)

    assert len(report.perf_regressions) == 1
    assert report.perf_regressions[0].factor == pytest.approx(3.0)
    assert report.is_regression


def test_small_absolute_slowdowns_are_ignored_as_noise():
    """A 2ms test going to 40ms adds 38ms -- below the reporting floor."""
    report = compare([case("m::a", duration_ms=2)], [case("m::a", duration_ms=40)])
    assert not report.perf_regressions


def test_a_fast_test_becoming_slow_is_still_caught():
    """The case a baseline-magnitude floor would wrongly discard."""
    report = compare([case("m::a", duration_ms=0.1)], [case("m::a", duration_ms=400)])

    assert len(report.perf_regressions) == 1
    assert report.is_regression


def test_a_slow_test_getting_marginally_slower_is_not_a_regression():
    report = compare([case("m::a", duration_ms=5000)], [case("m::a", duration_ms=5200)])
    assert not report.perf_regressions


def test_perf_is_only_measured_on_tests_that_passed_both_times():
    baseline = [case("m::a", duration_ms=100)]
    current = [case("m::a", TestStatus.FAILED, duration_ms=5000)]

    report = compare(baseline, current)

    assert not report.perf_regressions, "a failure is not a slowdown"
    assert report.new_failures


def test_baseline_durations_ignore_a_single_slow_outlier():
    """One noisy CI node must not raise the bar and mask real regressions."""
    history = [
        [case("m::a", duration_ms=d)] for d in (100, 100, 100, 100, 100, 100, 100, 100, 100, 900)
    ]
    expectations = baseline_durations(history)

    assert expectations["m::a"] == 100


def test_outlier_in_history_does_not_hide_a_real_slowdown():
    history = [[case("m::a", duration_ms=d)] for d in (100, 100, 100, 900)]

    report = compare(
        [case("m::a", duration_ms=100)],
        [case("m::a", duration_ms=400)],
        expected_durations=baseline_durations(history),
    )

    assert report.perf_regressions, "a 4x slowdown must still be reported"


def test_baseline_durations_ignore_failed_samples():
    history = [[case("m::a", TestStatus.FAILED, duration_ms=5)], [case("m::a", duration_ms=200)]]
    assert baseline_durations(history)["m::a"] == 200


def test_classify_flakes_finds_inconsistent_outcomes():
    attempts = [
        [case("m::a"), case("m::b", TestStatus.FAILED)],
        [case("m::a", TestStatus.FAILED), case("m::b", TestStatus.FAILED)],
    ]
    assert classify_flakes(attempts) == ["m::a"]


def test_single_attempt_cannot_prove_flakiness():
    assert classify_flakes([[case("m::a", TestStatus.FAILED)]]) == []


def test_skips_are_ignored_when_classifying_flakes():
    attempts = [[case("m::a", TestStatus.SKIPPED)], [case("m::a")]]
    assert classify_flakes(attempts) == []


def test_stability_score_reflects_pass_rate():
    history = [[case("m::a")], [case("m::a", TestStatus.FAILED)], [case("m::a")], [case("m::a")]]
    assert stability_score(history, "m::a") == 0.75
    assert stability_score(history, "m::unknown") == 1.0


def test_summary_is_human_readable():
    report = compare([case("m::a"), case("m::b", TestStatus.FAILED)],
                     [case("m::a", TestStatus.FAILED), case("m::b")])
    assert "1 new failure(s)" in report.summary()
    assert "1 fixed" in report.summary()
