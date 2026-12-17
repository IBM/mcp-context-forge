# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_completion_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0
"""

# Standard
import asyncio
from types import SimpleNamespace

# Third-Party
import pytest
from sqlalchemy import create_engine, update
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# First-Party
from mcpgateway.common.models import (
    CompleteResult,
)
from mcpgateway.db import Base, Prompt as DbPrompt, Resource as DbResource, Server as DbServer
from mcpgateway.services.completion_service import (
    CompletionError,
    CompletionInternalError,
    CompletionInvalidParamsError,
    CompletionNotSupportedError,
    CompletionService,
    completion_error_code,
)


def test_completion_not_supported_maps_to_method_not_found():
    assert completion_error_code(CompletionNotSupportedError("x")) == -32601


def test_completion_invalid_params_maps_to_invalid_params():
    assert completion_error_code(CompletionInvalidParamsError("x")) == -32602


def test_completion_internal_error_maps_to_internal_error():
    assert completion_error_code(CompletionInternalError("x")) == -32603


def test_unclassified_completion_error_defaults_to_internal_error():
    assert completion_error_code(CompletionError("x")) == -32603


def test_subclasses_are_completion_errors():
    assert issubclass(CompletionNotSupportedError, CompletionError)
    assert issubclass(CompletionInvalidParamsError, CompletionError)
    assert issubclass(CompletionInternalError, CompletionError)


class FakeScalarOneResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


class FakeScalarsAllResult:
    def __init__(self, values):
        self._values = values

    def scalars(self):
        return self

    def all(self):
        return self._values

    def scalar_one_or_none(self):
        return DummyResource("template://resource")


class DummyPrompt:
    def __init__(self, name, argument_schema):
        self.name = name
        self.argument_schema = argument_schema
        self.is_active = True


class DummyResource:
    def __init__(self, uri):
        self.uri = uri
        self.is_active = True


@pytest.mark.asyncio
async def test_handle_completion_missing_ref_or_arg():
    service = CompletionService()
    with pytest.raises(CompletionError) as exc:
        await service.handle_completion(None, {})
    assert "Missing reference type or argument name" in str(exc.value)


@pytest.mark.asyncio
async def test_handle_completion_invalid_ref_type():
    service = CompletionService()
    request = {"ref": {"type": "ref/unknown"}, "argument": {"name": "arg", "value": ""}}
    with pytest.raises(CompletionError) as exc:
        await service.handle_completion(None, request)
    assert "Invalid reference type: ref/unknown" in str(exc.value)


@pytest.mark.asyncio
async def test_complete_prompt_missing_name():
    service = CompletionService()
    with pytest.raises(CompletionError) as exc:
        await service._complete_prompt_argument(None, {}, "arg1", "")
    assert "Missing prompt name" in str(exc.value)


@pytest.mark.asyncio
async def test_complete_prompt_not_found():
    service = CompletionService()

    class DummySession:
        def execute(self, query):
            return FakeScalarOneResult(None)

    with pytest.raises(CompletionError) as exc:
        await service._complete_prompt_argument(DummySession(), {"name": "nonexistent"}, "arg", "")
    assert "Prompt not found: nonexistent" in str(exc.value)


@pytest.mark.asyncio
async def test_complete_prompt_argument_not_found():
    service = CompletionService()
    prompt = DummyPrompt("p1", {"properties": {"p": {"name": "other"}}})

    class DummySession:
        def execute(self, query):
            return FakeScalarOneResult(prompt)

    with pytest.raises(CompletionError) as exc:
        await service._complete_prompt_argument(DummySession(), {"name": "p1"}, "arg", "")
    assert "Argument not found: arg" in str(exc.value)


@pytest.mark.asyncio
async def test_complete_prompt_enum_values():
    service = CompletionService()
    schema = {"properties": {"p": {"name": "arg1", "enum": ["Apple", "Banana", "Cherry"]}}}
    prompt = DummyPrompt("p1", schema)

    class DummySession:
        def execute(self, query):
            return FakeScalarOneResult(prompt)

    result = await service._complete_prompt_argument(DummySession(), {"name": "p1"}, "arg1", "an")
    assert isinstance(result, CompleteResult)
    comp = result.completion
    assert comp["values"] == ["Banana"]
    assert comp["total"] == 1
    assert comp["hasMore"] is False


@pytest.mark.asyncio
async def test_custom_completions_override_enum():
    service = CompletionService()
    service.register_completions("arg1", ["dog", "cat", "ferret"])
    schema = {"properties": {"p": {"name": "arg1"}}}
    prompt = DummyPrompt("p1", schema)

    class DummySession:
        def execute(self, query):
            return FakeScalarOneResult(prompt)

    result = await service._complete_prompt_argument(DummySession(), {"name": "p1"}, "arg1", "er")
    comp = result.completion
    assert comp["values"] == ["ferret"]
    assert comp["total"] == 1
    assert comp["hasMore"] is False


@pytest.mark.asyncio
async def test_complete_resource_missing_uri():
    service = CompletionService()

    class DummySession:
        pass

    with pytest.raises(CompletionError) as exc:
        # 3 args: session, ref dict, and the value
        await service._complete_resource_uri(DummySession(), {}, "")
    assert "Missing URI template" in str(exc.value)


@pytest.mark.asyncio
async def test_complete_resource_values():
    service = CompletionService()
    resources = [DummyResource("foo"), DummyResource("bar"), DummyResource("bazfoo")]

    class DummySession:
        def execute(self, query):
            return FakeScalarsAllResult(resources)

    result = await service._complete_resource_uri(DummySession(), {"uri": "template"}, "foo")
    comp = result.completion
    assert set(comp["values"]) == {"foo", "bazfoo"}
    assert comp["total"] == 2
    assert comp["hasMore"] is False


@pytest.mark.asyncio
async def test_handle_completion_resource_ref_path():
    service = CompletionService()
    resources = [DummyResource("https://example.com/a"), DummyResource("https://example.com/b")]

    class DummySession:
        def execute(self, query):
            return FakeScalarsAllResult(resources)

    request = {
        "ref": {"type": "ref/resource", "uri": "template://resource"},
        "argument": {"name": "uri", "value": "example.com"},
    }
    result = await service.handle_completion(DummySession(), request)

    comp = result.completion
    assert comp["total"] == 2
    assert len(comp["values"]) == 2


@pytest.mark.asyncio
async def test_unregister_completions():
    service = CompletionService()
    service.register_completions("arg1", ["a", "b"])
    service.unregister_completions("arg1")
    schema = {"properties": {"p": {"name": "arg1"}}}
    prompt = DummyPrompt("p1", schema)

    class DummySession:
        def execute(self, query):
            return FakeScalarOneResult(prompt)

    result = await service._complete_prompt_argument(DummySession(), {"name": "p1"}, "arg1", "a")
    comp = result.completion
    assert comp["values"] == []
    assert comp["total"] == 0
    assert comp["hasMore"] is False


@pytest.mark.asyncio
async def test_resolve_team_ids_uses_team_management_service_when_token_teams_absent(monkeypatch):
    service = CompletionService()

    class MockTeamService:
        def __init__(self, _db):
            pass

        async def get_user_teams(self, _user_email):
            return [SimpleNamespace(id="team-1"), SimpleNamespace(id="team-2")]

    monkeypatch.setattr("mcpgateway.services.team_management_service.TeamManagementService", MockTeamService)

    team_ids = await service._resolve_team_ids(db=object(), user_email="member@example.com", token_teams=None)
    assert team_ids == ["team-1", "team-2"]


@pytest.fixture
def completion_db():
    """Create an isolated in-memory DB session for completion visibility tests."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    SessionLocal = sessionmaker(bind=engine)
    db = SessionLocal()

    prompt_schema = {"properties": {"arg": {"name": "arg", "enum": ["red", "green", "blue"]}}}

    db.add_all(
        [
            DbPrompt(
                original_name="public-prompt",
                custom_name="public-prompt",
                custom_name_slug="public-prompt",
                name="public-prompt",
                template="public",
                argument_schema=prompt_schema,
                visibility="public",
                owner_email="owner@example.com",
                team_id=None,
                enabled=True,
            ),
            DbPrompt(
                original_name="team-prompt",
                custom_name="team-prompt",
                custom_name_slug="team-prompt",
                name="team-prompt",
                template="team",
                argument_schema=prompt_schema,
                visibility="team",
                team_id="team-1",
                owner_email="teammate@example.com",
                enabled=True,
            ),
            DbPrompt(
                original_name="private-prompt",
                custom_name="private-prompt",
                custom_name_slug="private-prompt",
                name="private-prompt",
                template="private",
                argument_schema=prompt_schema,
                visibility="private",
                owner_email="owner@example.com",
                team_id=None,
                enabled=True,
            ),
        ]
    )

    db.add_all(
        [
            DbResource(
                uri="template://resource",
                uri_template="template://resource",
                name="Public Template",
                text_content="template",
                visibility="public",
                enabled=True,
            ),
            DbResource(
                uri="file://public.txt",
                name="Public Resource",
                text_content="public",
                visibility="public",
                owner_email="owner@example.com",
                enabled=True,
            ),
            DbResource(
                uri="file://team.txt",
                name="Team Resource",
                text_content="team",
                visibility="team",
                team_id="team-1",
                owner_email="teammate@example.com",
                enabled=True,
            ),
            DbResource(
                uri="file://private.txt",
                name="Private Resource",
                text_content="private",
                visibility="private",
                owner_email="owner@example.com",
                enabled=True,
            ),
        ]
    )
    db.commit()

    try:
        yield db
    finally:
        db.close()
        engine.dispose()


