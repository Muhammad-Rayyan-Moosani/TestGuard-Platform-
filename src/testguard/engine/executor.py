"""Executes a project's suites end to end.

Deliberately synchronous and free of any queue, database or web framework: the CLI
calls it directly, and the Celery worker will call the same function. Everything it
needs to report progress goes through an :class:`~testguard.engine.events.EventSink`.
"""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path

import docker

from ..config import settings
from ..core.junit import SuiteResults, TestCaseResult, parse_results_dir
from ..core.regression import classify_flakes
from ..errors import SandboxError
from ..sandbox.archive import build_source_archive, extract_archive
from ..sandbox.policy import SandboxPolicy
from ..sandbox.runner import Sandbox, get_docker_client
from ..spec import ARTIFACTS_DIR, RESULTS_DIR, NetworkMode, ProjectSpec, SuiteSpec
from .events import EventKind, EventSink, RunEvent, noop_sink

logger = logging.getLogger(__name__)


@dataclass
class SuiteOutcome:
    """What happened to one suite."""

    suite: str
    results: SuiteResults
    exit_code: int
    duration_s: float
    timed_out: bool = False
    setup_failed: bool = False
    error: str | None = None
    attempts: list[list[TestCaseResult]] = field(default_factory=list)
    flaky: list[str] = field(default_factory=list)
    artifacts: list[Path] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return (
            self.error is None
            and not self.setup_failed
            and not self.timed_out
            and self.results.failed == 0
        )

    @property
    def infra_failed(self) -> bool:
        """The suite never really ran, as opposed to running and failing.

        Worth distinguishing: a broken image or a failed dependency install is not
        a code regression, and reporting it as one sends people hunting for a bug
        that does not exist.
        """
        return self.error is not None or self.setup_failed or (
            self.results.total == 0 and self.exit_code != 0
        )


@dataclass
class RunOutcome:
    run_id: str
    project: str
    suites: list[SuiteOutcome] = field(default_factory=list)
    started_at: float = field(default_factory=time.time)
    finished_at: float | None = None

    @property
    def duration_s(self) -> float:
        return (self.finished_at or time.time()) - self.started_at

    @property
    def all_cases(self) -> list[TestCaseResult]:
        return [case for suite in self.suites for case in suite.results.cases]

    @property
    def total(self) -> int:
        return sum(s.results.total for s in self.suites)

    @property
    def failed(self) -> int:
        return sum(s.results.failed for s in self.suites)

    @property
    def passed(self) -> int:
        return sum(s.results.passed for s in self.suites)

    @property
    def skipped(self) -> int:
        return sum(s.results.skipped for s in self.suites)

    @property
    def flaky(self) -> list[str]:
        return sorted({t for s in self.suites for t in s.flaky})

    @property
    def status(self) -> str:
        if any(s.infra_failed for s in self.suites):
            return "error"
        return "failed" if self.failed else "passed"


def _policy_for(suite: SuiteSpec) -> SandboxPolicy:
    return SandboxPolicy(
        memory_mb=suite.memory_mb or settings.sandbox_memory_mb,
        cpus=suite.cpus or settings.sandbox_cpus,
        tmpfs_mb=suite.tmpfs_mb or settings.sandbox_tmpfs_mb,
    )


def _collect(box: Sandbox, remote_dir: str, dest: Path) -> list[Path]:
    """Pull a directory out of the sandbox, tolerating its absence."""
    stream = box.download(remote_dir)
    if stream is None:
        return []
    return extract_archive(stream, dest)


