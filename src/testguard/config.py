"""Process-wide settings, sourced from the environment with safe defaults."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ[name])
    except (KeyError, ValueError):
        return default


def _float(name: str, default: float) -> float:
    try:
        return float(os.environ[name])
    except (KeyError, ValueError):
        return default


@dataclass(frozen=True)
class Settings:
    database_url: str = os.environ.get("TESTGUARD_DATABASE_URL", "sqlite:///testguard.db")
    redis_url: str = os.environ.get("TESTGUARD_REDIS_URL", "redis://localhost:6379/0")
    docker_host: str | None = os.environ.get("TESTGUARD_DOCKER_HOST") or None

    sandbox_memory_mb: int = _int("TESTGUARD_SANDBOX_MEMORY_MB", 1024)
    sandbox_cpus: float = _float("TESTGUARD_SANDBOX_CPUS", 1.5)
    sandbox_pids_limit: int = _int("TESTGUARD_SANDBOX_PIDS_LIMIT", 256)
    sandbox_tmpfs_mb: int = _int("TESTGUARD_SANDBOX_TMPFS_MB", 512)
    sandbox_runtime: str | None = os.environ.get("TESTGUARD_SANDBOX_RUNTIME") or None

    max_upload_mb: int = _int("TESTGUARD_MAX_UPLOAD_MB", 100)
    artifact_dir: Path = Path(os.environ.get("TESTGUARD_ARTIFACT_DIR", "./artifacts"))


settings = Settings()