@pytest.mark.asyncio
async def test_prompt_completion_public_only_token_cannot_access_private_prompt(completion_db):
    service = CompletionService()
    request = {
        "ref": {"type": "ref/prompt", "name": "private-prompt"},
        "argument": {"name": "arg", "value": "r"},
    }

    with pytest.raises(CompletionError, match="Prompt not found"):
        await service.handle_completion(completion_db, request, user_email="owner@example.com", token_teams=[])


@pytest.mark.asyncio
async def test_prompt_completion_team_token_can_access_team_prompt(completion_db):
    service = CompletionService()
    request = {
        "ref": {"type": "ref/prompt", "name": "team-prompt"},
        "argument": {"name": "arg", "value": "r"},
    }

    result = await service.handle_completion(completion_db, request, user_email="member@example.com", token_teams=["team-1"])
    assert result.completion["values"] == ["red", "green"]


@pytest.mark.asyncio
async def test_prompt_completion_admin_bypass_denies_private_prompt(completion_db):
    """SECURITY: admin bypass must not complete for another user's private prompt.

    Regression for PR #4341 follow-up — the private prompt is filtered out at the query
    level, so the completion resolver reports "not found" (raises CompletionError) rather
    than returning its argument values, which matches the generic-not-found disclosure policy.
    """
    # First-Party
    from mcpgateway.services.completion_service import CompletionError

    service = CompletionService()
    request = {
        "ref": {"type": "ref/prompt", "name": "private-prompt"},
        "argument": {"name": "arg", "value": "r"},
    }

    with pytest.raises(CompletionError):
        await service.handle_completion(completion_db, request, user_email=None, token_teams=None)


@pytest.mark.asyncio
async def test_resource_completion_public_only_token_filters_private_and_team(completion_db):
    service = CompletionService()
    request = {
        "ref": {"type": "ref/resource", "uri": "template://resource"},
        "argument": {"name": "uri", "value": "file://"},
    }

    result = await service.handle_completion(completion_db, request, user_email="owner@example.com", token_teams=[])
    assert set(result.completion["values"]) == {"file://public.txt"}


@pytest.mark.asyncio
async def test_resource_completion_team_token_includes_public_and_team_only(completion_db):
    service = CompletionService()
    request = {
        "ref": {"type": "ref/resource", "uri": "template://resource"},
        "argument": {"name": "uri", "value": "file://"},
    }

    result = await service.handle_completion(completion_db, request, user_email="member@example.com", token_teams=["team-1"])
    assert set(result.completion["values"]) == {"file://public.txt", "file://team.txt"}
    assert "file://private.txt" not in result.completion["values"]


