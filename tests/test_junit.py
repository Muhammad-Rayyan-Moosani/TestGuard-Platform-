"""Parser tests. These are the frameworks' real output shapes, not idealized ones."""

from pathlib import Path

from testguard.core.junit import TestStatus, parse_junit_xml, parse_results_dir

PYTEST_XML = """<?xml version="1.0" encoding="utf-8"?>
<testsuites>
  <testsuite name="pytest" errors="1" failures="1" skipped="1" tests="4" time="1.234">
    <testcase classname="tests.test_calc" name="test_add" time="0.001"/>
    <testcase classname="tests.test_calc" name="test_sub" time="0.002"
              file="tests/test_calc.py" line="12">
      <failure message="assert 5 == 6">E  assert 5 == 6</failure>
    </testcase>
    <testcase classname="tests.test_calc" name="test_boom" time="0.5">
      <error message="ZeroDivisionError">Traceback...</error>
    </testcase>
    <testcase classname="tests.test_calc" name="test_todo" time="0">
      <skipped type="pytest.skip" message="not ready"/>
    </testcase>
  </testsuite>
</testsuites>
"""

JEST_XML = """<?xml version="1.0"?>
<testsuite name="cart" tests="2" failures="1" time="2.5">
  <testcase classname="cart adds items" name="adds an item" time="1.0"/>
  <testcase classname="cart adds items" name="rejects a negative qty" time="1.5">
    <failure>Expected 0 to be -1</failure>
  </testcase>
</testsuite>
"""


def test_parses_pytest_output():
    cases = parse_junit_xml(PYTEST_XML)
    assert len(cases) == 4
    by_name = {c.name: c for c in cases}

    assert by_name["test_add"].status is TestStatus.PASSED
    assert by_name["test_add"].duration_ms == 1.0
    assert by_name["test_sub"].status is TestStatus.FAILED
    assert by_name["test_sub"].message == "assert 5 == 6"
    assert by_name["test_sub"].file == "tests/test_calc.py"
    assert by_name["test_sub"].line == 12
    assert by_name["test_boom"].status is TestStatus.ERROR
    assert by_name["test_todo"].status is TestStatus.SKIPPED


def test_test_id_is_stable_and_qualified():
    cases = parse_junit_xml(PYTEST_XML)
    assert cases[0].test_id == "tests.test_calc::test_add"


def test_parses_bare_testsuite_root():
    """Jest and WDIO emit a bare <testsuite>, not a <testsuites> wrapper."""
    cases = parse_junit_xml(JEST_XML)
    assert len(cases) == 2
    assert sum(c.status.is_failure for c in cases) == 1


def test_error_takes_precedence_over_failure():
    xml = """<testsuite name="s"><testcase classname="c" name="t">
      <failure message="f">f</failure><error message="e">e</error>
    </testcase></testsuite>"""
    (case,) = parse_junit_xml(xml)
    assert case.status is TestStatus.ERROR
    assert case.message == "e"


def test_missing_time_attribute_is_zero_not_a_crash():
    xml = '<testsuite name="s"><testcase classname="c" name="t"/></testsuite>'
    (case,) = parse_junit_xml(xml)
    assert case.duration_ms == 0.0


def test_suite_results_aggregate(tmp_path: Path):
    (tmp_path / "unit.xml").write_text(PYTEST_XML)
    results = parse_results_dir(tmp_path, suite="unit")

    assert results.total == 4
    assert results.passed == 1
    assert results.failed == 2  # failure + error
    assert results.skipped == 1
    assert not results.is_green
    assert not results.parse_errors


def test_malformed_xml_is_reported_not_raised(tmp_path: Path):
    (tmp_path / "good.xml").write_text(PYTEST_XML)
    (tmp_path / "bad.xml").write_text("<testsuite><oops>")

    results = parse_results_dir(tmp_path, suite="unit")

    assert results.total == 4, "good file should still be parsed"
    assert len(results.parse_errors) == 1
    assert "bad.xml" in results.parse_errors[0]


def test_missing_results_dir_is_reported(tmp_path: Path):
    results = parse_results_dir(tmp_path / "nope", suite="unit")
    assert results.total == 0
    assert results.parse_errors


def test_empty_results_dir_explains_itself(tmp_path: Path):
    results = parse_results_dir(tmp_path, suite="unit")
    assert "no .xml files" in results.parse_errors[0]


def test_duplicate_test_ids_last_write_wins(tmp_path: Path):
    """A rerun that appends to the same directory must not double-count."""
    (tmp_path / "a.xml").write_text(
        '<testsuite name="s"><testcase classname="c" name="t" time="1">'
        "<failure message='x'>x</failure></testcase></testsuite>"
    )
    (tmp_path / "b.xml").write_text(
        '<testsuite name="s"><testcase classname="c" name="t" time="1"/></testsuite>'
    )
    results = parse_results_dir(tmp_path, suite="unit")
    assert results.total == 1
    assert results.cases[0].status is TestStatus.PASSED
