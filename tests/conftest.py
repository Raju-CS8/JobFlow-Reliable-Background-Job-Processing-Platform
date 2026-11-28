"""Shared fixtures.

Safety: the database tests TRUNCATE tables, so they refuse to run unless the configured
database name ends with ``_test``. Point them at it with JOBFLOW_TEST_DATABASE_URL.
(The old suite deleted every row in whatever database the app was configured for.)
"""

import os
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.engine import make_url

ROOT = Path(__file__).resolve().parent.parent

_test_url = os.environ.get("JOBFLOW_TEST_DATABASE_URL")
if _test_url:
    os.environ["JOBFLOW_DATABASE_URL"] = _test_url
    os.environ.pop("DATABASE_URL", None)


@pytest.fixture(scope="session")
def migrated_db():
    from alembic.config import Config

    from alembic import command
    from jobflow.config import get_settings, reset_settings_cache
    from jobflow.db.database import dispose_engine

    reset_settings_cache()
    database = make_url(get_settings().database_url).database or ""
    if not database.endswith("_test"):
        pytest.fail(
            f"Refusing to run database tests against {database!r}: the name must end with "
            "'_test'. Set JOBFLOW_TEST_DATABASE_URL to a dedicated test database."
        )
    cfg = Config(str(ROOT / "alembic.ini"))
    cfg.set_main_option("script_location", str(ROOT / "alembic"))
    command.downgrade(cfg, "base")  # also proves downgrades work
    command.upgrade(cfg, "head")  # tests always run on the real migrated schema
    yield
    dispose_engine()


@pytest.fixture
def clean_db(migrated_db):
    from jobflow.db.database import get_engine

    with get_engine().begin() as connection:
        connection.execute(text("TRUNCATE job_attempts, jobs CASCADE"))
    yield


@pytest.fixture
def repo(clean_db):
    from jobflow.db.database import get_session_factory
    from jobflow.repository.postgres_repo import PostgresJobRepository

    return PostgresJobRepository(get_session_factory())