@pytest.mark.asyncio
async def test_resource_completion_admin_bypass_excludes_private(completion_db):
    """SECURITY: admin bypass sees public + team resource completions but NEVER private.

    Regression for PR #4341 follow-up — admin bypass must not reveal private URIs via completion.
    """
    service = CompletionService()
    request = {
        "ref": {"type": "ref/resource", "uri": "template://resource"},
        "argument": {"name": "uri", "value": "file://"},
    }

    result = await service.handle_completion(completion_db, request, user_email=None, token_teams=None)
    assert set(result.completion["values"]) == {"file://public.txt", "file://team.txt"}
    assert "file://private.txt" not in result.completion["values"]


# ---------------------------------------------------------------------------
# Task 2: _acquire_upstream_session() — registry + mcp_proxy_client fallback
# ---------------------------------------------------------------------------

from contextlib import asynccontextmanager  # noqa: E402  # Standard, grouped near first use per existing file layout
from unittest.mock import AsyncMock  # noqa: E402


class _FakeClient:
    def __init__(self, *, protocol_version="2025-11-25", supports_completions=True):
        self.session = SimpleNamespace(
            protocol_version=protocol_version,
            server_capabilities=SimpleNamespace(completions=object() if supports_completions else None),
            complete=AsyncMock(),
        )


class _FakeGateway:
    id = "gw-1"
    url = "https://upstream.example.com/mcp"
    transport = "streamable_http"
    auth_type = None
    auth_query_params = None


@pytest.mark.asyncio
async def test_acquire_upstream_session_uses_registry_when_downstream_session_in_scope(monkeypatch):
    fake_upstream = SimpleNamespace(session=SimpleNamespace(protocol_version="2026-07-28"))

    @asynccontextmanager
    async def fake_acquire(self, **kwargs):
        yield fake_upstream

    class _FakeRegistry:
        acquire = fake_acquire

    monkeypatch.setattr(
        "mcpgateway.services.completion_service._downstream_session_id_from_request",
        lambda: "downstream-1",
    )
    monkeypatch.setattr(
        "mcpgateway.services.completion_service.get_upstream_session_registry",
        _FakeRegistry,
    )

    service = CompletionService()
    async with service._acquire_upstream_session(_FakeGateway()) as session:
        assert session is fake_upstream.session


@pytest.mark.asyncio
async def test_acquire_upstream_session_falls_back_to_mcp_proxy_client_without_downstream_session(monkeypatch):
    fake_client = _FakeClient(protocol_version="2025-11-25")
    pinned_target = MagicMock()
    pinned_target.client_kwargs.return_value = {}
    proxy_kwargs = {}

    @asynccontextmanager
    async def fake_mcp_proxy_client(**kwargs):
        proxy_kwargs.update(kwargs)
        yield fake_client

    monkeypatch.setattr(
        "mcpgateway.services.completion_service._downstream_session_id_from_request",
        lambda: None,
    )
    monkeypatch.setattr(
        "mcpgateway.services.completion_service.mcp_proxy_client",
        fake_mcp_proxy_client,
    )
    resolve_target = AsyncMock(return_value=pinned_target)
    monkeypatch.setattr("mcpgateway.services.completion_service.resolve_pinned_target", resolve_target)

    service = CompletionService()
    async with service._acquire_upstream_session(_FakeGateway()) as session:
        assert session is fake_client.session
    resolve_target.assert_awaited_once_with(_FakeGateway.url, "Gateway URL")
    assert proxy_kwargs["url"] == _FakeGateway.url
    import httpx2

    async with proxy_kwargs["httpx_client_factory"]() as http_client:
        assert isinstance(http_client, httpx2.AsyncClient)
    pinned_target.client_kwargs.assert_called_once_with(verify=True)


# ---------------------------------------------------------------------------
# Task 3: _error_from_upstream() and _forward_completion_upstream()
# ---------------------------------------------------------------------------

from mcp import MCPError as McpError  # noqa: E402
from mcp.types import PromptReference  # noqa: E402


def test_error_from_upstream_maps_known_codes():
    err = McpError(code=-32602, message="unknown prompt")
    result = CompletionService._error_from_upstream(err, "gw-1")
    assert isinstance(result, CompletionInvalidParamsError)
    assert "gw-1" in str(result)


def test_error_from_upstream_defaults_unknown_code_to_internal():
    err = McpError(code=-32000, message="weird")
    assert isinstance(CompletionService._error_from_upstream(err, "gw-1"), CompletionInternalError)


def _patch_upstream(monkeypatch, session):
    @asynccontextmanager
    async def _fake_acquire(self, gateway):
        yield session

    monkeypatch.setattr(CompletionService, "_acquire_upstream_session", _fake_acquire)


@pytest.mark.asyncio
async def test_forward_completion_upstream_uses_has_more_snake_case_attribute(monkeypatch):
    from mcp_types._types import Completion, CompleteResult as SdkCompleteResult

    real_completion = Completion(values=["a", "b"], total=5, has_more=True)

    captured_request = None

    async def fake_send_request(request, result_type, progress_callback=None):
        nonlocal captured_request
        captured_request = request
        return SdkCompleteResult(completion=real_completion)

    session = SimpleNamespace(
        server_capabilities=SimpleNamespace(completions=object()),
        send_request=fake_send_request,
    )
    _patch_upstream(monkeypatch, session)

    service = CompletionService()
    result = await service._forward_completion_upstream(
        _FakeGateway(),
        PromptReference(type="ref/prompt", name="p"),
        {"name": "arg", "value": ""},
        meta={"trace": "completion-1"},
    )
    # Regression guard for spec §2 row 11: a fake that returns a real SDK
    # Completion (has_more=True) must round-trip hasMore=True, not silently
    # become False/None because the service read the wrong attribute name.
    assert result.completion["hasMore"] is True
    assert result.completion["total"] == 5
    assert result.completion["values"] == ["a", "b"]
    assert captured_request.params.model_dump(by_alias=True)["_meta"] == {"trace": "completion-1"}


