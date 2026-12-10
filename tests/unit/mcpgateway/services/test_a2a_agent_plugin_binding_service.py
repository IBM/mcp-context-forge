# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_agent_plugin_binding_service.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for A2AAgentPluginBindingService.

Tests cover:
    - _to_response: ORM → Pydantic conversion helper
    - upsert_binding: insert path, update path, idempotency
    - list_bindings: unfiltered and team-filtered
    - get_bindings_for_agent: standalone function, wildcard vs exact match
    - delete_binding: success, not-found error, forbidden error
    - delete_bindings_by_reference: success, scoped-by-team
"""

# Standard
from datetime import datetime, timezone
from unittest.mock import MagicMock

# Third-Party
import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# First-Party
from mcpgateway.db import A2AAgentPluginBinding, Base
from mcpgateway.schemas import A2AAgentPluginBindingMode, A2AAgentPluginBindingResponse, PluginBindingMode
from mcpgateway.services.a2a_agent_plugin_binding_service import (
    A2AAgentPluginBindingForbiddenError,
    A2AAgentPluginBindingNotFoundError,
    A2AAgentPluginBindingService,
    _known_plugin_identifiers,
    get_bindings_for_agent,
)


@pytest.mark.parametrize("change", ["name", "team", "replacement", "remove"])
def test_scoped_deletion_revalidates_current_binding(db_session, change):
    """Keep the replacement or changed record after a stale authorization."""
    service = A2AAgentPluginBindingService()
    email = "owner@example.com"
    initial = service.upsert_binding(db_session, "team-a", "*", "OutputLengthGuardPlugin", "enforce", 50, {}, None, email)
    target = service.get_scoped_binding_target(db_session, initial.id, {"team-a"})
    assert target is not None
    row = db_session.get(A2AAgentPluginBinding, initial.id)
    if change == "name":
        row.agent_name = "new-agent"
    elif change == "team":
        row.team_id = "team-b"
    else:
        db_session.delete(row)
        db_session.flush()
        if change == "replacement":
            service.upsert_binding(db_session, "team-a", "*", "OutputLengthGuardPlugin", "enforce", 50, {}, None, email)
    db_session.flush()
    db_session.expire_all()
    previous_rows = service.list_bindings(db_session)
    with pytest.raises(A2AAgentPluginBindingForbiddenError):
        service.delete_scoped_binding(db_session, target, {"team-a", "team-b"}, email)
    assert service.list_bindings(db_session) == previous_rows


def _make_binding(
    id_="binding-001",
    team_id="team-a",
    agent_name="agent_x",
    plugin_id="OutputLengthGuardPlugin",
    mode="enforce",
    priority=50,
    config=None,
    on_error=None,
    binding_reference_id=None,
    created_by="admin@example.com",
    updated_by="admin@example.com",
):
    b = MagicMock()
    b.id = id_
    b.team_id = team_id
    b.agent_name = agent_name
    b.plugin_id = plugin_id
    b.mode = mode
    b.priority = priority
    b.config = config if config is not None else {"enabled": True}
    b.on_error = on_error
    b.binding_reference_id = binding_reference_id
    b.created_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
    b.created_by = created_by
    b.updated_at = datetime(2026, 1, 2, tzinfo=timezone.utc)
    b.updated_by = updated_by
    return b


@pytest.fixture
def db_session():
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(bind=engine)
    TestSession = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    session = TestSession()
    try:
        yield session
    finally:
        session.close()
        engine.dispose()


@pytest.fixture
def service():
    return A2AAgentPluginBindingService()


@pytest.fixture(autouse=True)
def _fail_open_plugin_catalog(request, monkeypatch):
    """Keep upsert tests independent of the process-wide plugin catalog.

    Tests that exercise the real catalog lookup opt out by class name.
    """
    if getattr(request, "cls", None) is not None and request.cls.__name__ == "TestKnownPluginIdentifiers":
        yield
        return
    monkeypatch.setattr(
        "mcpgateway.services.a2a_agent_plugin_binding_service._known_plugin_identifiers",
        lambda: None,
    )
    yield


class TestToResponse:
    def test_converts_orm_to_pydantic(self):
        binding = _make_binding()
        result = A2AAgentPluginBindingService._to_response(binding)
        assert isinstance(result, A2AAgentPluginBindingResponse)
        assert result.id == "binding-001"
        assert result.team_id == "team-a"
        assert result.agent_name == "agent_x"
        assert result.plugin_id == "OutputLengthGuardPlugin"
        assert result.mode == "enforce"
        assert result.priority == 50
        assert result.config == {"enabled": True}
        assert result.on_error is None
        assert result.binding_reference_id is None
        assert result.created_by == "admin@example.com"
        assert result.updated_by == "admin@example.com"

    def test_converts_with_optional_fields(self):
        binding = _make_binding(
            on_error="fail",
            binding_reference_id="ext-123",
        )
        result = A2AAgentPluginBindingService._to_response(binding)
        assert result.on_error == "fail"
        assert result.binding_reference_id == "ext-123"


class TestUpsertBinding:
    def test_inserts_new_binding(self, service, db_session):
        result = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={"enabled": True},
            on_error=None,
            caller_email="admin@example.com",
        )
        assert result.team_id == "team-a"
        assert result.agent_name == "agent_x"
        assert result.plugin_id == "OutputLengthGuardPlugin"
        assert result.mode == "enforce"
        assert result.priority == 50
        assert result.created_by == "admin@example.com"
        assert result.updated_by == "admin@example.com"
        assert result.id is not None

    def test_upsert_updates_existing(self, service, db_session):
        result1 = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={"enabled": True},
            on_error=None,
            caller_email="admin@example.com",
        )
        original_id = result1.id

        result2 = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="permissive",
            priority=99,
            config={"enabled": True, "max_chars": 500},
            on_error=None,
            caller_email="updater@example.com",
        )
        assert result2.id == original_id
        assert result2.mode == "permissive"
        assert result2.priority == 99
        assert result2.config["max_chars"] == 500
        assert result2.updated_by == "updater@example.com"

    def test_upsert_idempotent_same_data(self, service, db_session):
        result1 = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={"enabled": True},
            on_error=None,
            caller_email="admin@example.com",
        )
        result2 = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={"enabled": True},
            on_error=None,
            caller_email="admin@example.com",
        )
        assert result2.id == result1.id

    def test_upsert_ownership_transfer_warning(self, service, db_session):
        """Changing binding_reference_id on an existing binding logs a warning."""
        result = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
            binding_reference_id="ref-old",
        )
        updated = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
            binding_reference_id="ref-new",
        )
        assert updated.id == result.id
        assert updated.binding_reference_id == "ref-new"

    def test_inserts_wildcard_agent(self, service, db_session):
        result = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="*",
            plugin_id="RateLimiterPlugin",
            mode="permissive",
            priority=10,
            config={"by_user": "60/m"},
            on_error=None,
            caller_email="admin@example.com",
        )
        assert result.agent_name == "*"
        assert result.plugin_id == "RateLimiterPlugin"

    def test_spaces_in_agent_name_stored_as_is(self, service, db_session):
        result = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        assert result.agent_name == ""

    def test_spaces_in_plugin_id_stored_as_is(self, service, db_session):
        result = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        assert result.plugin_id == ""

    @pytest.mark.parametrize(
        "team_id,agent_name,plugin_id,mode,priority,config,on_error,caller_email",
        [
            ("", "agent_x", "OutputLengthGuardPlugin", "enforce", 50, {}, None, "admin@example.com"),
        ],
    )
    def test_empty_team_id_stored_as_is(self, service, db_session, team_id, agent_name, plugin_id, mode, priority, config, on_error, caller_email):
        result = service.upsert_binding(
            db=db_session,
            team_id=team_id,
            agent_name=agent_name,
            plugin_id=plugin_id,
            mode=mode,
            priority=priority,
            config=config,
            on_error=on_error,
            caller_email=caller_email,
        )
        assert result.team_id == ""

    def test_empty_plugin_id_stored_as_is(self, service, db_session):
        result = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        assert result.plugin_id == ""

    def test_unknown_plugin_id_rejected_when_catalog_available(self, service, db_session, monkeypatch):
        """Unknown plugin_id must not be stored when the plugin catalog can be consulted (#7590)."""
        monkeypatch.setattr(
            "mcpgateway.services.a2a_agent_plugin_binding_service._known_plugin_identifiers",
            lambda: {"OutputLengthGuardPlugin", "RateLimiterPlugin"},
        )
        with pytest.raises(ValueError, match="Unknown plugin_id"):
            service.upsert_binding(
                db=db_session,
                team_id="team-a",
                agent_name="agent_x",
                plugin_id="NotALoadedPlugin",
                mode="enforce",
                priority=50,
                config={},
                on_error=None,
                caller_email="admin@example.com",
            )
        assert service.list_bindings(db_session, team_id="team-a")[0] == []

    def test_known_plugin_id_accepted_when_catalog_available(self, service, db_session, monkeypatch):
        monkeypatch.setattr(
            "mcpgateway.services.a2a_agent_plugin_binding_service._known_plugin_identifiers",
            lambda: {"OutputLengthGuardPlugin"},
        )
        result = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="permissive",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        assert result.plugin_id == "OutputLengthGuardPlugin"
        assert result.mode == "permissive"

    def test_existing_binding_can_be_updated_after_plugin_unloaded(self, service, db_session, monkeypatch):
        """A binding whose plugin left the catalog can still be disabled or retuned."""
        monkeypatch.setattr(
            "mcpgateway.services.a2a_agent_plugin_binding_service._known_plugin_identifiers",
            lambda: {"OutputLengthGuardPlugin"},
        )
        created = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )

        def catalog_without_plugin() -> set[str]:
            return set()

        monkeypatch.setattr(
            "mcpgateway.services.a2a_agent_plugin_binding_service._known_plugin_identifiers",
            catalog_without_plugin,
        )
        updated = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="disabled",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        assert updated.id == created.id
        assert updated.mode == "disabled"

        with pytest.raises(ValueError, match="Unknown plugin_id"):
            service.upsert_binding(
                db=db_session,
                team_id="team-a",
                agent_name="agent_new",
                plugin_id="OutputLengthGuardPlugin",
                mode="disabled",
                priority=50,
                config={},
                on_error=None,
                caller_email="admin@example.com",
            )

    def test_upsert_accepts_enum_mode_and_stores_string(self, service, db_session):
        """A PluginBindingMode / A2A enum member is stored as a plain string."""
        # First-Party
        from mcpgateway.db import A2AAgentPluginBinding

        result = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode=PluginBindingMode.PERMISSIVE,
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        assert result.mode == "permissive"
        assert isinstance(result.mode, str)
        row = db_session.query(A2AAgentPluginBinding).filter_by(id=result.id).one()
        assert row.mode == "permissive"
        assert type(row.mode) is str

    @pytest.mark.parametrize("mode", list(A2AAgentPluginBindingMode))
    def test_stored_modes_map_to_runtime_overrides(self, service, db_session, mode):
        """Every accepted A2A mode maps to a non-None runtime plugin mode."""
        # First-Party
        from mcpgateway.db import A2AAgentPluginBinding
        from mcpgateway.plugins.gateway_plugin_manager import TenantPluginManagerFactory

        result = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode=mode,
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        row = db_session.query(A2AAgentPluginBinding).filter_by(id=result.id).one()
        overrides = TenantPluginManagerFactory._bindings_to_overrides([row])
        assert overrides is not None
        assert len(overrides) == 1
        assert overrides[0].mode is not None

    def test_unmapped_stored_mode_warns_and_sets_none(self, caplog):
        """Legacy unmapped rows keep running with mode=None and emit a warning."""
        # Standard
        import logging

        # First-Party
        from mcpgateway.plugins.gateway_plugin_manager import TenantPluginManagerFactory

        binding = MagicMock()
        binding.plugin_id = "OutputLengthGuardPlugin"
        binding.mode = "sequential"
        binding.config = {}
        binding.priority = 50
        binding.on_error = None
        with caplog.at_level(logging.WARNING, logger="mcpgateway.plugins.gateway_plugin_manager"):
            overrides = TenantPluginManagerFactory._bindings_to_overrides([binding])
        assert overrides is not None
        assert overrides[0].mode is None
        assert "unmapped mode" in caplog.text


