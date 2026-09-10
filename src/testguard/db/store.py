"""Bridging run results into history, and reading history back out.

Keeping this separate from both the executor and the ORM models means the engine
stays usable with no database at all (the CLI can run one-off), while the
regression analysis gets a clean source of prior results.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.orm import Session

from ..core.junit import TestCaseResult, TestStatus
from ..engine.executor import RunOutcome
from .models import Project, Run, RunStatus, Suite, TestCase


def get_or_create_project(
    session: Session, name: str, *, source_path: str | None = None
) -> Project:
    project = session.scalar(select(Project).where(Project.name == name))
    if project is None:
        project = Project(name=name, source_path=source_path)
        session.add(project)
        session.flush()
    elif source_path and project.source_path != source_path:
        project.source_path = source_path
    return project


def persist_run(
    session: Session,
    outcome: RunOutcome,
    *,
    branch: str | None = None,
    commit_sha: str | None = None,
    trigger: str = "cli",
    source_path: str | None = None,
) -> Run:
    """Write a completed run into history."""
    project = get_or_create_project(session, outcome.project, source_path=source_path)
    flaky = set(outcome.flaky)

    run = Run(
        id=outcome.run_id,
        project_id=project.id,
        status=RunStatus(outcome.status),
        branch=branch,
        commit_sha=commit_sha,
        trigger=trigger,
        started_at=datetime.fromtimestamp(outcome.started_at, tz=UTC),
        finished_at=datetime.fromtimestamp(
            outcome.finished_at or outcome.started_at, tz=UTC
        ),
        duration_s=round(outcome.duration_s, 3),
        total=outcome.total,
        passed=outcome.passed,
        failed=outcome.failed,
        skipped=outcome.skipped,
    )
    session.add(run)

    for suite_outcome in outcome.suites:
        session.add(
            Suite(
                run_id=run.id,
                name=suite_outcome.suite,
                image="",
                exit_code=suite_outcome.exit_code,
                duration_s=round(suite_outcome.duration_s, 3),
                timed_out=suite_outcome.timed_out,
                setup_failed=suite_outcome.setup_failed,
                error=suite_outcome.error,
            )
        )
        for case in suite_outcome.results.cases:
            session.add(
                TestCase(
                    run_id=run.id,
                    suite_name=suite_outcome.suite,
                    test_id=case.test_id,
                    name=case.name,
                    classname=case.classname,
                    status=case.status.value,
                    duration_ms=case.duration_ms,
                    file=case.file,
                    line=case.line,
                    message=case.message,
                    details=case.details,
                    flaky=case.test_id in flaky,
                )
            )

    return run


def _to_results(cases: list[TestCase]) -> list[TestCaseResult]:
    return [
        TestCaseResult(
            test_id=c.test_id,
            name=c.name,
            classname=c.classname,
            status=TestStatus(c.status),
            duration_ms=c.duration_ms,
            suite=c.suite_name,
            file=c.file,
            line=c.line,
            message=c.message,
            details=c.details,
        )
        for c in cases
    ]


def load_baseline(
    session: Session, project_name: str, *, branch: str | None = None, before: Run | None = None
) -> tuple[Run, list[TestCaseResult]] | None:
    """Find the run to compare against: the most recent fully green run.

    Comparing against "the previous run" would be wrong -- if that run was itself
    broken, every subsequent run reports "no new failures" and the regression
    quietly becomes the norm. Anchoring on the last *green* run means a break stays
    visible until it is actually fixed.
    """
    query = (
        select(Run)
        .join(Project)
        .where(Project.name == project_name, Run.status == RunStatus.PASSED)
        .order_by(Run.started_at.desc())
    )
    if branch is not None:
        query = query.where(Run.branch == branch)
    if before is not None:
        query = query.where(Run.started_at < before.started_at)

    run = session.scalars(query.limit(1)).first()
    if run is None:
        return None

    cases = session.scalars(select(TestCase).where(TestCase.run_id == run.id)).all()
    return run, _to_results(list(cases))


def load_history(
    session: Session, project_name: str, *, limit: int = 20, branch: str | None = None
) -> list[list[TestCaseResult]]:
    """Recent runs, newest first, for duration baselines and stability scoring."""
    query = (
        select(Run)
        .join(Project)
        .where(Project.name == project_name)
        .order_by(Run.started_at.desc())
        .limit(limit)
    )
    if branch is not None:
        query = query.where(Run.branch == branch)

    runs = list(session.scalars(query).all())
    out: list[list[TestCaseResult]] = []
    for run in runs:
        cases = session.scalars(select(TestCase).where(TestCase.run_id == run.id)).all()
        out.append(_to_results(list(cases)))
    return out


def recent_runs(session: Session, project_name: str, *, limit: int = 20) -> list[Run]:
    return list(
        session.scalars(
            select(Run)
            .join(Project)
            .where(Project.name == project_name)
            .order_by(Run.started_at.desc())
            .limit(limit)
        ).all()
    )
