# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/mcp/test_prompt_render_limits_live.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Exercise prompt allocation limits through an isolated Linux gateway.
"""

# Standard
from concurrent.futures import ThreadPoolExecutor
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest

# Third-Party
import httpx

# Local
from tests.helpers.auth import make_auth_headers, make_test_jwt


@unittest.skipUnless(sys.platform.startswith("linux"), "Requires Linux prompt rendering workers")
class TestPromptRenderLimitsLive(unittest.TestCase):
    """Use a private database and small limits against a running gateway."""

    @classmethod
    def setUpClass(cls):
        """Start an isolated authenticated gateway with small render budgets."""
        cls.directory = tempfile.TemporaryDirectory()
        root = Path(__file__).resolve().parents[3]
        temporary = Path(cls.directory.name)
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
        cls.signing_key = secrets.token_urlsafe(48)
        env = {
            "PATH": os.environ["PATH"],
            "PYTHONPATH": str(root),
            "DATABASE_URL": f"sqlite:///{temporary / 'gateway.db'}",
            "CACHE_TYPE": "memory",
            "REDIS_URL": "",
            "JWT_SECRET_KEY": cls.signing_key,
            "JWT_ALGORITHM": "HS256",
            "AUTH_ENCRYPTION_SECRET": secrets.token_urlsafe(48),
            "PLATFORM_ADMIN_PASSWORD": secrets.token_urlsafe(32),
            "DEFAULT_USER_PASSWORD": secrets.token_urlsafe(32),
            "PLATFORM_ADMIN_EMAIL": "admin@example.com",
            "AUTH_REQUIRED": "true",
            "ENVIRONMENT": "development",
            "REQUIRE_USER_IN_DB": "false",
            "MCPGATEWAY_ADMIN_API_ENABLED": "true",
            "MCPGATEWAY_UI_ENABLED": "false",
            "MCPGATEWAY_A2A_ENABLED": "false",
            "LLMCHAT_ENABLED": "false",
            "PLUGINS_ENABLED": "false",
            "OBSERVABILITY_ENABLED": "false",
            "ENABLE_METRICS": "true",
            "MAX_PROMPT_SIZE": "1024",
            "PROMPT_RENDER_MAX_INTERMEDIATE_BYTES": "2048",
            "PROMPT_RENDER_MEMORY_MB": "32",
            "PROMPT_RENDER_TIMEOUT": "0.25",
            "PROMPT_RENDER_QUEUE_SIZE": "1",
            "PROMPT_RENDER_QUEUE_TIMEOUT": "0.05",
            "LOG_LEVEL": "ERROR",
            "PYTHONUNBUFFERED": "1",
        }
        cls.log_path = temporary / "gateway.log"
        cls.log = cls.log_path.open("w")
        cls.process = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "mcpgateway.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=temporary,
            env=env,
            stdout=cls.log,
            stderr=subprocess.STDOUT,
        )
        cls.addClassCleanup(cls._stop_gateway)
        cls.client = httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=15, trust_env=False)
        cls.addClassCleanup(cls.client.close)
        cls.admin = cls._headers()
        cls.reader = cls._headers(scopes={"permissions": ["prompts.read"]})
        cls.denied = cls._headers(scopes={"permissions": ["tools.read"]})
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            if cls.process.poll() is not None:
                raise AssertionError(cls.log_path.read_text()[-8000:])
            try:
                if cls.client.get("/health").status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.1)
        raise AssertionError(f"Gateway startup timed out: {cls.log_path.read_text()[-8000:]}")

    @classmethod
    def _headers(cls, **claims):
        """Create a token for the isolated gateway."""
        return make_auth_headers(make_test_jwt("admin@example.com", is_admin=True, teams=None, secret=cls.signing_key, algorithm="HS256", **claims))

    @classmethod
    def _stop_gateway(cls):
        """Stop the gateway and remove its private state."""
        cls.process.terminate()
        try:
            cls.process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            cls.process.kill()
            cls.process.wait(timeout=5)
        cls.log.close()
        cls.directory.cleanup()

    def _register(self, template, arguments=None, **extra):
        """Register a real stored prompt through the API."""
        response = self.client.post(
            "/prompts",
            headers=self.admin,
            json={"prompt": {"name": f"render-{secrets.token_hex(4)}", "template": template, "arguments": arguments or [], "visibility": "public", **extra}},
        )
        self.assertIn(response.status_code, (200, 201), response.text)
        return response.json()

    def test_filter_amplification_and_read_only_recovery(self):
        """Reject filter amplification through REST and JSON-RPC."""
        prompt = self._register("{{ 'A'|center(x|int)|replace(' ', 'B') }}", [{"name": "x", "required": True}])
        for width, expected in (("5", 200), ("20000000", 422), ("5", 200)):
            response = self.client.post(f"/prompts/{prompt['id']}", headers=self.reader, json={"x": width})
            self.assertEqual(response.status_code, expected, response.text)
        for width, success in (("20000000", False), ("5", True)):
            response = self.client.post("/rpc", headers=self.reader, json={"jsonrpc": "2.0", "id": 1, "method": "prompts/get", "params": {"name": prompt["name"], "arguments": {"x": width}}})
            payload = response.json()
            self.assertEqual("result" in payload, success, payload)
            self.assertEqual("error" in payload, not success, payload)

    def test_stored_literal_filters_and_join(self):
        """Reject valid stored templates that amplify constant values."""
        for template in ("{{ 'A'|center(20000000)|replace(' ', 'B') }}", "{{ range(100)|join(separator) }}", "{{ text|indent(x|int, true) }}"):
            prompt = self._register(template, [{"name": "separator"}, {"name": "text"}, {"name": "x"}])
            response = self.client.post(f"/prompts/{prompt['id']}", headers=self.reader, json={"separator": "A" * 100, "text": "A\nB", "x": "20000000"})
            self.assertEqual(response.status_code, 422, response.text)

    def test_retryable_capacity_timeout_and_recovery(self):
        """Return retryable REST and RPC errors through the real worker path."""
        template = "{{ range(100000)" + "|select('defined')" * 32 + "|sum }}"
        slow = self._register(template)
        normal = self._register("Hello {{ who }}", [{"name": "who"}])
        for rpc in (False, True):
            with self.subTest(rpc=rpc), ThreadPoolExecutor(max_workers=1) as executor:
                pending = executor.submit(self.client.post, f"/prompts/{slow['id']}", headers=self.reader, json={"trigger": "yes"})
                busy = None
                for _ in range(10):
                    if pending.done():
                        break
                    if rpc:
                        response = self.client.post(
                            "/rpc", headers=self.reader, json={"jsonrpc": "2.0", "id": 2, "method": "prompts/get", "params": {"name": normal["name"], "arguments": {"who": "World"}}}
                        )
                        if "error" in response.json():
                            busy = response.json()["error"]["data"]
                            break
                    else:
                        response = self.client.post(f"/prompts/{normal['id']}", headers=self.reader, json={"who": "World"})
                        if response.status_code == 503:
                            self.assertEqual(response.headers["Retry-After"], "1")
                            busy = {"http_status": response.status_code}
                            break
                self.assertIsNotNone(busy)
                self.assertEqual(busy["http_status"], 503)
                timeout = pending.result(timeout=10)
                self.assertEqual(timeout.status_code, 504, timeout.text)
            response = self.client.post(f"/prompts/{normal['id']}", headers=self.reader, json={"who": "World"})
            self.assertEqual(response.status_code, 200, response.text)
        timeout = self.client.post("/rpc", headers=self.reader, json={"jsonrpc": "2.0", "id": 3, "method": "prompts/get", "params": {"name": slow["name"], "arguments": {"trigger": "yes"}}})
        self.assertEqual(timeout.json()["error"]["data"]["http_status"], 504)
        self.assertEqual(self.client.post(f"/prompts/{normal['id']}", headers=self.reader, json={"who": "World"}).status_code, 200)
        metrics = self.client.get("/metrics/prometheus", headers=self.admin)
        self.assertEqual(metrics.status_code, 200)
        self.assertIn('prompt_render_worker_restarts_total{reason="timeout"}', metrics.text)

    def test_authentication_and_permission_denials(self):
        """Keep unauthenticated and insufficient-permission requests denied."""
        prompt = self._register("Hello {{ who }}", [{"name": "who"}])
        endpoint = f"/prompts/{prompt['id']}"
        self.assertIn(self.client.post(endpoint, json={"who": "World"}).status_code, (401, 403))
        self.assertEqual(self.client.post(endpoint, headers=self.denied, json={"who": "World"}).status_code, 403)
        response = self.client.post("/prompts", headers=self.reader, json={"prompt": {"name": "forbidden", "template": "Hello"}})
        self.assertEqual(response.status_code, 403, response.text)

    def test_wrong_team_cannot_render(self):
        """Keep team visibility filtering before prompt rendering."""
        response = self.client.post("/teams/", headers=self.admin, json={"name": f"render-team-{secrets.token_hex(4)}"})
        self.assertEqual(response.status_code, 201, response.text)
        team = response.json()
        team_id = team.get("id") or team["team"]["id"]
        prompt = self._register("Hello {{ who }}", [{"name": "who"}], visibility="team", team_id=team_id)
        response = self.client.post("/teams/", headers=self.admin, json={"name": f"other-team-{secrets.token_hex(4)}"})
        self.assertEqual(response.status_code, 201, response.text)
        other = response.json()
        other_id = other.get("id") or other["team"]["id"]
        wrong_team = make_auth_headers(make_test_jwt("admin@example.com", is_admin=True, teams=[other_id], scopes={"permissions": ["prompts.read"]}, secret=self.signing_key, algorithm="HS256"))
        response = self.client.post(f"/prompts/{prompt['id']}", headers=wrong_team, json={"who": "World"})
        self.assertIn(response.status_code, (403, 404), response.text)
