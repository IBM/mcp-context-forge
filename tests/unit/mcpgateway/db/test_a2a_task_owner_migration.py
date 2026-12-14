# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/db/test_a2a_task_owner_migration.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for the Alembic migration that adds the creating caller to the A2A tasks.
"""

# Standard
import importlib
from pathlib import Path

# Third-Party
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.operations import Operations
from alembic.script import ScriptDirectory
import sqlalchemy as sa

MODULE_NAME = "mcpgateway.alembic.versions.d7a3c5e9b1f4_add_owner_email_to_a2a_tasks"
REVISION = "d7a3c5e9b1f4"  # pragma: allowlist secret
DOWN_REVISION = "c3d4e5f6a7b8"  # pragma: allowlist secret
ALEMBIC_INI = Path(__file__).resolve().parents[4] / "mcpgateway" / "alembic.ini"
INDEX = "ix_a2a_tasks_owner_email"


def _create_table(conn: sa.engine.Connection) -> None:
    """Create the pre-migration table with one task row."""
    conn.execute(sa.text("CREATE TABLE a2a_tasks (id VARCHAR(36) PRIMARY KEY, a2a_agent_id VARCHAR(36) NOT NULL, task_id VARCHAR(255) NOT NULL)"))
    conn.execute(sa.text("INSERT INTO a2a_tasks (id, a2a_agent_id, task_id) VALUES ('row-1', 'agent-1', 'task-1')"))


def _run(conn: sa.engine.Connection, function_name: str) -> None:
    """Run a migration function against the connection."""
    module = importlib.import_module(MODULE_NAME)
    with Operations.context(MigrationContext.configure(conn)):
        getattr(module, function_name)()


def _columns(conn: sa.engine.Connection) -> set[str]:
    """Return the current column names of the tasks table."""
    return {column["name"] for column in sa.inspect(conn).get_columns("a2a_tasks")}


def _indexes(conn: sa.engine.Connection) -> set[str]:
    """Return the index names of the tasks table."""
    return {index["name"] for index in sa.inspect(conn).get_indexes("a2a_tasks")}


def test_alembic_has_a_single_head():
    """The migration follows the previous head, and the repository keeps one head that includes it."""
    module = importlib.import_module(MODULE_NAME)
    assert (module.revision, module.down_revision) == (REVISION, DOWN_REVISION)
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    heads = script.get_heads()
    assert len(heads) == 1
    assert REVISION in {revision.revision for revision in script.walk_revisions(base="base", head=heads[0])}


def test_upgrade_adds_the_column_and_leaves_existing_rows_without_an_owner():
    """A task stored before the column has no owner."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_table(conn)
        _run(conn, "upgrade")
        assert "owner_email" in _columns(conn)
        assert INDEX in _indexes(conn)
        assert conn.execute(sa.text("SELECT owner_email FROM a2a_tasks WHERE id = 'row-1'")).scalar() is None


def test_upgrade_is_idempotent():
    """A second run changes nothing and does not fail."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_table(conn)
        _run(conn, "upgrade")
        _run(conn, "upgrade")
        assert "owner_email" in _columns(conn)


def test_upgrade_and_downgrade_skip_a_missing_table():
    """Both directions do nothing when the table does not exist."""
    with sa.create_engine("sqlite://").begin() as conn:
        _run(conn, "upgrade")
        _run(conn, "downgrade")
        assert not sa.inspect(conn).get_table_names()


def test_downgrade_drops_the_column_and_keeps_the_rows():
    """The downgrade removes the owner column and the index, and keeps the task rows."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_table(conn)
        _run(conn, "upgrade")
        _run(conn, "downgrade")
        assert "owner_email" not in _columns(conn)
        assert INDEX not in _indexes(conn)
        assert conn.execute(sa.text("SELECT COUNT(*) FROM a2a_tasks")).scalar() == 1
        _run(conn, "downgrade")


def test_upgrade_finishes_a_partial_run_that_added_the_column_but_not_the_index():
    """A rerun after a failure between the two steps creates the missing index and keeps the stored owners."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_table(conn)
        conn.execute(sa.text("ALTER TABLE a2a_tasks ADD COLUMN owner_email VARCHAR(255)"))
        conn.execute(sa.text("UPDATE a2a_tasks SET owner_email = 'creator@example.com'"))
        assert INDEX not in _indexes(conn)

        _run(conn, "upgrade")

        assert INDEX in _indexes(conn)
        assert conn.execute(sa.text("SELECT owner_email FROM a2a_tasks")).scalar() == "creator@example.com"


def test_upgrade_does_not_recreate_an_existing_index():
    """A rerun leaves the index and the column as they are, so it cannot fail on a duplicate index name."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_table(conn)
        _run(conn, "upgrade")

        _run(conn, "upgrade")

        assert INDEX in _indexes(conn)
        assert "owner_email" in _columns(conn)


def test_downgrade_finishes_a_partial_run_that_dropped_the_index_but_not_the_column():
    """A rerun after a failure between the two steps drops the column without trying to drop the missing index."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_table(conn)
        _run(conn, "upgrade")
        conn.execute(sa.text(f"DROP INDEX {INDEX}"))
        assert "owner_email" in _columns(conn) and INDEX not in _indexes(conn)

        _run(conn, "downgrade")

        assert "owner_email" not in _columns(conn)
        assert conn.execute(sa.text("SELECT COUNT(*) FROM a2a_tasks")).scalar() == 1