@pytest.mark.asyncio
async def test_forward_completion_upstream_raises_not_supported_without_capability(monkeypatch):
    session = SimpleNamespace(server_capabilities=SimpleNamespace(completions=None))
    _patch_upstream(monkeypatch, session)

    service = CompletionService()
    with pytest.raises(CompletionNotSupportedError):
        await service._forward_completion_upstream(_FakeGateway(), PromptReference(type="ref/prompt", name="p"), {"name": "arg", "value": ""})


# ---------------------------------------------------------------------------
# Task 4: _complete_prompt_argument() — federated dispatch
# ---------------------------------------------------------------------------

from unittest.mock import MagicMock  # noqa: E402


class _DummyPromptForForwarding:
    def __init__(self, name, schema, gateway_id=None, gateway=None, original_name=None):
        self.name = name
        self.argument_schema = schema
        self.gateway_id = gateway_id
        self.gateway = gateway
        self.original_name = original_name


class _DummyGatewayForForwarding:
    id = "gw-1"
    url = "https://upstream.example.com/mcp"
    transport = "streamable_http"
    auth_type = None
    auth_query_params = None


def _db_returning(value):
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = value
    return db


@pytest.mark.asyncio
async def test_federated_prompt_completion_is_answered_by_upstream(monkeypatch):
    gateway = _DummyGatewayForForwarding()
    prompt = _DummyPromptForForwarding("upstream-prompt", {"properties": {}}, gateway_id="gw-1", gateway=gateway, original_name="prompt")
    db = _db_returning(prompt)

    async def fake_forward(self, gw, ref, argument, context=None, meta=None, progress_callback=None):
        assert gw is gateway
        return SimpleNamespace(completion={"values": ["from-upstream"], "total": 1, "hasMore": False})

    monkeypatch.setattr(CompletionService, "_forward_completion_upstream", fake_forward)
    service = CompletionService()
    result = await service._complete_prompt_argument(db, {"name": "upstream-prompt"}, "arg", "")
    assert result.completion["values"] == ["from-upstream"]


@pytest.mark.asyncio
@pytest.mark.parametrize("argument_schema", [{"type": "string"}, {"name": "color", "enum": ["red", "blue"]}])
async def test_federated_prompt_raises_not_supported_without_fallback(monkeypatch, argument_schema):
    """Preserve unsupported upstream errors regardless of the synced schema."""
    gateway = _DummyGatewayForForwarding()
    schema = {"properties": {"color": argument_schema}}
    prompt = _DummyPromptForForwarding("upstream-prompt", schema, gateway_id="gw-1", gateway=gateway, original_name="prompt")
    db = _db_returning(prompt)

    async def fake_forward(self, gw, ref, argument, context=None, meta=None, progress_callback=None):
        raise CompletionNotSupportedError("nope")

    monkeypatch.setattr(CompletionService, "_forward_completion_upstream", fake_forward)
    service = CompletionService()
    with pytest.raises(CompletionNotSupportedError, match="nope") as exc_info:
        await service.handle_completion(db, {"ref": {"type": "ref/prompt", "name": "upstream-prompt"}, "argument": {"name": "color", "value": "r"}})
    assert completion_error_code(exc_info.value) == -32601


@pytest.mark.asyncio
async def test_federated_prompt_internal_error_does_not_fall_back(monkeypatch):
    gateway = _DummyGatewayForForwarding()
    schema = {"properties": {"color": {"name": "color", "enum": ["red"]}}}
    prompt = _DummyPromptForForwarding("upstream-prompt", schema, gateway_id="gw-1", gateway=gateway, original_name="prompt")
    db = _db_returning(prompt)

    async def fake_forward(self, gw, ref, argument, context=None, meta=None, progress_callback=None):
        raise CompletionInternalError("boom")

    monkeypatch.setattr(CompletionService, "_forward_completion_upstream", fake_forward)
    service = CompletionService()
    with pytest.raises(CompletionInternalError):
        await service._complete_prompt_argument(db, {"name": "upstream-prompt"}, "color", "r")


@pytest.mark.asyncio
async def test_local_prompt_completion_still_answered_locally(monkeypatch):
    prompt = _DummyPromptForForwarding("local-prompt", {"properties": {"color": {"name": "color", "enum": ["blue"]}}}, gateway_id=None)
    db = _db_returning(prompt)

    def fail_forward(*a, **kw):
        raise AssertionError("must not forward a non-federated prompt")

    monkeypatch.setattr(CompletionService, "_forward_completion_upstream", fail_forward)
    service = CompletionService()
    result = await service._complete_prompt_argument(db, {"name": "local-prompt"}, "color", "b")
    assert result.completion["values"] == ["blue"]


# ---------------------------------------------------------------------------
# Task 5: _complete_resource_uri() — federated dispatch (template-only match)
# ---------------------------------------------------------------------------


class _DummyResourceForForwarding:
    def __init__(self, uri, uri_template=None, gateway_id=None, gateway=None):
        self.uri = uri
        self.uri_template = uri_template
        self.gateway_id = gateway_id
        self.gateway = gateway


class _DummyGatewayForResourceForwarding:
    id = "gw-1"


def _db_resource(owner=None, scalars_all=None):
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = owner
    db.execute.return_value.scalars.return_value.all.return_value = scalars_all or []
    return db


@pytest.mark.asyncio
async def test_federated_resource_template_is_forwarded(monkeypatch):
    gateway = _DummyGatewayForResourceForwarding()
    owner = _DummyResourceForForwarding("file://tmpl", uri_template="template://", gateway_id="gw-1", gateway=gateway)
    db = _db_resource(owner=owner)

    async def fake_forward(self, gw, ref, argument, context=None, meta=None, progress_callback=None):
        assert gw is gateway
        return SimpleNamespace(completion={"values": ["x"], "total": 1, "hasMore": False})

    monkeypatch.setattr(CompletionService, "_forward_completion_upstream", fake_forward)
    service = CompletionService()
    result = await service._complete_resource_uri(db, {"uri": "template://"}, "x")
    assert result.completion["values"] == ["x"]


