"""JUnit XML ingestion.

Every lane -- pytest, jest, WebdriverIO, go test, anything -- can emit JUnit XML,
so TestGuard parses exactly one format and never scrapes stdout. Framework quirks
are absorbed here rather than leaking into the data model.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path


class TestStatus(StrEnum):
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"
    SKIPPED = "skipped"

    @property
    def is_failure(self) -> bool:
        """Errors and failures both mean 'this test did not pass'."""
        return self in (TestStatus.FAILED, TestStatus.ERROR)


@dataclass(frozen=True)
class TestCaseResult:
    """One test, normalized across frameworks."""

    test_id: str
    name: str
    classname: str
    status: TestStatus
    duration_ms: float
    suite: str = ""
    file: str | None = None
    line: int | None = None
    message: str | None = None
    details: str | None = None


@dataclass
class SuiteResults:
    """Everything parsed out of one suite's JUnit output."""

    suite: str
    cases: list[TestCaseResult] = field(default_factory=list)
    parse_errors: list[str] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.cases)

    @property
    def passed(self) -> int:
        return sum(1 for c in self.cases if c.status is TestStatus.PASSED)

    @property
    def failed(self) -> int:
        return sum(1 for c in self.cases if c.status.is_failure)

    @property
    def skipped(self) -> int:
        return sum(1 for c in self.cases if c.status is TestStatus.SKIPPED)

    @property
    def duration_ms(self) -> float:
        return sum(c.duration_ms for c in self.cases)

    @property
    def is_green(self) -> bool:
        return self.failed == 0 and self.total > 0


def _seconds_to_ms(raw: str | None) -> float:
    if not raw:
        return 0.0
    try:
        return round(float(raw) * 1000, 3)
    except ValueError:
        return 0.0


def _int_or_none(raw: str | None) -> int | None:
    if not raw:
        return None
    try:
        return int(raw)
    except ValueError:
        return None


def _status_of(case: ET.Element) -> tuple[TestStatus, str | None, str | None]:
    """Derive status plus failure message/details from a ``<testcase>`` element.

    Order matters: a case carrying both ``<error>`` and ``<failure>`` is reported as
    an error, because an error means the test never got to assert anything.
    """
    for tag, status in (
        ("error", TestStatus.ERROR),
        ("failure", TestStatus.FAILED),
        ("skipped", TestStatus.SKIPPED),
    ):
        node = case.find(tag)
        if node is not None:
            message = node.get("message") or node.get("type")
            details = (node.text or "").strip() or None
            return status, message, details
    return TestStatus.PASSED, None, None


def _make_test_id(classname: str, name: str, file: str | None) -> str:
    """Build the stable identity a test is tracked by across runs.

    This key is what regression detection joins on, so it must not drift between
    runs of unchanged code. ``classname::name`` is stable for pytest, jest and WDIO;
    we fall back to the file path only when a framework omits classname entirely.
    """
    prefix = classname or file or ""
    return f"{prefix}::{name}" if prefix else name


def parse_junit_xml(content: bytes | str, *, source: str = "") -> list[TestCaseResult]:
    """Parse a single JUnit XML document into normalized results."""
    root = ET.fromstring(content)
    # A document may be rooted at <testsuites> or a bare <testsuite>.
    suites = root.iter("testsuite") if root.tag != "testcase" else []

    results: list[TestCaseResult] = []
    for suite_el in suites:
        suite_name = suite_el.get("name", "")
        for case in suite_el.iter("testcase"):
            status, message, details = _status_of(case)
            classname = case.get("classname", "")
            file_attr = case.get("file")
            results.append(
                TestCaseResult(
                    test_id=_make_test_id(classname, case.get("name", "<unnamed>"), file_attr),
                    name=case.get("name", "<unnamed>"),
                    classname=classname,
                    status=status,
                    duration_ms=_seconds_to_ms(case.get("time")),
                    suite=suite_name or source,
                    file=file_attr,
                    line=_int_or_none(case.get("line")),
                    message=message,
                    details=details,
                )
            )
    return results


def parse_results_dir(directory: Path, *, suite: str) -> SuiteResults:
    """Parse every ``*.xml`` file a suite left in its results directory.

    A malformed file is recorded as a parse error rather than aborting the run --
    partial results from a crashed suite are still worth reporting.
    """
    out = SuiteResults(suite=suite)
    if not directory.is_dir():
        out.parse_errors.append(f"results directory {directory} does not exist")
        return out

    xml_files = sorted(directory.rglob("*.xml"))
    if not xml_files:
        out.parse_errors.append(
            f"no .xml files found in {directory}; did the suite write JUnit output?"
        )
        return out

    seen: set[str] = set()
    for path in xml_files:
        try:
            cases = parse_junit_xml(path.read_bytes(), source=path.stem)
        except ET.ParseError as exc:
            out.parse_errors.append(f"{path.name}: malformed XML ({exc})")
            continue

        for case in cases:
            # Reruns and merged reports can repeat a test id; last write wins so a
            # retried test reports its final outcome.
            if case.test_id in seen:
                out.cases = [c for c in out.cases if c.test_id != case.test_id]
            seen.add(case.test_id)
            out.cases.append(case)

    return out
