# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_a2a_endpoint_url_length.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for issue #7606: the a2a_agents endpoint_url column must fit every URL the validator accepts.

PostgreSQL enforces the column length and SQLite does not, so the column metadata, the
PostgreSQL DDL and the validator cap are asserted directly instead of inferred from a SQLite insert.
"""

# Third-Party
from pydantic import ValidationError
import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateTable

# First-Party
from mcpgateway.common.validators import A2A_ENDPOINT_URL_MAX_LENGTH, SecurityValidator
from mcpgateway.db import A2AAgent, Tool
from mcpgateway.schemas import A2AAgentCreate, A2AAgentUpdate

URL_PREFIX = "https://example.com/"


def url_of_length(total: int) -> str:
    """Return a valid http URL of exactly ``total`` characters."""
    return URL_PREFIX + "a" * (total - len(URL_PREFIX))


def test_column_is_as_wide_as_the_validator_cap():
    """The column metadata and the PostgreSQL DDL both use the cap, so a validated URL fits."""
    assert A2AAgent.__table__.c.endpoint_url.type.length == A2A_ENDPOINT_URL_MAX_LENGTH == 2048
    assert "endpoint_url VARCHAR(2048) NOT NULL" in str(CreateTable(A2AAgent.__table__).compile(dialect=postgresql.dialect()))


def test_tool_url_holds_the_endpoint_the_gateway_copies_into_it():
    """The tool created for an agent gets the agent endpoint as its url, so that column is as wide as the cap.

    A narrower tools.url made registration of an agent with a URL of 768 to 2048 characters fail on PostgreSQL.
    """
    assert Tool.__table__.c.url.type.length >= A2AAgent.__table__.c.endpoint_url.type.length == A2A_ENDPOINT_URL_MAX_LENGTH
    assert "url VARCHAR(2048)" in str(CreateTable(Tool.__table__).compile(dialect=postgresql.dialect()))


def test_url_at_cap_is_accepted():
    """A URL exactly at the column length passes the schema."""
    url = url_of_length(A2A_ENDPOINT_URL_MAX_LENGTH)
    assert A2AAgentCreate(name="agent-at-limit", endpoint_url=url).endpoint_url == url
    assert A2AAgentUpdate(endpoint_url=url).endpoint_url == url


@pytest.mark.parametrize("model_kwargs", [{"cls": A2AAgentCreate, "name": "agent-over-limit"}, {"cls": A2AAgentUpdate}], ids=["create", "update"])
def test_url_above_cap_is_rejected_even_when_the_operator_raises_the_url_limit(monkeypatch, model_kwargs):
    """VALIDATION_MAX_URL_LENGTH=4096 must not let a URL through that PostgreSQL would reject."""
    monkeypatch.setattr(SecurityValidator, "MAX_URL_LENGTH", 4096)
    kwargs = dict(model_kwargs)
    model = kwargs.pop("cls")

    with pytest.raises(ValidationError) as excinfo:
        model(endpoint_url=url_of_length(A2A_ENDPOINT_URL_MAX_LENGTH + 1), **kwargs)

    assert excinfo.value.errors()[0]["loc"] == ("endpoint_url",)
    assert f"exceeds maximum length of {A2A_ENDPOINT_URL_MAX_LENGTH}" in excinfo.value.errors()[0]["msg"]
