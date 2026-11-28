"""Engine and session management.

The engine is created lazily (never at import time) so that importing the package does
not require a database, and so tests can point it at a different database.
"""

import json
from functools import lru_cache

from sqlalchemy import Engine, create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from jobflow.config import get_settings


def _json_dumps(value: object) -> str:
    # allow_nan=False: PostgreSQL's jsonb rejects NaN/Infinity, fail early with a clear error.
    return json.dumps(value, allow_nan=False)


@lru_cache
def get_engine() -> Engine:
    settings = get_settings()
    return create_engine(
        settings.database_url,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_seconds,
        pool_pre_ping=True,  # transparently replace connections dropped by the server
        pool_recycle=1800,
        json_serializer=_json_dumps,
        connect_args={"application_name": "jobflow"},
    )


@lru_cache
def get_session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), expire_on_commit=False, autoflush=False)


def check_database() -> None:
    """Raise if the database is unreachable (used by the readiness probe)."""
    with get_engine().connect() as connection:
        connection.execute(text("SELECT 1"))


def dispose_engine() -> None:
    """Close pooled connections and drop cached engine/session factory."""
    if get_engine.cache_info().currsize:
        get_engine().dispose()
    get_session_factory.cache_clear()
    get_engine.cache_clear()
