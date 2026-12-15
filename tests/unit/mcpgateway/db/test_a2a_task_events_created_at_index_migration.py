# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/db/test_a2a_task_events_created_at_index_migration.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for the Alembic migration that indexes the creation time of the A2A task events (#7797).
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

MODULE_NAME = "mcpgateway.alembic.versions.b9d1f3a5c7e2_add_created_at_index_to_a2a_task_events"
REVISION = "b9d1f3a5c7e2"  # pragma: allowlist secret
DOWN_REVISION = "d7a3c5e9b1f4"  # pragma: allowlist secret
INDEX = "ix_a2a_task_events_created_at"
ALEMBIC_INI = Path(__file__).resolve().parents[4] / "mcpgateway" / "alembic.ini"


def _create_table(conn: sa.engine.Connection) -> None:
    """Create the pre-migration events table."""
    conn.execute(sa.text("CREATE TABLE a2a_task_events (id VARCHAR(36) PRIMARY KEY, task_id VARCHAR(255) NOT NULL, created_at DATETIME)"))


def _run(conn: sa.engine.Connection, function_name: str) -> None:
    """Run a migration function against the connection."""
    module = importlib.import_module(MODULE_NAME)
    with Operations.context(MigrationContext.configure(conn)):
        getattr(module, function_name)()


def _index_names(conn: sa.engine.Connection) -> set[str]:
    """Return the index names on the events table."""
    return {index["name"] for index in sa.inspect(conn).get_indexes("a2a_task_events")}


def test_alembic_has_a_single_head():
    """The migration follows the previous head, and the repository keeps one head that includes it."""
    module = importlib.import_module(MODULE_NAME)
    assert (module.revision, module.down_revision) == (REVISION, DOWN_REVISION)
    script = ScriptDirectory.from_config(Config(str(ALEMBIC_INI)))
    heads = script.get_heads()
    assert len(heads) == 1
    assert REVISION in {revision.revision for revision in script.walk_revisions(base="base", head=heads[0])}


def test_upgrade_creates_the_index_and_is_idempotent():
    """A second run keeps the one index."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_table(conn)
        _run(conn, "upgrade")
        _run(conn, "upgrade")
        assert INDEX in _index_names(conn)


def test_downgrade_drops_the_index_and_is_idempotent():
    """A second downgrade changes nothing."""
    with sa.create_engine("sqlite://").begin() as conn:
        _create_table(conn)
        _run(conn, "upgrade")
        _run(conn, "downgrade")
        _run(conn, "downgrade")
        assert INDEX not in _index_names(conn)


def test_a_database_without_the_table_is_left_alone():
    """A fresh database builds the table from the models, so the migration does nothing."""
    with sa.create_engine("sqlite://").begin() as conn:
        _run(conn, "upgrade")
        _run(conn, "downgrade")
        assert sa.inspect(conn).get_table_names() == []
