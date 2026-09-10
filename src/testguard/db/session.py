"""Engine and session management."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from ..config import settings
from .models import Base


@lru_cache(maxsize=8)
def get_engine(url: str | None = None) -> Engine:
    url = url or settings.database_url
    engine = create_engine(url, future=True, pool_pre_ping=True)

    if url.startswith("sqlite"):
        # SQLite ignores foreign keys unless asked, which would silently defeat the
        # ON DELETE CASCADE the schema relies on for cleaning up old runs.
        @event.listens_for(engine, "connect")
        def _fk_on(dbapi_conn, _record):  # type: ignore[no-untyped-def]
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    return engine


def init_db(url: str | None = None) -> Engine:
    """Create tables if they do not exist.

    Adequate while the schema is young. Once it starts changing under real data,
    this should be replaced with Alembic migrations -- see docs/ARCHITECTURE.md.
    """
    engine = get_engine(url)
    Base.metadata.create_all(engine)
    return engine


@contextmanager
def session_scope(url: str | None = None) -> Iterator[Session]:
    factory = sessionmaker(bind=get_engine(url), expire_on_commit=False, future=True)
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
