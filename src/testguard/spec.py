"""Parsing and validation of a project's ``testguard.yml``.

TestGuard is deliberately language-agnostic: a project declares *what image to run*
and *what command to run in it*, and promises to leave JUnit XML behind at a known
path. Everything else -- isolation, streaming, result normalization, regression
analysis -- is TestGuard's job, not the project's.
"""

from __future__ import annotations

from enum import StrEnum
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

from .errors import SpecError

SPEC_FILENAMES = ("testguard.yml", "testguard.yaml")

#: Where project source is unpacked inside the sandbox.
WORKSPACE_DIR = "/workspace"
#: Where a suite must leave its JUnit XML. TestGuard collects everything here.
RESULTS_DIR = "/testguard/results"
#: Optional sidecar file for custom performance metrics.
METRICS_PATH = "/testguard/metrics.json"
#: Optional directory for screenshots, videos, traces.
ARTIFACTS_DIR = "/testguard/artifacts"
#: HOME for the unprivileged sandbox user (a writable tmpfs).
SANDBOX_HOME = "/home/runner"


class NetworkMode(StrEnum):
    """How much network a suite is allowed, and when.

    ``NONE`` is the default and the only mode that is safe for genuinely untrusted
    code. ``SETUP`` exists because dependency installation needs egress but test
    execution does not -- TestGuard attaches a network for the setup phase and
    disconnects it before the test command runs, so the code under test executes
    with no route off the box.
    """

    NONE = "none"
    SETUP = "setup"
    FULL = "full"


class SuiteType(StrEnum):
    """Which execution lane a suite belongs to.

    ``UI`` suites additionally get a browser (Selenium) and, if declared, the
    application under test attached to their private network.
    """

    UNIT = "unit"
    UI = "ui"


class SuiteSpec(BaseModel):
    """A single runnable suite."""

    name: str = Field(min_length=1, max_length=64)
    image: str = Field(min_length=1)
    command: str = Field(min_length=1)
    setup: str | None = None
    type: SuiteType = SuiteType.UNIT
    network: NetworkMode = NetworkMode.NONE
    timeout: int = Field(default=600, gt=0, le=7200)
    setup_timeout: int = Field(default=600, gt=0, le=7200)
    env: dict[str, str] = Field(default_factory=dict)
    memory_mb: int | None = Field(default=None, gt=0)
    cpus: float | None = Field(default=None, gt=0)
    tmpfs_mb: int | None = Field(default=None, gt=0)

    @field_validator("name")
    @classmethod
    def _slug_like(cls, v: str) -> str:
        if not all(c.isalnum() or c in "-_" for c in v):
            raise ValueError("suite name may only contain letters, digits, '-' and '_'")
        return v

    @field_validator("env")
    @classmethod
    def _no_secret_shaped_keys(cls, v: dict[str, str]) -> dict[str, str]:
        # Untrusted code runs in here. Refuse to be the delivery mechanism for a
        # credential that a project accidentally committed to its spec file.
        banned = ("SECRET", "TOKEN", "PASSWORD", "APIKEY", "API_KEY", "CREDENTIAL")
        for key in v:
            upper = key.upper()
            if any(b in upper for b in banned):
                raise ValueError(
                    f"env var {key!r} looks like a credential; the sandbox never "
                    "receives secrets. Remove it from testguard.yml."
                )
        return v

    @property
    def needs_setup_network(self) -> bool:
        return self.network in (NetworkMode.SETUP, NetworkMode.FULL)

    @property
    def needs_test_network(self) -> bool:
        return self.network is NetworkMode.FULL or self.type is SuiteType.UI


class ProjectSpec(BaseModel):
    """The whole of a project's TestGuard configuration."""

    version: int = 1
    name: str = Field(min_length=1, max_length=100)
    suites: list[SuiteSpec] = Field(min_length=1)

    @field_validator("version")
    @classmethod
    def _supported_version(cls, v: int) -> int:
        if v != 1:
            raise ValueError(f"unsupported spec version {v}; this build understands version 1")
        return v

    @field_validator("suites")
    @classmethod
    def _unique_names(cls, v: list[SuiteSpec]) -> list[SuiteSpec]:
        names = [s.name for s in v]
        dupes = {n for n in names if names.count(n) > 1}
        if dupes:
            raise ValueError(f"duplicate suite names: {', '.join(sorted(dupes))}")
        return v

    def suite(self, name: str) -> SuiteSpec:
        for s in self.suites:
            if s.name == name:
                return s
        raise SpecError(f"no suite named {name!r} (have: {', '.join(s.name for s in self.suites)})")


def find_spec_file(project_dir: Path) -> Path:
    """Locate ``testguard.yml`` in *project_dir*."""
    for filename in SPEC_FILENAMES:
        candidate = project_dir / filename
        if candidate.is_file():
            return candidate
    raise SpecError(
        f"no {SPEC_FILENAMES[0]} found in {project_dir}. "
        "Run 'testguard init' to generate a starter config."
    )


def load_spec(project_dir: Path) -> ProjectSpec:
    """Read and validate the project spec, raising :class:`SpecError` on any problem."""
    spec_path = find_spec_file(project_dir)
    try:
        raw: Any = yaml.safe_load(spec_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        raise SpecError(f"{spec_path} is not valid YAML: {exc}") from exc

    if raw is None:
        raise SpecError(f"{spec_path} is empty")
    if not isinstance(raw, dict):
        raise SpecError(f"{spec_path} must contain a mapping at the top level")

    try:
        return ProjectSpec.model_validate(raw)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(p) for p in err['loc'])}: {err['msg']}" for err in exc.errors()
        )
        raise SpecError(f"{spec_path} is invalid -- {details}") from exc
