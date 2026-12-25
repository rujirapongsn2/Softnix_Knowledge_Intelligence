"""An empty database must reach the newest revision.

0001 creates the tables from the current models, so every later revision meets a schema that already has its change.
"""
import os
import pathlib
import subprocess
import sys

import pytest
from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from app import models  # noqa: F401 - register all models
from app.db import Base
from postgres_safety import postgres_test_url

API_ROOT = pathlib.Path(__file__).resolve().parents[1]
POSTGRES_URL = postgres_test_url()


def _alembic(url, *arguments):
    done = subprocess.run([sys.executable, "-m", "alembic", *arguments], cwd=API_ROOT, env={**os.environ, "DATABASE_URL": url},
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stderr[-2000:]


def _missing_from(engine):
    with engine.connect() as connection:
        changes = compare_metadata(MigrationContext.configure(connection), Base.metadata)
    return [change for change in changes if isinstance(change, tuple) and change[0] in {"add_table", "add_column", "add_index", "add_constraint"}]


@pytest.fixture(params=["sqlite", "postgresql"])
def empty_database(request, tmp_path):
    if request.param == "sqlite":
        yield f"sqlite:///{tmp_path}/fresh.db"
        return
    if not POSTGRES_URL:
        pytest.skip("TEST_POSTGRES_DATABASE_URL is not set")
    engine = create_engine(POSTGRES_URL)

    def clear():
        with engine.begin() as connection:
            connection.exec_driver_sql("DROP SCHEMA public CASCADE")
            connection.exec_driver_sql("CREATE SCHEMA public")
    clear()
    yield POSTGRES_URL
    clear()
    engine.dispose()


def test_an_empty_database_migrates_to_the_current_models(empty_database):
    _alembic(empty_database, "upgrade", "head")
    engine = create_engine(empty_database)
    assert _missing_from(engine) == []
    engine.dispose()


def test_an_older_installation_still_gets_every_change(empty_database):
    if empty_database.startswith("sqlite"):
        pytest.skip("installations run on PostgreSQL")
    _alembic(empty_database, "upgrade", "head")
    _alembic(empty_database, "downgrade", "0033_knowledge_base_cover")
    engine = create_engine(empty_database)
    before = inspect(engine)
    assert "uq_document_metadata_value" in {row["name"] for row in before.get_unique_constraints("document_metadata_values")}
    assert "reference_file_path" not in {row["name"] for row in before.get_columns("documents")}
    assert not before.has_table("knowledge_copies")
    _alembic(empty_database, "upgrade", "head")
    assert _missing_from(engine) == []
    assert "uq_document_metadata_value" not in {row["name"] for row in inspect(engine).get_unique_constraints("document_metadata_values")}
    engine.dispose()


@pytest.mark.parametrize(("revision", "leftover"), [
    ("0043_buddhist_year_dates", "ALTER TABLE documents ADD COLUMN external_id VARCHAR(200)"),
    ("0045_backfill_template_snapshots", None),
])
def test_a_partly_applied_change_is_completed(empty_database, revision, leftover):
    _alembic(empty_database, "upgrade", "head")
    _alembic(empty_database, "downgrade", revision)
    engine = create_engine(empty_database)
    with engine.begin() as connection:
        if leftover:
            connection.exec_driver_sql(leftover)
        else:  # the api creates missing tables when it starts in development, but never missing columns
            Base.metadata.create_all(connection)
    _alembic(empty_database, "upgrade", "head")
    assert _missing_from(engine) == []
    engine.dispose()
