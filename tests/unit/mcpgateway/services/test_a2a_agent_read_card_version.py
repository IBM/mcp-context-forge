# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_agent_read_card_version.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for reporting the stored Agent Card version on A2AAgentRead (#7605).
"""

# Standard
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

# Third-Party
from fastapi.responses import HTMLResponse
import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

# First-Party
from mcpgateway.admin import admin_a2a_partial_html
from mcpgateway.db import A2AAgent, A2AAgentCard, Base
from mcpgateway.schemas import A2AAgentCreate, A2AAgentUpdate, A2ACardRefreshRequest, PaginationMeta
from mcpgateway.services import a2a_service as a2a_service_module
from mcpgateway.services.a2a_card_import import _build_found_response
from mcpgateway.services.a2a_service import A2AAgentService

SOURCE_URL = "https://agent.example.com/.well-known/agent-card.json"
ENDPOINT = "https://agent.example.com/rpc"
CARD = {"name": "weather", "version": "2.1.0"}
V1_CARD = {
    "name": "weather",
    "version": "2.1.0",
    "supportedInterfaces": [{"url": ENDPOINT, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
}
V2_CARD = {
    "name": "weather",
    "version": "2.2.0",
    "supportedInterfaces": [{"url": ENDPOINT, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
    "capabilities": {"streaming": True},
}


def _agent(agent_id: str, name: str) -> A2AAgent:
    """Build a minimally valid public A2A agent row."""
    return A2AAgent(
        id=agent_id,
        name=name,
        slug=name,
        endpoint_url=ENDPOINT,
        agent_type="generic",
        protocol_version="1.0",
        capabilities={},
        config={},
        visibility="public",
    )


def _card(agent_id: str, version: int, kind: str = "public") -> A2AAgentCard:
    """Build a stored Agent Card row at version."""
    return A2AAgentCard(
        a2a_agent_id=agent_id,
        version=version,
        kind=kind,
        card=CARD,
        detected_version="1.0",
        source_url=SOURCE_URL,
    )


def _memory_agent_cache():
    """A tiny in-memory registry cache used to prove list invalidation."""
    store = {}

    async def cache_get(kind, key):
        return store.get((kind, key))

    async def cache_set(kind, data, key):
        store[(kind, key)] = data

    async def invalidate_agents():
        for item in list(store):
            if item[0] == "agents":
                del store[item]

    return SimpleNamespace(
        get=cache_get,
        set=cache_set,
        hash_filters=lambda **kwargs: "filters",
        invalidate_agents=AsyncMock(side_effect=invalidate_agents),
        store=store,
    )


@pytest.fixture
def db():
    """In-memory database holding agent and card tables."""
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    session.add(_agent("agent-plain", "plain-agent"))
    session.add(_agent("agent-carded", "carded-agent"))
    session.add(_agent("agent-other", "other-agent"))
    session.add(_card("agent-carded", 1))
    session.add(_card("agent-carded", 3))
    session.add(_card("agent-other", 2))
    session.commit()
    yield session
    session.close()


@pytest.fixture
def service():
    """A fresh A2A service."""
    return A2AAgentService()


async def _passthrough_access(self, query, *args, **kwargs):  # pylint: disable=unused-argument
    """Leave the list query unfiltered in unit tests."""
    return query


class TestConvertAgentCardVersion:
    """A2AAgentRead.card_version comes from the stored card history."""

    def test_card_version_is_null_when_no_card_is_stored(self, db, service):
        """An agent registered without a card reports card_version=null."""
        agent = db.get(A2AAgent, "agent-plain")
        read = service.convert_agent_to_read(agent, db=db)
        assert read.card_version is None

    def test_card_version_matches_highest_stored_version(self, db, service):
        """card_version is the highest version in a2a_agent_cards for that agent."""
        agent = db.get(A2AAgent, "agent-carded")
        read = service.convert_agent_to_read(agent, db=db)
        assert read.card_version == 3

    def test_card_version_is_max_across_public_and_extended_kinds(self, db, service):
        """The reported version is the maximum across every stored card kind."""
        db.add(_card("agent-other", 5, kind="extended"))
        db.commit()
        agent = db.get(A2AAgent, "agent-other")
        read = service.convert_agent_to_read(agent, db=db)
        assert read.card_version == 5

    def test_prefetched_map_is_used_without_a_per_agent_query(self, db, service):
        """A pre-fetched map supplies card_version and skips a per-agent lookup."""
        agent = db.get(A2AAgent, "agent-carded")
        original_query = db.query
        queries = []

        def tracking_query(*args, **kwargs):
            queries.append(args)
            return original_query(*args, **kwargs)

        db.query = tracking_query  # type: ignore[method-assign]
        read = service.convert_agent_to_read(agent, db=db, card_version_map={"agent-carded": 3})
        assert read.card_version == 3
        assert queries == []

    def test_missing_map_key_is_null(self, db, service):
        """A batch map that omits an agent means that agent has no stored card."""
        agent = db.get(A2AAgent, "agent-plain")
        read = service.convert_agent_to_read(agent, db=db, card_version_map={"agent-carded": 3})
        assert read.card_version is None

    def test_missing_data_source_logs_a_warning_and_returns_none(self, db, service, caplog):
        """Omitting both db and card_version_map yields null and logs a warning."""
        agent = db.get(A2AAgent, "agent-carded")
        with caplog.at_level(logging.WARNING, logger="mcpgateway.services.a2a_service"):
            read = service.convert_agent_to_read(agent)
        assert read.card_version is None
        assert "omitted db and card_version_map" in caplog.text
        assert "agent-carded" in caplog.text


class TestBatchCardVersions:
    """List requests resolve stored card versions in one query."""

    def test_batch_lookup_returns_highest_version_per_agent(self, db, service):
        """One grouped query returns the highest version for each requested agent."""
        result = service.batch_get_card_versions(db, ["agent-plain", "agent-carded", "agent-other"])
        assert result == {"agent-carded": 3, "agent-other": 2}

    def test_batch_lookup_is_a_single_query(self, db, service):
        """Listing versions does not run a query per agent."""
        statements = []

        def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):  # pylint: disable=unused-argument
            statements.append(statement)

        bind = db.get_bind()
        event.listen(bind, "before_cursor_execute", before_cursor_execute)
        try:
            service.batch_get_card_versions(db, ["agent-plain", "agent-carded", "agent-other"])
        finally:
            event.remove(bind, "before_cursor_execute", before_cursor_execute)

        card_statements = [s for s in statements if "a2a_agent_cards" in s.lower()]
        assert len(card_statements) == 1
        assert "max(" in card_statements[0].lower() or "max (" in card_statements[0].lower()

    def test_empty_id_list_does_not_query(self, db, service):
        """No agents means no query and an empty map."""
        assert service.batch_get_card_versions(db, []) == {}

    def test_batch_lookup_chunks_large_id_lists(self, db, service, monkeypatch):
        """Large IN lists are split so parameter limits are not exceeded."""
        monkeypatch.setattr(service, "CARD_VERSION_IN_CHUNK", 2)
        statements = []

        def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):  # pylint: disable=unused-argument
            statements.append(statement)

        bind = db.get_bind()
        event.listen(bind, "before_cursor_execute", before_cursor_execute)
        try:
            result = service.batch_get_card_versions(db, ["agent-plain", "agent-carded", "agent-other"])
        finally:
            event.remove(bind, "before_cursor_execute", before_cursor_execute)

        card_statements = [s for s in statements if "a2a_agent_cards" in s.lower()]
        assert len(card_statements) == 2
        assert result == {"agent-carded": 3, "agent-other": 2}

    @pytest.mark.asyncio
    async def test_list_agents_for_user_passes_one_prefetched_map(self, db, service, monkeypatch):
        """The deprecated list path batches card versions once and passes the map."""
        # First-Party
        from mcpgateway.services.team_management_service import TeamManagementService

        async def no_teams(self, user_email):  # pylint: disable=unused-argument
            return []

        monkeypatch.setattr(TeamManagementService, "get_user_teams", no_teams)

        batch_calls = []
        real_batch = service.batch_get_card_versions

        def tracking_batch(session, agent_ids):
            batch_calls.append(list(agent_ids))
            return real_batch(session, agent_ids)

        monkeypatch.setattr(service, "batch_get_card_versions", tracking_batch)

        maps = []
        real_convert = service.convert_agent_to_read

        def tracking_convert(db_agent, include_metrics=False, db=None, team_map=None, card_version_map=None):
            maps.append(card_version_map)
            return real_convert(db_agent, include_metrics=include_metrics, db=db, team_map=team_map, card_version_map=card_version_map)

        monkeypatch.setattr(service, "convert_agent_to_read", tracking_convert)

        result = await service.list_agents_for_user(db, "viewer@example.com")
        by_id = {agent.id: agent.card_version for agent in result}

        assert len(batch_calls) == 1
        assert set(batch_calls[0]) == {"agent-plain", "agent-carded", "agent-other"}
        assert maps and all(m == {"agent-carded": 3, "agent-other": 2} for m in maps)
        assert by_id["agent-plain"] is None
        assert by_id["agent-carded"] == 3
        assert by_id["agent-other"] == 2

    @pytest.mark.asyncio
    async def test_list_agents_page_and_cursor_batch_once(self, db, service, monkeypatch):
        """The primary list_agents path batches card versions once in page and cursor modes."""
        cache = _memory_agent_cache()
        monkeypatch.setattr(a2a_service_module, "_get_registry_cache", lambda: cache)
        monkeypatch.setattr(service, "_apply_access_control", _passthrough_access.__get__(service, A2AAgentService))

        batch_calls = []
        real_batch = service.batch_get_card_versions

        def tracking_batch(session, agent_ids):
            batch_calls.append(list(agent_ids))
            return real_batch(session, agent_ids)

        monkeypatch.setattr(service, "batch_get_card_versions", tracking_batch)

        page_result = await service.list_agents(db, page=1, per_page=10)
        assert isinstance(page_result, dict)
        assert len(batch_calls) == 1
        by_id = {agent.id: agent.card_version for agent in page_result["data"]}
        assert by_id["agent-plain"] is None
        assert by_id["agent-carded"] == 3
        assert by_id["agent-other"] == 2

        batch_calls.clear()
        agents, _cursor = await service.list_agents(db, user_email="viewer@example.com", token_teams=[])
        assert len(batch_calls) == 1
        by_id = {agent.id: agent.card_version for agent in agents}
        assert by_id["agent-plain"] is None
        assert by_id["agent-carded"] == 3
        assert by_id["agent-other"] == 2


@pytest.mark.asyncio
async def test_admin_a2a_partial_list_returns_stored_card_version(db, service, monkeypatch):
    """The admin list partial reports the highest stored card version, not null."""
    # First-Party
    from mcpgateway.services.team_management_service import TeamManagementService

    async def no_teams(self, user_email):  # pylint: disable=unused-argument
        return []

    monkeypatch.setattr(TeamManagementService, "get_user_teams", no_teams)
    monkeypatch.setattr("mcpgateway.admin.a2a_service", service)

    agents = [db.get(A2AAgent, "agent-plain"), db.get(A2AAgent, "agent-carded"), db.get(A2AAgent, "agent-other")]
    pagination = PaginationMeta(page=1, per_page=10, total_items=3, total_pages=1, has_next=False, has_prev=False)
    monkeypatch.setattr(
        "mcpgateway.admin.paginate_query",
        AsyncMock(return_value={"data": agents, "pagination": pagination, "links": None}),
    )

    request = MagicMock()
    request.scope = {"root_path": ""}
    request.headers = {}
    request.app = MagicMock()
    request.app.state.templates.TemplateResponse.return_value = HTMLResponse(content="<html></html>")

    response = await admin_a2a_partial_html(
        request,
        page=1,
        per_page=10,
        include_inactive=False,
        render=None,
        gateway_id=None,
        team_id=None,
        db=db,
        user={"email": "viewer@example.com", "db": db, "is_admin": True},
    )
    assert isinstance(response, HTMLResponse)

    context = request.app.state.templates.TemplateResponse.call_args[0][2]
    by_id = {row["id"]: row["cardVersion"] for row in context["data"]}
    assert by_id["agent-plain"] is None
    assert by_id["agent-carded"] == 3
    assert by_id["agent-other"] == 2


@pytest.mark.asyncio
async def test_register_agent_returns_the_stored_card_version(service, monkeypatch):
    """register_agent commits the fetched card before convert_agent_to_read, so the response has card_version."""
    document = {
        "name": "weather",
        "version": "2.1.0",
        "supportedInterfaces": [{"url": ENDPOINT, "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
    }
    fetched = _build_found_response(SOURCE_URL, document, etag='"v1"', max_age=300)
    assert fetched is not None
    monkeypatch.setattr(service, "_fetch_registration_card", AsyncMock(return_value=fetched))

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)()
    try:
        result = await service.register_agent(
            session,
            A2AAgentCreate(name="weather-local", endpoint_url=ENDPOINT, card_url="https://agent.example.com"),
        )
        assert result.card_version == 1
        agent = session.query(A2AAgent).one()
        assert service.convert_agent_to_read(agent, db=session).card_version == 1
        assert session.query(A2AAgentCard).filter(A2AAgentCard.a2a_agent_id == agent.id).count() == 1
    finally:
        session.close()


@pytest.mark.asyncio
async def test_get_agent_and_update_agent_report_updated_card_versions(db, service, monkeypatch):
    """get_agent and update_agent report stored card revisions, including a later increment."""
    cache = _memory_agent_cache()
    monkeypatch.setattr(a2a_service_module, "_get_registry_cache", lambda: cache)
    monkeypatch.setattr(service, "_enforce_token_team_scope", AsyncMock())

    first = await service.get_agent(db, "agent-carded")
    assert first.card_version == 3

    db.add(_card("agent-carded", 4))
    db.commit()

    after_store = await service.get_agent(db, "agent-carded")
    assert after_store.card_version == 4

    updated = await service.update_agent(db, "agent-carded", A2AAgentUpdate(description="revised"))
    assert updated.card_version == 4
    assert updated.description == "revised"


@pytest.mark.asyncio
async def test_refresh_card_updates_subsequent_list_agents_output(db, service, monkeypatch):
    """After a card refresh stores a new version, list_agents is not served a stale cached version."""
    cache = _memory_agent_cache()
    monkeypatch.setattr(a2a_service_module, "_get_registry_cache", lambda: cache)
    monkeypatch.setattr(service, "_apply_access_control", _passthrough_access.__get__(service, A2AAgentService))
    monkeypatch.setattr(service, "get_agent", AsyncMock())
    monkeypatch.setattr(a2a_service_module.settings, "a2a_card_refresh_min_interval", 0)

    agents, _cursor = await service.list_agents(db)
    by_id = {agent.id: agent.card_version for agent in agents}
    assert by_id["agent-carded"] == 3
    assert cache.store  # the unscoped list was cached

    fetched = _build_found_response(SOURCE_URL, V2_CARD, etag='"v2"', max_age=60)
    assert fetched is not None
    monkeypatch.setattr(a2a_service_module, "fetch_agent_card", AsyncMock(return_value=fetched))

    result = await service.refresh_card(db, "agent-carded", A2ACardRefreshRequest())
    assert result.status in {"pending", "created", "updated"}
    assert result.pending_version == 4 or result.version == 4
    cache.invalidate_agents.assert_awaited()

    agents, _cursor = await service.list_agents(db)
    by_id = {agent.id: agent.card_version for agent in agents}
    assert by_id["agent-carded"] == 4


@pytest.mark.asyncio
async def test_refresh_card_continues_when_cache_invalidation_fails(db, service, monkeypatch, caplog):
    """A failed cache invalidation is logged and does not hide a successful card refresh."""
    cache = _memory_agent_cache()
    cache.invalidate_agents = AsyncMock(side_effect=RuntimeError("cache down"))
    monkeypatch.setattr(a2a_service_module, "_get_registry_cache", lambda: cache)
    monkeypatch.setattr(service, "get_agent", AsyncMock())
    monkeypatch.setattr(a2a_service_module.settings, "a2a_card_refresh_min_interval", 0)

    fetched = _build_found_response(SOURCE_URL, V2_CARD, etag='"v2"', max_age=60)
    assert fetched is not None
    monkeypatch.setattr(a2a_service_module, "fetch_agent_card", AsyncMock(return_value=fetched))

    with caplog.at_level(logging.WARNING, logger="mcpgateway.services.a2a_service"):
        result = await service.refresh_card(db, "agent-carded", A2ACardRefreshRequest())

    assert result.status in {"pending", "created", "updated"}
    assert result.pending_version == 4 or result.version == 4
    cache.invalidate_agents.assert_awaited()
    assert "Cache invalidation failed" in caplog.text
    assert "agent-carded" in caplog.text
    assert "cache down" in caplog.text


@pytest.mark.asyncio
async def test_list_agents_page_mode_rejects_non_dict_pagination(db, service, monkeypatch):
    """Page-based list_agents raises TypeError when unified_paginate does not return a dict."""
    monkeypatch.setattr(service, "_apply_access_control", _passthrough_access.__get__(service, A2AAgentService))
    monkeypatch.setattr(a2a_service_module, "unified_paginate", AsyncMock(return_value=([], None)))

    with pytest.raises(TypeError, match="Page-based pagination must return a dict"):
        await service.list_agents(db, page=1, per_page=10)


@pytest.mark.asyncio
async def test_list_agents_cursor_mode_rejects_non_tuple_pagination(db, service, monkeypatch):
    """Cursor-based list_agents raises TypeError when unified_paginate does not return a tuple."""
    monkeypatch.setattr(service, "_apply_access_control", _passthrough_access.__get__(service, A2AAgentService))
    monkeypatch.setattr(
        a2a_service_module,
        "unified_paginate",
        AsyncMock(return_value={"data": [], "pagination": {}, "links": {}}),
    )

    with pytest.raises(TypeError, match="Cursor pagination must return a tuple"):
        await service.list_agents(db, user_email="viewer@example.com", token_teams=[])