def execute_suite(
    client: docker.DockerClient,
    suite: SuiteSpec,
    source_tar: bytes,
    *,
    run_id: str,
    workdir: Path,
    emit: EventSink,
    reruns: int = 0,
) -> SuiteOutcome:
    """Run a single suite in its own sandbox."""
    started = time.time()
    suite_dir = workdir / suite.name
    emit(
        RunEvent(
            EventKind.SUITE_STARTED,
            run_id,
            f"starting suite {suite.name!r} in {suite.image}",
            suite=suite.name,
            data={"image": suite.image, "network": suite.network.value},
        )
    )

    def log(stream: str, line: str) -> None:
        emit(RunEvent(EventKind.LOG, run_id, line, suite=suite.name, stream=stream))

    attempts: list[list[TestCaseResult]] = []
    final: SuiteResults | None = None
    exit_code = 0
    timed_out = False

    try:
        with Sandbox(
            client,
            suite.image,
            run_id=run_id,
            policy=_policy_for(suite),
            environment=dict(suite.env),
        ) as box:
            box.upload_source(source_tar)

            if suite.setup:
                emit(
                    RunEvent(
                        EventKind.PHASE_STARTED, run_id, "setup", suite=suite.name,
                        data={"phase": "setup"},
                    )
                )
                if suite.needs_setup_network:
                    box.attach_egress()
                setup = box.run_phase(
                    suite.setup, timeout=suite.setup_timeout, on_log=log, label="setup"
                )
                # Revoke egress before any test code runs, unless the suite was
                # explicitly granted full network access.
                if suite.network is not NetworkMode.FULL:
                    box.detach_egress()
                if not setup.ok:
                    return SuiteOutcome(
                        suite=suite.name,
                        results=SuiteResults(suite=suite.name),
                        exit_code=setup.exit_code,
                        duration_s=time.time() - started,
                        timed_out=setup.timed_out,
                        setup_failed=True,
                        error=f"setup failed with exit code {setup.exit_code}",
                    )

            total_attempts = 1 + max(reruns, 0)
            for attempt in range(total_attempts):
                if attempt:
                    emit(
                        RunEvent(
                            EventKind.PHASE_STARTED, run_id,
                            f"rerun {attempt}/{reruns} to check for flakiness",
                            suite=suite.name, data={"phase": "rerun", "attempt": attempt},
                        )
                    )
                    box.run_phase(f"rm -rf {RESULTS_DIR}/* || true", timeout=30, label="clean")
                else:
                    emit(
                        RunEvent(
                            EventKind.PHASE_STARTED, run_id, "tests", suite=suite.name,
                            data={"phase": "test"},
                        )
                    )

                result = box.run_phase(
                    suite.command, timeout=suite.timeout, on_log=log, label="test"
                )
                exit_code, timed_out = result.exit_code, result.timed_out

                if result.results_lost:
                    emit(
                        RunEvent(
                            EventKind.WARNING, run_id,
                            "sandbox had to be destroyed; partial results were lost",
                            suite=suite.name,
                        )
                    )
                    parsed = SuiteResults(suite=suite.name)
                    parsed.parse_errors.append("sandbox killed before results were collected")
                else:
                    dest = suite_dir / (f"attempt-{attempt}" if attempt else "results")
                    _collect(box, RESULTS_DIR, dest)
                    parsed = parse_results_dir(dest, suite=suite.name)
                    # A suite that reports nothing is nearly always a misconfigured
                    # command rather than a project with no tests, so say so loudly
                    # instead of rendering a silent row of zeroes.
                    for problem in parsed.parse_errors:
                        emit(RunEvent(EventKind.WARNING, run_id, problem, suite=suite.name))

                attempts.append(parsed.cases)
                if attempt == 0:
                    final = parsed
                    # Nothing failed, so there is nothing to retry.
                    if parsed.failed == 0 or result.results_lost:
                        break

            artifacts = _collect(box, ARTIFACTS_DIR, suite_dir / "artifacts")

    except SandboxError as exc:
        emit(RunEvent(EventKind.WARNING, run_id, str(exc), suite=suite.name))
        return SuiteOutcome(
            suite=suite.name,
            results=SuiteResults(suite=suite.name),
            exit_code=1,
            duration_s=time.time() - started,
            error=str(exc),
        )

    outcome = SuiteOutcome(
        suite=suite.name,
        results=final or SuiteResults(suite=suite.name),
        exit_code=exit_code,
        duration_s=time.time() - started,
        timed_out=timed_out,
        attempts=attempts,
        flaky=classify_flakes(attempts),
        artifacts=artifacts,
    )
    emit(
        RunEvent(
            EventKind.SUITE_FINISHED,
            run_id,
            f"{suite.name}: {outcome.results.passed} passed, {outcome.results.failed} failed",
            suite=suite.name,
            data={
                "passed": outcome.results.passed,
                "failed": outcome.results.failed,
                "skipped": outcome.results.skipped,
                "duration_s": round(outcome.duration_s, 2),
                "flaky": outcome.flaky,
            },
        )
    )
    return outcome


def execute_run(
    project_dir: Path,
    spec: ProjectSpec,
    *,
    run_id: str | None = None,
    workdir: Path | None = None,
    emit: EventSink = noop_sink,
    client: docker.DockerClient | None = None,
    only: list[str] | None = None,
    reruns: int = 0,
) -> RunOutcome:
    """Run every suite in *spec* against the sources in *project_dir*."""
    run_id = run_id or uuid.uuid4().hex[:12]
    workdir = workdir or (settings.artifact_dir / run_id)
    workdir.mkdir(parents=True, exist_ok=True)
    client = client or get_docker_client()

    suites = [s for s in spec.suites if not only or s.name in only]
    outcome = RunOutcome(run_id=run_id, project=spec.name)

    emit(
        RunEvent(
            EventKind.RUN_STARTED,
            run_id,
            f"run {run_id} for {spec.name}: {len(suites)} suite(s)",
            data={"suites": [s.name for s in suites], "project": spec.name},
        )
    )

    # Packaged once and reused: every suite gets a byte-identical tree, so a
    # difference between suites can never be a difference in what they were given.
    source_tar = build_source_archive(project_dir, max_bytes=settings.max_upload_mb * 1024 * 1024)

    for suite in suites:
        outcome.suites.append(
            execute_suite(
                client, suite, source_tar,
                run_id=run_id, workdir=workdir, emit=emit, reruns=reruns,
            )
        )

    outcome.finished_at = time.time()
    emit(
        RunEvent(
            EventKind.RUN_FINISHED,
            run_id,
            f"run {run_id} {outcome.status}",
            data={
                "status": outcome.status,
                "passed": outcome.passed,
                "failed": outcome.failed,
                "duration_s": round(outcome.duration_s, 2),
            },
        )
    )
    return outcome