class TestListBindings:
    def test_filter_by_agent_name(self, service, db_session):
        for name in ("agent_a", "agent_b", "*"):
            service.upsert_binding(
                db=db_session,
                team_id="team-a",
                agent_name=name,
                plugin_id="OutputLengthGuardPlugin",
                mode="enforce",
                priority=50,
                config={},
                on_error=None,
                caller_email="admin@example.com",
            )
        result, total = service.list_bindings(db_session, agent_name="agent_a")
        assert [b.agent_name for b in result] == ["agent_a"]
        assert total == 1

    def test_list_all_when_empty(self, service, db_session):
        result, total = service.list_bindings(db_session)
        assert result == []
        assert total == 0

    def test_list_all(self, service, db_session):
        for i in range(3):
            service.upsert_binding(
                db=db_session,
                team_id="team-a",
                agent_name=f"agent_{i}",
                plugin_id="OutputLengthGuardPlugin",
                mode="enforce",
                priority=50,
                config={},
                on_error=None,
                caller_email="admin@example.com",
            )
        result, total = service.list_bindings(db_session)
        assert len(result) == 3
        assert total == 3

    def test_filter_by_team(self, service, db_session):
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        service.upsert_binding(
            db=db_session,
            team_id="team-b",
            agent_name="agent_y",
            plugin_id="RateLimiterPlugin",
            mode="permissive",
            priority=30,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        result_a, total_a = service.list_bindings(db_session, team_id="team-a")
        assert len(result_a) == 1
        assert total_a == 1
        assert result_a[0].team_id == "team-a"

        result_b, total_b = service.list_bindings(db_session, team_id="team-b")
        assert len(result_b) == 1
        assert total_b == 1
        assert result_b[0].team_id == "team-b"

        result_c, total_c = service.list_bindings(db_session, team_id="team-c")
        assert len(result_c) == 0
        assert total_c == 0

    def test_filter_by_reference_id(self, service, db_session):
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
            binding_reference_id="ref-001",
        )
        service.upsert_binding(
            db=db_session,
            team_id="team-b",
            agent_name="agent_y",
            plugin_id="RateLimiterPlugin",
            mode="permissive",
            priority=30,
            config={},
            on_error=None,
            caller_email="admin@example.com",
            binding_reference_id="ref-002",
        )
        result, total = service.list_bindings(db_session, binding_reference_id="ref-001")
        assert len(result) == 1
        assert total == 1
        assert result[0].team_id == "team-a"

        result_empty, total_empty = service.list_bindings(db_session, binding_reference_id="ref-nope")
        assert len(result_empty) == 0
        assert total_empty == 0

    def test_binding_reference_takes_precedence_over_team(self, service, db_session):
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
            binding_reference_id="ref-global",
        )
        result, total = service.list_bindings(db_session, team_id="team-nope", binding_reference_id="ref-global")
        assert len(result) == 1
        assert total == 1
        assert result[0].team_id == "team-a"

    def test_list_bindings_filters_by_allowed_teams(self, service, db_session):
        """Verify that allowed_teams parameter filters results at SQL level."""
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_a",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        service.upsert_binding(
            db=db_session,
            team_id="team-b",
            agent_name="agent_b",
            plugin_id="RateLimiterPlugin",
            mode="permissive",
            priority=30,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        service.upsert_binding(
            db=db_session,
            team_id="team-c",
            agent_name="agent_c",
            plugin_id="SecretsDetection",
            mode="enforce",
            priority=40,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )

        # Query with allowed_teams={"team-a", "team-c"}
        result, total = service.list_bindings(db_session, allowed_teams={"team-a", "team-c"})

        assert len(result) == 2
        assert total == 2
        team_ids = {r.team_id for r in result}
        assert team_ids == {"team-a", "team-c"}
        # team-b should not be in results
        assert "team-b" not in team_ids

    def test_list_bindings_admin_bypass_sees_all_teams(self, service, db_session):
        """Verify that allowed_teams=None (admin bypass) returns all bindings."""
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_a",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        service.upsert_binding(
            db=db_session,
            team_id="team-b",
            agent_name="agent_b",
            plugin_id="RateLimiterPlugin",
            mode="permissive",
            priority=30,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )

        # Admin bypass: allowed_teams=None should see all teams
        result, total = service.list_bindings(db_session, allowed_teams=None)

        assert len(result) == 2
        assert total == 2
        team_ids = {r.team_id for r in result}
        assert team_ids == {"team-a", "team-b"}

    def test_list_bindings_empty_allowed_teams_returns_nothing(self, service, db_session):
        """Verify that allowed_teams=set() (empty set) returns no bindings."""
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_a",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )

        # Empty allowed_teams should return nothing (public-only caller)
        result, total = service.list_bindings(db_session, allowed_teams=set())

        assert len(result) == 0
        assert total == 0

    def test_list_bindings_with_team_id_and_allowed_teams(self, service, db_session):
        """Verify that both team_id and allowed_teams filters work together."""
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_a",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        service.upsert_binding(
            db=db_session,
            team_id="team-b",
            agent_name="agent_b",
            plugin_id="RateLimiterPlugin",
            mode="permissive",
            priority=30,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )

        # Request team-b but only allowed to see team-a
        result, total = service.list_bindings(db_session, team_id="team-b", allowed_teams={"team-a"})

        # Should return empty because team-b is not in allowed_teams
        assert len(result) == 0
        assert total == 0


