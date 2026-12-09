"""Database engine and session management."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

import re

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine
from sqlalchemy.orm import Session, sessionmaker

from .models import Base

_engine: Engine | None = None
_SessionLocal: sessionmaker[Session] | None = None


def normalize_database_url(database_url: str) -> str:
    """Pin PostgreSQL URLs to the psycopg (v3) driver we actually ship.

    A bare ``postgresql://`` (or the Heroku/Neon-style ``postgres://``) makes
    SQLAlchemy default to psycopg2, which we do not install - the project's
    ``postgres`` extra is ``psycopg[binary]`` (v3). Rewriting the scheme to
    ``postgresql+psycopg://`` means connection strings copied straight from a
    provider (Neon, Supabase, RDS, ...) work without a manual ``+psycopg`` edit.
    Query params (sslmode, channel_binding, ...) are preserved untouched.
    """
    for prefix in ("postgresql://", "postgres://"):
        if database_url.startswith(prefix):
            return "postgresql+psycopg://" + database_url[len(prefix):]
    return database_url


def _validate_schema_name(schema: str) -> str:
    """Only allow a plain SQL identifier so we can safely interpolate it."""
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", schema):
        raise ValueError(
            f"Invalid PDCI_DB_SCHEMA {schema!r}: use letters, digits and "
            "underscores only (must start with a letter or underscore)."
        )
    return schema


def init_engine(database_url: str, db_schema: str | None = None) -> Engine:
    """Create the engine + tables. Idempotent.

    When ``db_schema`` is set (PostgreSQL only) every PDCI table is created and
    queried inside that schema, leaving any existing tables in other schemas
    untouched. The schema is created if it does not exist.
    """
    global _engine, _SessionLocal
    if _engine is not None:
        return _engine

    database_url = normalize_database_url(database_url)
    is_sqlite = database_url.startswith("sqlite")

    connect_args = {}
    if is_sqlite:
        # Allow use of the connection across the scheduler/reaper threads.
        connect_args = {"check_same_thread": False}

    _engine = create_engine(
        database_url,
        connect_args=connect_args,
        pool_pre_ping=True,
        future=True,
    )

    # Isolate PDCI into its own schema when asked (and only where schemas exist).
    schema = (db_schema or "").strip()
    if schema and not is_sqlite:
        schema = _validate_schema_name(schema)
        with _engine.begin() as conn:
            conn.execute(text(f'CREATE SCHEMA IF NOT EXISTS "{schema}"'))
        # Translate every unqualified table (schema=None) to our schema, for
        # both DDL (create_all) and ORM queries, without editing each model.
        _engine = _engine.execution_options(schema_translate_map={None: schema})

    Base.metadata.create_all(_engine)
    _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    return _engine


def reset_engine() -> None:
    """Dispose the engine and clear globals (used by tests)."""
    global _engine, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _SessionLocal = None


def get_sessionmaker() -> sessionmaker[Session]:
    if _SessionLocal is None:
        raise RuntimeError("Database not initialised; call init_engine() first.")
    return _SessionLocal


@contextmanager
def session_scope() -> Iterator[Session]:
    """Transactional scope for background workers (scheduler, reaper)."""
    sm = get_sessionmaker()
    session = sm()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


def get_session() -> Iterator[Session]:
    """FastAPI dependency: one session per request."""
    sm = get_sessionmaker()
    session = sm()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