@pytest.mark.asyncio
async def test_local_resource_template_is_not_forwarded(monkeypatch):
    owner = _DummyResourceForForwarding("template://", uri_template="template://")
    db = _db_resource(owner=owner, scalars_all=[_DummyResourceForForwarding("file://doc1.txt"), _DummyResourceForForwarding("file://doc2.txt")])

    def fail_forward(*a, **kw):
        raise AssertionError("must not forward a local resource template")

    monkeypatch.setattr(CompletionService, "_forward_completion_upstream", fail_forward)
    service = CompletionService()
    result = await service._complete_resource_uri(db, {"uri": "template://"}, "doc")
    assert len(result.completion["values"]) == 2
    assert result.completion["values"] == ["file://doc1.txt", "file://doc2.txt"]


@pytest.mark.asyncio
async def test_unknown_resource_template_does_not_list_resources():
    """Reject unknown templates before listing resources or forwarding upstream."""
    db = _db_resource(owner=None, scalars_all=[_DummyResourceForForwarding("file://doc1.txt")])
    service = CompletionService()
    with pytest.raises(CompletionInvalidParamsError, match="Resource template not found") as exc:
        await service.handle_completion(
            db,
            {"ref": {"type": "ref/resource", "uri": "unknown://{name}"}, "argument": {"name": "name", "value": "doc"}},
            token_teams=[],
        )
    assert completion_error_code(exc.value) == -32602
    assert db.execute.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "visibility,team_id,enabled,uri_template",
    [("private", None, True, "hidden://{name}"), ("team", "other-team", True, "hidden://{name}"), ("public", None, False, "hidden://{name}"), ("public", None, True, None)],
)
async def test_resource_template_must_be_enabled_and_visible(completion_db, visibility, team_id, enabled, uri_template):
    """Reject inaccessible, disabled, and plain resource references as invalid parameters."""
    completion_db.add(
        DbResource(uri="hidden://{name}", uri_template=uri_template, name="Hidden template", visibility=visibility, owner_email="other@example.com", team_id=team_id, enabled=enabled)
    )
    completion_db.commit()
    with pytest.raises(CompletionInvalidParamsError, match="Resource template not found"):
        await CompletionService().handle_completion(
            completion_db,
            {"ref": {"type": "ref/resource", "uri": "hidden://{name}"}, "argument": {"name": "name", "value": "file://"}},
            user_email="caller@example.com",
            token_teams=["team-1"],
        )


# ---------------------------------------------------------------------------
# Task 6: handle_completion() — preserve error subclass through dispatch
# ---------------------------------------------------------------------------

from unittest.mock import MagicMock as _MagicMockTask6  # noqa: E402


@pytest.mark.asyncio
async def test_handle_completion_preserves_specific_error_subclass():
    service = CompletionService()
    db = _MagicMockTask6()
    with pytest.raises(CompletionInvalidParamsError):
        await service.handle_completion(db, {"ref": {}, "argument": {"name": "a"}})


# ---------------------------------------------------------------------------
# Task 10: coverage closeout for branches the happy/sad-path tests above
# don't individually exercise.
# ---------------------------------------------------------------------------


class _QueryParamAuthGateway:
    id = "gw-qp"
    url = "https://upstream.example.com/mcp"
    transport = "streamable_http"
    auth_type = "query_param"
    auth_query_params = {"api_key": "encrypted-blob"}  # pragma: allowlist secret


def test_gateway_connection_applies_decoded_query_param_auth(monkeypatch):
    monkeypatch.setattr("mcpgateway.services.completion_service.build_gateway_auth_headers", lambda gw: {})
    monkeypatch.setattr("mcpgateway.services.completion_service.decode_auth", lambda blob: {"api_key": "secret-value"})  # pragma: allowlist secret
    monkeypatch.setattr(
        "mcpgateway.services.completion_service.apply_query_param_auth",
        lambda url, params: f"{url}?api_key={params['api_key']}",
    )

    url, headers, auth_query_params = CompletionService._gateway_connection(_QueryParamAuthGateway())
    assert url == "https://upstream.example.com/mcp?api_key=secret-value"
    assert auth_query_params == {"api_key": "secret-value"}  # pragma: allowlist secret
    assert headers == {}


def test_gateway_connection_query_param_auth_decode_failure_raises_internal_error(monkeypatch):
    monkeypatch.setattr("mcpgateway.services.completion_service.build_gateway_auth_headers", lambda gw: {})

    def _boom(_blob):
        raise ValueError("cannot decrypt")

    monkeypatch.setattr("mcpgateway.services.completion_service.decode_auth", _boom)

    with pytest.raises(CompletionInternalError):
        CompletionService._gateway_connection(_QueryParamAuthGateway())


@pytest.mark.asyncio
async def test_acquire_upstream_session_falls_back_when_registry_not_initialized(monkeypatch):
    """RegistryNotInitializedError from get_upstream_session_registry() falls back to mcp_proxy_client."""
    from mcpgateway.services.upstream_session_registry import RegistryNotInitializedError

    fake_client = _FakeClient()

    @asynccontextmanager
    async def fake_mcp_proxy_client(**kwargs):
        yield fake_client

    def _raise_not_initialized():
        raise RegistryNotInitializedError("not yet")

    monkeypatch.setattr(
        "mcpgateway.services.completion_service._downstream_session_id_from_request",
        lambda: "downstream-1",
    )
    monkeypatch.setattr(
        "mcpgateway.services.completion_service.get_upstream_session_registry",
        _raise_not_initialized,
    )
    monkeypatch.setattr(
        "mcpgateway.services.completion_service.mcp_proxy_client",
        fake_mcp_proxy_client,
    )

    service = CompletionService()
    async with service._acquire_upstream_session(_FakeGateway()) as session:
        assert session is fake_client.session


@pytest.mark.asyncio
async def test_forward_completion_upstream_raises_internal_error_without_gateway():
    service = CompletionService()
    with pytest.raises(CompletionInternalError):
        await service._forward_completion_upstream(None, PromptReference(type="ref/prompt", name="p"), {"name": "a", "value": ""})