class TestGetBindingsForAgent:
    def test_exact_match(self, service, db_session):
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        result = get_bindings_for_agent(db_session, "team-a", "agent_x")
        assert len(result) == 1
        assert result[0].plugin_id == "OutputLengthGuardPlugin"

    def test_prefers_exact_over_wildcard(self, service, db_session):
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="*",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=10,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="permissive",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        result = get_bindings_for_agent(db_session, "team-a", "agent_x")
        assert len(result) == 1
        assert result[0].mode == "permissive"

    def test_wildcard_used_when_no_exact_match(self, service, db_session):
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="*",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=10,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        result = get_bindings_for_agent(db_session, "team-a", "agent_unknown")
        assert len(result) == 1
        assert result[0].agent_name == "*"

    def test_returns_empty_for_unknown_team(self, service, db_session):
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        result = get_bindings_for_agent(db_session, "team-unknown", "agent_x")
        assert len(result) == 0


class TestDeleteBinding:
    def test_delete_success(self, service, db_session):
        b = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        result = service.delete_binding(db_session, b.id)
        assert result.id == b.id
        remaining, total = service.list_bindings(db_session, team_id="team-a")
        assert remaining == []
        assert total == 0

    def test_delete_not_found(self, service, db_session):
        with pytest.raises(A2AAgentPluginBindingNotFoundError, match="not found"):
            service.delete_binding(db_session, "nonexistent-id")

    def test_delete_forbidden(self, service, db_session):
        b = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        with pytest.raises(A2AAgentPluginBindingForbiddenError, match="Not authorized"):
            service.delete_binding(db_session, b.id, allowed_teams={"team-b"})

    def test_delete_allowed_teams_none_bypass(self, service, db_session):
        b = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        result = service.delete_binding(db_session, b.id, allowed_teams=None)
        assert result.id == b.id


