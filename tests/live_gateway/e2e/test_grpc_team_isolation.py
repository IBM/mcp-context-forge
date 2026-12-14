# -*- coding: utf-8 -*-
# Copyright contributors to the MCP-CONTEXT-FORGE project
# SPDX-License-Identifier: Apache-2.0
"""Location: ./tests/live_gateway/e2e/test_grpc_team_isolation.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box regression tests for gRPC management isolation and metadata masking.
"""

# Standard
from unittest.mock import patch
import uuid

# Third-Party
import httpx
import pytest

# Local
from tests.live_gateway.e2e.test_candidate_credential_handshake import _GatewayFixture, isolated_gateway  # noqa: F401  pylint: disable=unused-import
from tests.live_gateway.e2e.test_global_only_admin_permissions import _Actor, _api

pytest.importorskip("grpc")
pytest.importorskip("grpc_reflection")

pytestmark = pytest.mark.e2e


@pytest.fixture
def gateway_environment(request):
    """Enable the optional gRPC management routes in the isolated gateway."""
    return {"MCPGATEWAY_GRPC_ENABLED": "true", "MCPGATEWAY_UI_ENABLED": "true", "PERMISSION_AUDIT_ENABLED": "false", **getattr(request, "param", {})}


def _service(team_id: str, *, visibility: str = "team") -> dict:
    """Build a service payload that makes no outbound reflection request."""
    return {
        "name": f"grpc-{uuid.uuid4().hex[:8]}",
        "target": "127.0.0.1:9",
        "team_id": team_id,
        "visibility": visibility,
        "reflection_enabled": False,
        "grpc_metadata": {"authorization": "lab-metadata-value"},
    }


