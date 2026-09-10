"""Persistence: run history, which is what makes regression detection possible."""

from .models import Base, Project, Run, RunStatus, Suite, TestCase
from .session import get_engine, init_db, session_scope

__all__ = [
    "Base",
    "Project",
    "Run",
    "RunStatus",
    "Suite",
    "TestCase",
    "get_engine",
    "init_db",
    "session_scope",
]