class TestDeleteBindingsByReference:
    def test_delete_by_reference(self, service, db_session):
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
            binding_reference_id="ref-001",
        )
        service.upsert_binding(
            db=db_session,
            team_id="team-b",
            agent_name="agent_y",
            plugin_id="RateLimiterPlugin",
            mode="permissive",
            priority=30,
            config={},
            on_error=None,
            caller_email="admin@example.com",
            binding_reference_id="ref-001",
        )
        deleted = service.delete_bindings_by_reference(db_session, "ref-001")
        assert len(deleted) == 2
        remaining, total = service.list_bindings(db_session)
        assert remaining == []
        assert total == 0

    def test_delete_by_reference_scoped(self, service, db_session):
        service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="OutputLengthGuardPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
            binding_reference_id="ref-001",
        )
        service.upsert_binding(
            db=db_session,
            team_id="team-b",
            agent_name="agent_y",
            plugin_id="RateLimiterPlugin",
            mode="permissive",
            priority=30,
            config={},
            on_error=None,
            caller_email="admin@example.com",
            binding_reference_id="ref-001",
        )
        deleted = service.delete_bindings_by_reference(db_session, "ref-001", allowed_teams={"team-a"})
        assert len(deleted) == 1
        assert deleted[0].team_id == "team-a"

        remaining, total = service.list_bindings(db_session)
        assert len(remaining) == 1
        assert total == 1
        assert remaining[0].team_id == "team-b"

    def test_delete_by_reference_nonexistent(self, service, db_session):
        deleted = service.delete_bindings_by_reference(db_session, "ref-nonexistent")
        assert deleted == []