@pytest.mark.asyncio
async def test_forward_completion_upstream_raises_invalid_params_for_non_dict_context(monkeypatch):
    session = SimpleNamespace(server_capabilities=SimpleNamespace(completions=object()))
    _patch_upstream(monkeypatch, session)

    service = CompletionService()
    with pytest.raises(CompletionInvalidParamsError):
        await service._forward_completion_upstream(_FakeGateway(), PromptReference(type="ref/prompt", name="p"), {"name": "a", "value": ""}, context="not-a-dict")


@pytest.mark.asyncio
async def test_forward_completion_upstream_raises_invalid_params_for_non_dict_context_arguments(monkeypatch):
    session = SimpleNamespace(server_capabilities=SimpleNamespace(completions=object()))
    _patch_upstream(monkeypatch, session)

    service = CompletionService()
    with pytest.raises(CompletionInvalidParamsError):
        await service._forward_completion_upstream(
            _FakeGateway(), PromptReference(type="ref/prompt", name="p"), {"name": "a", "value": ""}, context={"arguments": "not-a-dict"}
        )


@pytest.mark.asyncio
async def test_forward_completion_upstream_mcp_error_maps_via_error_from_upstream(monkeypatch):
    async def fake_complete(ref, argument, context_arguments=None):
        raise McpError(code=-32602, message="unknown prompt")

    session = SimpleNamespace(server_capabilities=SimpleNamespace(completions=object()), complete=fake_complete)
    _patch_upstream(monkeypatch, session)

    service = CompletionService()
    with pytest.raises(CompletionInvalidParamsError):
        await service._forward_completion_upstream(_FakeGateway(), PromptReference(type="ref/prompt", name="p"), {"name": "a", "value": ""})


@pytest.mark.asyncio
async def test_forward_completion_upstream_generic_transport_failure_uses_categorize_upstream_error(monkeypatch):
    async def fake_complete(ref, argument, context_arguments=None):
        raise ConnectionRefusedError("connection refused")

    session = SimpleNamespace(server_capabilities=SimpleNamespace(completions=object()), complete=fake_complete)
    _patch_upstream(monkeypatch, session)

    service = CompletionService()
    with pytest.raises(CompletionInternalError, match="connection refused"):
        await service._forward_completion_upstream(_FakeGateway(), PromptReference(type="ref/prompt", name="p"), {"name": "a", "value": ""})


@pytest.mark.asyncio
async def test_forward_completion_upstream_raises_internal_error_without_completion_payload(monkeypatch):
    async def fake_complete(ref, argument, context_arguments=None):
        return SimpleNamespace(completion=None)

    session = SimpleNamespace(server_capabilities=SimpleNamespace(completions=object()), complete=fake_complete)
    _patch_upstream(monkeypatch, session)

    service = CompletionService()
    with pytest.raises(CompletionInternalError):
        await service._forward_completion_upstream(_FakeGateway(), PromptReference(type="ref/prompt", name="p"), {"name": "a", "value": ""})


@pytest.mark.asyncio
async def test_handle_completion_wraps_unexpected_non_completion_exception_as_internal_error(monkeypatch):
    service = CompletionService()
    db = MagicMock()
    db.execute.side_effect = RuntimeError("db exploded")

    with pytest.raises(CompletionInternalError, match="db exploded"):
        await service.handle_completion(db, {"ref": {"type": "ref/prompt", "name": "p"}, "argument": {"name": "a", "value": ""}})


def test_unwrap_exception_descends_through_nested_exception_groups():
    leaf = ValueError("root cause")
    inner_group = BaseExceptionGroup("inner", [leaf])
    outer_group = BaseExceptionGroup("outer", [inner_group])
    assert CompletionService._unwrap_exception(outer_group) is leaf


@pytest.mark.asyncio
async def test_forward_completion_upstream_reraises_cancelled_error_unwrapped(monkeypatch):
    async def fake_complete(ref, argument, context_arguments=None):
        raise asyncio.CancelledError()

    session = SimpleNamespace(server_capabilities=SimpleNamespace(completions=object()), complete=fake_complete)
    _patch_upstream(monkeypatch, session)

    service = CompletionService()
    with pytest.raises(asyncio.CancelledError):
        await service._forward_completion_upstream(_FakeGateway(), PromptReference(type="ref/prompt", name="p"), {"name": "a", "value": ""})


def _send_request_session(captured):
    from mcp_types._types import Completion, CompleteResult as SdkCompleteResult

    async def send_request(request, result_type, progress_callback=None):
        captured["request"] = request
        captured["progress_callback"] = progress_callback
        return SdkCompleteResult(completion=Completion(values=["a"], total=1, has_more=False))

    async def complete(*_args, **_kwargs):
        captured["complete_called"] = True
        return SdkCompleteResult(completion=Completion(values=["a"], total=1, has_more=False))

    return SimpleNamespace(server_capabilities=SimpleNamespace(completions=object()), send_request=send_request, complete=complete)


@pytest.mark.asyncio
async def test_forward_completion_passes_progress_callback(monkeypatch):
    captured = {}
    _patch_upstream(monkeypatch, _send_request_session(captured))
    callback = AsyncMock()

    await CompletionService()._forward_completion_upstream(
        _FakeGateway(), PromptReference(type="ref/prompt", name="p"), {"name": "arg", "value": ""}, meta=None, progress_callback=callback
    )

    assert captured["progress_callback"] is callback
    assert "complete_called" not in captured


@pytest.mark.asyncio
async def test_forward_completion_strips_client_token(monkeypatch):
    captured = {}
    _patch_upstream(monkeypatch, _send_request_session(captured))
    callback = AsyncMock()

    await CompletionService()._forward_completion_upstream(
        _FakeGateway(), PromptReference(type="ref/prompt", name="p"), {"name": "arg", "value": ""}, meta={"progress_token": 3, "trace": "t"}, progress_callback=callback
    )

    assert captured["request"].params.model_dump(by_alias=True)["_meta"] == {"trace": "t"}


