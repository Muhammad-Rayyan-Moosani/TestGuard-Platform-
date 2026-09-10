"""The run-history schema.

A single run's results are almost worthless on their own -- "12 passed" tells you
nothing. The value is in the history: it lets TestGuard answer "did *this change*
break something that used to work", which is the only question anyone actually
cares about.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _now() -> datetime:
    return datetime.now(UTC)


def _uid() -> str:
    return uuid.uuid4().hex[:12]


class Base(DeclarativeBase):
    pass


class RunStatus(StrEnum):
    RUNNING = "running"
    PASSED = "passed"
    FAILED = "failed"
    ERROR = "error"


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(12), primary_key=True, default=_uid)
    name: Mapped[str] = mapped_column(String(100), unique=True, index=True)
    source_path: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)

    runs: Mapped[list[Run]] = relationship(
        back_populates="project", cascade="all, delete-orphan", order_by="Run.started_at.desc()"
    )


class Run(Base):
    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(String(12), primary_key=True, default=_uid)
    project_id: Mapped[str] = mapped_column(
        ForeignKey("projects.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[RunStatus] = mapped_column(String(16), default=RunStatus.RUNNING)
    branch: Mapped[str | None] = mapped_column(String(255), default=None, index=True)
    commit_sha: Mapped[str | None] = mapped_column(String(40), default=None)
    trigger: Mapped[str] = mapped_column(String(32), default="cli")

    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), default=None)
    duration_s: Mapped[float] = mapped_column(Float, default=0.0)

    total: Mapped[int] = mapped_column(Integer, default=0)
    passed: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)

    project: Mapped[Project] = relationship(back_populates="runs")
    suites: Mapped[list[Suite]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )
    cases: Mapped[list[TestCase]] = relationship(
        back_populates="run", cascade="all, delete-orphan"
    )

    @property
    def is_green(self) -> bool:
        """Only a fully clean run is eligible to become a baseline.

        A run that errored out is not evidence that anything passed, so treating it
        as a baseline would make the next run's diff meaningless.
        """
        return self.status is RunStatus.PASSED or self.status == RunStatus.PASSED.value


class Suite(Base):
    __tablename__ = "suites"

    id: Mapped[str] = mapped_column(String(12), primary_key=True, default=_uid)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    name: Mapped[str] = mapped_column(String(64))
    image: Mapped[str] = mapped_column(String(255))
    exit_code: Mapped[int] = mapped_column(Integer, default=0)
    duration_s: Mapped[float] = mapped_column(Float, default=0.0)
    timed_out: Mapped[bool] = mapped_column(default=False)
    setup_failed: Mapped[bool] = mapped_column(default=False)
    error: Mapped[str | None] = mapped_column(Text, default=None)

    run: Mapped[Run] = relationship(back_populates="suites")

    __table_args__ = (UniqueConstraint("run_id", "name", name="uq_suite_per_run"),)


class TestCase(Base):
    __tablename__ = "test_cases"

    id: Mapped[str] = mapped_column(String(12), primary_key=True, default=_uid)
    run_id: Mapped[str] = mapped_column(ForeignKey("runs.id", ondelete="CASCADE"), index=True)
    suite_name: Mapped[str] = mapped_column(String(64))
    # The join key for regression detection. Must stay stable across runs of
    # unchanged code, so it is derived from classname+name, never from ordering.
    test_id: Mapped[str] = mapped_column(String(512), index=True)
    name: Mapped[str] = mapped_column(Text)
    classname: Mapped[str] = mapped_column(Text, default="")
    status: Mapped[str] = mapped_column(String(16), index=True)
    duration_ms: Mapped[float] = mapped_column(Float, default=0.0)
    file: Mapped[str | None] = mapped_column(Text, default=None)
    line: Mapped[int | None] = mapped_column(Integer, default=None)
    message: Mapped[str | None] = mapped_column(Text, default=None)
    details: Mapped[str | None] = mapped_column(Text, default=None)
    flaky: Mapped[bool] = mapped_column(default=False)

    run: Mapped[Run] = relationship(back_populates="cases")


# Trend queries ("how has this one test behaved lately") are the dashboard's hot
# path, and they always filter by test_id first.
Index("ix_case_trend", TestCase.test_id, TestCase.run_id)