class TestKnownPluginIdentifiers:
    """Catalog lookup used to reject unknown plugin_id values (#7590)."""

    def test_returns_none_when_plugin_manager_is_none(self, monkeypatch):
        """Validation is skipped when plugins are disabled or the manager is unset."""
        plugin_service = MagicMock()
        plugin_service.get_plugin_manager.return_value = None
        monkeypatch.setattr("mcpgateway.services.plugin_service.get_plugin_service", lambda: plugin_service)
        assert _known_plugin_identifiers() is None

    def test_stores_unknown_plugin_id_when_manager_is_none(self, service, db_session, monkeypatch):
        """Fail-open: an unknown plugin_id is stored when the catalog cannot be consulted."""
        plugin_service = MagicMock()
        plugin_service.get_plugin_manager.return_value = None
        monkeypatch.setattr("mcpgateway.services.plugin_service.get_plugin_service", lambda: plugin_service)
        result = service.upsert_binding(
            db=db_session,
            team_id="team-a",
            agent_name="agent_x",
            plugin_id="NotALoadedPlugin",
            mode="enforce",
            priority=50,
            config={},
            on_error=None,
            caller_email="admin@example.com",
        )
        assert result.plugin_id == "NotALoadedPlugin"
        bindings, total = service.list_bindings(db_session, team_id="team-a")
        assert total == 1
        assert bindings[0].plugin_id == "NotALoadedPlugin"

    def test_collects_only_plugin_names(self, monkeypatch):
        """Only the configured plugin name is accepted; kind and class suffix are ignored."""
        plugin_service = MagicMock()
        plugin_service.get_plugin_manager.return_value = object()
        plugin_service.get_all_plugins.return_value = [
            {"name": "OutputLengthGuardPlugin", "kind": "mcpgateway.plugins.output_length.OutputLengthGuard"},
            {"name": "", "kind": ""},
            {"name": 123, "kind": None},
            {"name": "RateLimiterPlugin", "kind": "RateLimiterPlugin"},
        ]
        monkeypatch.setattr("mcpgateway.services.plugin_service.get_plugin_service", lambda: plugin_service)

        assert _known_plugin_identifiers() == {"OutputLengthGuardPlugin", "RateLimiterPlugin"}