@pytest.mark.asyncio
async def test_forward_completion_token_only_meta_uses_plain_complete(monkeypatch):
    captured = {}
    _patch_upstream(monkeypatch, _send_request_session(captured))

    await CompletionService()._forward_completion_upstream(
        _FakeGateway(), PromptReference(type="ref/prompt", name="p"), {"name": "arg", "value": ""}, meta={"progress_token": 3}, progress_callback=None
    )

    assert captured == {"complete_called": True}


@pytest.mark.asyncio
async def test_handle_completion_threads_progress_callback(monkeypatch):
    callback = AsyncMock()
    seen = []

    async def fake_forward(self, gw, ref, argument, context=None, meta=None, progress_callback=None):
        seen.append(progress_callback)
        return SimpleNamespace(completion={"values": ["x"], "total": 1, "hasMore": False})

    monkeypatch.setattr(CompletionService, "_forward_completion_upstream", fake_forward)
    service = CompletionService()

    prompt = _DummyPromptForForwarding("upstream-prompt", {"properties": {}}, gateway_id="gw-1", gateway=_DummyGatewayForForwarding(), original_name="prompt")
    await service.handle_completion(_db_returning(prompt), {"ref": {"type": "ref/prompt", "name": "upstream-prompt"}, "argument": {"name": "a", "value": ""}}, progress_callback=callback)

    owner = _DummyResourceForForwarding("file://tmpl", uri_template="template://", gateway_id="gw-1", gateway=_DummyGatewayForResourceForwarding())
    await service.handle_completion(_db_resource(owner=owner), {"ref": {"type": "ref/resource", "uri": "template://"}, "argument": {"name": "a", "value": ""}}, progress_callback=callback)

    assert seen == [callback, callback]


# ---------------------------------------------------------------------------
# Virtual-server scope: completion/complete honours the caller's server
# ---------------------------------------------------------------------------

S1_ID = "11111111111111111111111111111111"
S2_ID = "22222222222222222222222222222222"
SCHEMA = {"properties": {"arg": {"name": "arg", "enum": ["red", "green"]}}}
IN_SCOPE_URI = "file://s1-doc.txt"
OUT_OF_SCOPE_URI = "file://other-server-secret-plan.txt"


def _prompt(name):
    """Build a public prompt that completes ``arg`` with an enum."""
    return DbPrompt(original_name=name, custom_name=name, custom_name_slug=name, name=name, template="x", argument_schema=SCHEMA, visibility="public", enabled=True)


def _resource(uri, template=None):
    """Build a public resource, or a public resource template when ``template`` is set."""
    return DbResource(uri=uri, uri_template=template, name=uri, text_content="t", visibility="public", enabled=True)


@pytest.fixture
def scoped_db():
    """Two virtual servers. S1 holds one template, one resource and one prompt. S2 holds the rest."""
    engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    Base.metadata.create_all(bind=engine)
    db = sessionmaker(bind=engine)()
    s1_template, s1_doc = _resource("template://s1", template="template://s1"), _resource("file://s1-doc.txt")
    s2_template, s2_doc = _resource("template://s2", template="template://s2"), _resource("file://other-server-secret-plan.txt")
    s1_prompt, s2_prompt, unattached_prompt = _prompt("s1-prompt"), _prompt("s2-prompt"), _prompt("unattached-prompt")
    db.add_all([s1_template, s1_doc, s2_template, s2_doc, s1_prompt, s2_prompt, unattached_prompt])
    db.flush()
    server_one = DbServer(id=S1_ID, name="S1", visibility="public", enabled=True)
    server_one.resources, server_one.prompts = [s1_template, s1_doc], [s1_prompt]
    server_two = DbServer(id=S2_ID, name="S2", visibility="public", enabled=True)
    server_two.resources, server_two.prompts = [s2_template, s2_doc], [s2_prompt]
    db.add_all([server_one, server_two])
    db.commit()
    try:
        yield db
    finally:
        db.close()
        engine.dispose()


def _uri_request(template, value=""):
    """Build a ref/resource completion request."""
    return {"ref": {"type": "ref/resource", "uri": template}, "argument": {"name": "uri", "value": value}}


def _prompt_request(name):
    """Build a ref/prompt completion request."""
    return {"ref": {"type": "ref/prompt", "name": name}, "argument": {"name": "arg", "value": ""}}


@pytest.mark.asyncio
async def test_resource_uri_completion_lists_only_the_connected_servers_resources(scoped_db):
    """A client on S1 does not see the resource URIs of S2."""
    result = await CompletionService().handle_completion(scoped_db, _uri_request("template://s1", "file://"), user_email="user@example.com", token_teams=[], server_id=S1_ID)

    assert result.completion["values"] == ["file://s1-doc.txt"]


@pytest.mark.asyncio
async def test_resource_uri_completion_without_a_server_still_lists_every_visible_resource(scoped_db):
    """A request with no server scope keeps the gateway-wide listing."""
    result = await CompletionService().handle_completion(scoped_db, _uri_request("template://s1", "file://"), user_email="user@example.com", token_teams=[])

    assert sorted(result.completion["values"]) == ["file://other-server-secret-plan.txt", "file://s1-doc.txt"]


@pytest.mark.asyncio
async def test_resource_template_not_on_the_connected_server_is_not_found(scoped_db):
    """A client on S1 cannot resolve a template that only S2 holds."""
    with pytest.raises(CompletionInvalidParamsError, match="Resource template not found: template://s2"):
        await CompletionService().handle_completion(scoped_db, _uri_request("template://s2"), user_email="user@example.com", token_teams=[], server_id=S1_ID)


@pytest.mark.asyncio
async def test_prompt_on_the_connected_server_completes(scoped_db):
    """A prompt attached to S1 completes for a client on S1."""
    result = await CompletionService().handle_completion(scoped_db, _prompt_request("s1-prompt"), user_email="user@example.com", token_teams=[], server_id=S1_ID)

    assert result.completion["values"] == ["red", "green"]


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["s2-prompt", "unattached-prompt"])
async def test_prompt_not_on_the_connected_server_is_not_found(scoped_db, name):
    """A prompt of another server, or of no server, is not found for a client on S1."""
    with pytest.raises(CompletionInvalidParamsError, match=f"Prompt not found: {name}"):
        await CompletionService().handle_completion(scoped_db, _prompt_request(name), user_email="user@example.com", token_teams=[], server_id=S1_ID)