def test_grpc_delegate_cannot_manage_another_team(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """Reject every cross-team operation and preserve the victim's configuration."""
    actor = _Actor(isolated_gateway)
    actor.grant(["admin.grpc"], scope="team")
    victim_team = _api(actor.admin, "POST", "/teams/", json={"name": f"victim-{uuid.uuid4().hex[:8]}"})["id"]
    victim = _api(actor.admin, "POST", "/admin/grpc", json=_service(victim_team))
    assert victim["grpc_metadata"] == {"authorization": "*****"}
    service_id = victim["id"]
    with actor.client(session=True) as client:
        own = _api(client, "POST", "/admin/grpc", json=_service(actor.team_id))
        assert own["owner_email"] == actor.email
        for prefix in ("", "/v1"):
            path = f"{prefix}/admin/grpc/{service_id}"
            for method, suffix, kwargs in (
                ("GET", "", {}),
                ("PUT", "", {"json": {}}),
                ("PUT", "", {"json": {"target": "127.0.0.1:10"}}),
                ("POST", "/state?activate=false", {}),
                ("POST", "/state", {}),
                ("POST", "/reflect", {}),
                ("GET", "/methods", {}),
                ("POST", "/delete", {}),
            ):
                denied = client.request(method, path + suffix, json=kwargs.get("json"))
                assert denied.status_code == 403, (method, suffix, denied.status_code, denied.text)
                assert "lab-metadata-value" not in denied.text
            listed = _api(client, "GET", f"{prefix}/admin/grpc")["data"]
            assert service_id not in {row["id"] for row in listed}
            assert own["id"] in {row["id"] for row in listed}
        public_victim = _api(actor.admin, "PUT", f"/admin/grpc/{service_id}", json={"visibility": "public"})
        assert public_victim["visibility"] == "public"
        _api(client, "PUT", f"/admin/grpc/{service_id}", json={}, expected=(403,))
        _api(client, "POST", f"/admin/grpc/{own['id']}/state", params={"activate": False})
        updated = _api(client, "PUT", f"/admin/grpc/{own['id']}", json={"description": "authorized edit"})
        assert updated["description"] == "authorized edit"
        assert updated["grpc_metadata"] == {"authorization": "*****"}
        _api(client, "POST", f"/admin/grpc/{own['id']}/delete", expected=(204,))
    after = _api(actor.admin, "GET", f"/admin/grpc/{service_id}")
    assert after["target"] == victim["target"]
    assert after["enabled"] is True
    with actor.client() as api_client:
        _api(api_client, "PUT", f"/admin/grpc/{service_id}", json={}, expected=(403,))
    with httpx.Client(base_url=actor.base_url, timeout=30, trust_env=False) as anonymous:
        response = anonymous.put(f"/admin/grpc/{service_id}", json={})
        assert response.status_code in (401, 403)


@pytest.mark.parametrize("gateway_environment", [{"MCPGATEWAY_GRPC_ENABLED": "false"}], indirect=True)
@pytest.mark.usefixtures("gateway_environment")
def test_disabled_grpc_rejects_management(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """Keep every gRPC route unavailable when the feature is disabled."""
    admin, _token, _base_url, _key = isolated_gateway
    for method, path, kwargs in (
        ("GET", "/admin/grpc", {}),
        ("POST", "/admin/grpc", {"json": _service("unused-team")}),
        ("GET", "/admin/grpc/" + "b" * 32, {}),
        ("PUT", "/admin/grpc/" + "b" * 32, {"json": {}}),
        ("POST", "/admin/grpc/" + "b" * 32 + "/state", {}),
        ("POST", "/admin/grpc/" + "b" * 32 + "/reflect", {}),
        ("POST", "/admin/grpc/" + "b" * 32 + "/delete", {}),
        ("GET", "/admin/grpc/" + "b" * 32 + "/methods", {}),
    ):
        _api(admin, method, path, expected=(404,), **kwargs)


@pytest.mark.parametrize("mutation", ["team", "private", "delete", "reflection"])
def test_authorized_tool_invocation_keeps_working(isolated_gateway: _GatewayFixture, mutation: str) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """Allow public tool execution and revoke cached access after management changes."""
    # Standard
    from concurrent.futures import ThreadPoolExecutor

    # Third-Party
    from google.protobuf import descriptor_pb2, descriptor_pool, empty_pb2
    import grpc
    from grpc_reflection.v1alpha import reflection, reflection_pb2_grpc

    # Local
    from tests.helpers.auth import make_auth_headers, make_test_jwt

    empty_message = getattr(empty_pb2, "Empty")
    descriptor_class = getattr(descriptor_pb2, "FileDescriptorProto")
    actor = _Actor(isolated_gateway)
    actor.grant(["admin.grpc", "tools.read"], scope="team")
    received = []

    def echo(_message, context):
        """Record metadata from an authorized tool invocation."""
        received.append(dict(context.invocation_metadata()))
        return empty_message()

    descriptor = descriptor_class(name="isolation_echo.proto", package="isolation", dependency=["google/protobuf/empty.proto"])
    descriptor.service.add(name="Echo").method.add(name="Call", input_type=".google.protobuf.Empty", output_type=".google.protobuf.Empty")
    descriptor_pool.Default().AddSerializedFile(descriptor.SerializeToString())
    with ThreadPoolExecutor(max_workers=2) as executor:
        upstream = grpc.server(executor)
        handler = grpc.unary_unary_rpc_method_handler(echo, request_deserializer=empty_message.FromString, response_serializer=empty_message.SerializeToString)
        upstream.add_generic_rpc_handlers((grpc.method_handlers_generic_handler("isolation.Echo", {"Call": handler}),))
        reflection_service = reflection.ReflectionServicer(("isolation.Echo", reflection.SERVICE_NAME))
        reflection_pb2_grpc.add_ServerReflectionServicer_to_server(reflection_service, upstream)
        port = upstream.add_insecure_port("127.0.0.1:0")
        upstream.start()
        try:
            with actor.client(session=True) as manager:
                payload = _service(actor.team_id, visibility="public") | {"target": f"127.0.0.1:{port}", "reflection_enabled": True}
                service = _api(manager, "POST", "/admin/grpc", json=payload)
                assert service["method_count"] == 1
                reflected = _api(manager, "POST", f"/admin/grpc/{service['id']}/reflect")
                assert reflected["grpc_metadata"] == {"authorization": "*****"}
                tools = _api(manager, "GET", "/tools")
                tool = next(row for row in tools if row.get("grpcServiceId", row.get("grpc_service_id")) == service["id"])
            consumer = _Actor(isolated_gateway)
            consumer.grant(["tools.execute"], scope="global")
            token = make_test_jwt(consumer.email, teams=[consumer.team_id], token_use="session", secret=actor.key, algorithm="HS256", include_email_claim=True)
            with httpx.Client(base_url=actor.base_url, headers=make_auth_headers(token), timeout=30, trust_env=False) as client:
                _api(client, "PUT", f"/admin/grpc/{service['id']}", json={}, expected=(403,))
                called = _api(client, "POST", "/rpc", json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool["name"], "arguments": {}}})
                assert "error" not in called, called
                assert not called["result"].get("isError"), called
                before = len(received)
                with actor.client(session=True) as manager:
                    if mutation == "delete":
                        _api(manager, "POST", f"/admin/grpc/{service['id']}/delete", expected=(204,))
                    elif mutation == "reflection":
                        with patch.object(reflection_service, "_service_names", (reflection.SERVICE_NAME,)):
                            refreshed = _api(manager, "POST", f"/admin/grpc/{service['id']}/reflect")
                        assert refreshed["method_count"] == 0
                    else:
                        _api(manager, "PUT", f"/admin/grpc/{service['id']}", json={"visibility": mutation})
                denied = _api(client, "POST", "/rpc", json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": tool["name"], "arguments": {}}})
                assert "error" in denied or denied.get("result", {}).get("isError"), denied
                assert len(received) == before
            assert received
        finally:
            upstream.stop(0).wait()


@pytest.mark.parametrize("gateway_environment", [{"ALLOW_PUBLIC_VISIBILITY": "false"}], indirect=True)
@pytest.mark.usefixtures("gateway_environment")
def test_grpc_public_update_respects_stored_team(isolated_gateway: _GatewayFixture) -> None:  # noqa: F811  pylint: disable=redefined-outer-name
    """Reject public visibility updates for team services when platform policy disables them."""
    actor = _Actor(isolated_gateway)
    actor.grant(["admin.grpc"], scope="team")
    with actor.client(session=True) as manager:
        service = _api(manager, "POST", "/admin/grpc", json=_service(actor.team_id))
        _api(manager, "PUT", f"/admin/grpc/{service['id']}", json={"visibility": "public"}, expected=(422,))
        unchanged = _api(manager, "GET", f"/admin/grpc/{service['id']}")
        assert unchanged["visibility"] == "team"
