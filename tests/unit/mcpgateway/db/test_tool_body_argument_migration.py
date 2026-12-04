# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/db/test_tool_body_argument_migration.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Verify the body_argument migration upgrade and its downgrade disable of whole-body tools.
"""

# Standard
from collections.abc import Iterator
import importlib
from pathlib import Path
from types import ModuleType

# Third-Party
from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa
from sqlalchemy.engine import Engine

MODULE_NAME = "mcpgateway.alembic.versions.d7a2fb050215_add_body_argument_to_tools"


@pytest.fixture(name="migration")
def body_argument_migration() -> ModuleType:
    """Load the body_argument migration."""
    return importlib.import_module(MODULE_NAME)


@pytest.fixture(name="engine")
def body_argument_engine(tmp_path: Path) -> Iterator[Engine]:
    """Provide an isolated SQLite database."""
    test_engine = sa.create_engine(f"sqlite:///{tmp_path / 'body-argument-migration.db'}")
    try:
        yield test_engine
    finally:
        test_engine.dispose()


def _create_tools_table(engine: Engine) -> None:
    """Create a minimal tools table without the body_argument column.

    Args:
        engine: Database engine.
    """
    metadata = sa.MetaData()
    tools = sa.Table(
        "tools",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("enabled", sa.Boolean, nullable=False),
    )
    metadata.create_all(engine)
    with engine.begin() as connection:
        connection.execute(sa.insert(tools), [{"id": "whole-body", "enabled": True}, {"id": "plain", "enabled": True}])


def _run(engine: Engine, step) -> None:
    """Run a migration step on one connection.

    Args:
        engine: Database engine.
        step: Callable that performs the upgrade or downgrade.
    """
    with engine.begin() as connection:
        with Operations.context(MigrationContext.configure(connection)):
            step()


def _columns(engine: Engine) -> set[str]:
    """Read the column names of the tools table.

    Args:
        engine: Database engine.

    Returns:
        Column names.
    """
    return {column["name"] for column in sa.inspect(engine).get_columns("tools")}


def _enabled(engine: Engine) -> dict:
    """Read the enabled flag of each tool.

    Args:
        engine: Database engine.

    Returns:
        Mapping of tool ID to the enabled flag.
    """
    with engine.connect() as connection:
        return {row.id: bool(row.enabled) for row in connection.execute(sa.text("SELECT id, enabled FROM tools"))}


def test_downgrade_disables_only_whole_body_tools(engine: Engine, migration: ModuleType) -> None:
    """The downgrade leaves no enabled tool whose body older code cannot build."""
    _create_tools_table(engine)
    _run(engine, migration.upgrade)
    assert "body_argument" in _columns(engine)
    with engine.begin() as connection:
        connection.execute(sa.text("UPDATE tools SET body_argument = 'items' WHERE id = 'whole-body'"))

    _run(engine, migration.downgrade)

    assert "body_argument" not in _columns(engine)
    assert _enabled(engine) == {"whole-body": False, "plain": True}


def test_upgrade_is_repeatable_after_a_downgrade(engine: Engine, migration: ModuleType) -> None:
    """A roundtrip of upgrade, downgrade and upgrade ends with the column present."""
    _create_tools_table(engine)

    _run(engine, migration.upgrade)
    _run(engine, migration.upgrade)
    _run(engine, migration.downgrade)
    _run(engine, migration.upgrade)

    assert "body_argument" in _columns(engine)


def test_downgrade_without_the_column_changes_no_row(engine: Engine, migration: ModuleType) -> None:
    """A downgrade on a database without the column is a no-op."""
    _create_tools_table(engine)

    _run(engine, migration.downgrade)

    assert _enabled(engine) == {"whole-body": True, "plain": True}