@pytest.mark.asyncio
async def test_prompt_without_a_server_scope_still_resolves(scoped_db):
    """A request with no server scope keeps resolving any visible prompt."""
    result = await CompletionService().handle_completion(scoped_db, _prompt_request("s2-prompt"), user_email="user@example.com", token_teams=[])

    assert result.completion["values"] == ["red", "green"]


@pytest.mark.asyncio
async def test_admin_bypass_is_still_limited_to_the_connected_server(scoped_db):
    """Admin visibility widens the teams, not the server: an admin on S1 sees only S1."""
    result = await CompletionService().handle_completion(scoped_db, _uri_request("template://s1", "file://"), user_email="admin@example.com", token_teams=None, server_id=S1_ID)

    assert result.completion["values"] == ["file://s1-doc.txt"]


@pytest.mark.asyncio
async def test_unknown_server_fails_closed(scoped_db):
    """A server ID that matches no server finds nothing, instead of widening the search."""
    service = CompletionService()

    with pytest.raises(CompletionInvalidParamsError, match="Prompt not found"):
        await service.handle_completion(scoped_db, _prompt_request("s1-prompt"), user_email="user@example.com", token_teams=[], server_id="no-such-server")
    with pytest.raises(CompletionInvalidParamsError, match="Resource template not found"):
        await service.handle_completion(scoped_db, _uri_request("template://s1"), user_email="user@example.com", token_teams=[], server_id="no-such-server")


@pytest.mark.asyncio
async def test_server_without_other_resources_lists_no_uris(scoped_db):
    """A server that holds only a template lists no resource URIs."""
    template = _resource("docs://s3/{name}", template="docs://s3/{name}")
    scoped_db.add(template)
    scoped_db.flush()
    server = DbServer(id="33333333333333333333333333333333", name="S3", visibility="public", enabled=True)
    server.resources = [template]
    scoped_db.add(server)
    scoped_db.commit()

    result = await CompletionService().handle_completion(scoped_db, _uri_request("docs://s3/{name}", "file://"), user_email="user@example.com", token_teams=[], server_id=server.id)

    assert result.completion["values"] == []


@pytest.mark.asyncio
async def test_an_empty_server_id_means_no_server_scope(scoped_db):
    """An empty server ID is the same as none: the search stays gateway-wide."""
    result = await CompletionService().handle_completion(scoped_db, _uri_request("template://s1", "file://"), user_email="user@example.com", token_teams=[], server_id="")

    assert sorted(result.completion["values"]) == [OUT_OF_SCOPE_URI, IN_SCOPE_URI]


@pytest.mark.asyncio
async def test_server_scope_only_narrows_team_and_private_visibility(scoped_db):
    """On S1, a private or team resource stays hidden from a caller who cannot see it, and a team caller sees only its own."""
    team_doc = DbResource(uri="file://s1-team.txt", name="s1-team", text_content="t", visibility="team", team_id="team-1", owner_email="teammate@example.com", enabled=True)
    private_doc = DbResource(uri="file://s1-private.txt", name="s1-private", text_content="t", visibility="private", owner_email="owner@example.com", enabled=True)
    other_team_doc = DbResource(uri="file://s1-other-team.txt", name="s1-other", text_content="t", visibility="team", team_id="team-2", owner_email="x@example.com", enabled=True)
    scoped_db.add_all([team_doc, private_doc, other_team_doc])
    scoped_db.flush()
    server = scoped_db.get(DbServer, S1_ID)
    server.resources = [*server.resources, team_doc, private_doc, other_team_doc]
    scoped_db.commit()
    service = CompletionService()

    public_only = await service.handle_completion(scoped_db, _uri_request("template://s1", "file://s1"), user_email="user@example.com", token_teams=[], server_id=S1_ID)
    team_member = await service.handle_completion(scoped_db, _uri_request("template://s1", "file://s1"), user_email="user@example.com", token_teams=["team-1"], server_id=S1_ID)
    owner = await service.handle_completion(scoped_db, _uri_request("template://s1", "file://s1"), user_email="owner@example.com", token_teams=["team-1"], server_id=S1_ID)

    assert public_only.completion["values"] == [IN_SCOPE_URI]
    assert sorted(team_member.completion["values"]) == [IN_SCOPE_URI, "file://s1-team.txt"]
    assert sorted(owner.completion["values"]) == [IN_SCOPE_URI, "file://s1-private.txt", "file://s1-team.txt"]


@pytest.mark.asyncio
async def test_an_item_outside_the_server_is_never_forwarded_upstream(monkeypatch, scoped_db):
    """The scope check runs before the gateway forwards. An in-scope prompt and template are forwarded, and an out-of-scope one is not."""
    for model in (DbPrompt, DbResource):
        scoped_db.execute(update(model).values(gateway_id="gw-1"))
    scoped_db.commit()
    forwarded = []

    async def record_forward(self, gateway, ref, argument, context=None, **kwargs):
        forwarded.append(ref)
        return CompleteResult(completion={"values": ["from-upstream"], "total": 1, "hasMore": False})

    monkeypatch.setattr(CompletionService, "_forward_completion_upstream", record_forward)
    service = CompletionService()

    with pytest.raises(CompletionInvalidParamsError):
        await service.handle_completion(scoped_db, _prompt_request("s2-prompt"), user_email="user@example.com", token_teams=[], server_id=S1_ID)
    with pytest.raises(CompletionInvalidParamsError):
        await service.handle_completion(scoped_db, _uri_request("template://s2"), user_email="user@example.com", token_teams=[], server_id=S1_ID)
    assert forwarded == []

    await service.handle_completion(scoped_db, _prompt_request("s1-prompt"), user_email="user@example.com", token_teams=[], server_id=S1_ID)
    await service.handle_completion(scoped_db, _uri_request("template://s1"), user_email="user@example.com", token_teams=[], server_id=S1_ID)
    assert [getattr(ref, "name", None) or getattr(ref, "uri", None) for ref in forwarded] == ["s1-prompt", "template://s1"]
