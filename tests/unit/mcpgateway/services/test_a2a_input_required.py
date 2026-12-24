# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/services/test_a2a_input_required.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

The MCP input_required result for A2A tasks that wait for the caller (#7785).
"""

# Standard
import base64
import json
from unittest.mock import patch

# Third-Party
from mcp import types
from pydantic import SecretStr
import pytest

# First-Party
from mcpgateway.services import a2a_input_required as module
from mcpgateway.services.a2a_input_required import (
    A2ARequestStateError,
    build_input_required,
    find_task_wait,
    follow_up_from_retry,
    follow_up_parameters,
    reply_text,
    request_state_available,
    REQUEST_STATE_TTL_SECONDS,
    sign_request_state,
    TaskWait,
    verify_request_state,
)

CALLER = "caller@example.com"
WAIT = TaskWait("t1", "input-required", "ctx-1", "Which city?")


def _task(state, **extra):
    return {"jsonrpc": "2.0", "id": 1, "result": {"id": "t1", "contextId": "ctx-1", "status": {"state": state, "message": {"role": "agent", "parts": [{"text": "Which city?"}]}}, **extra}}


class TestFindTaskWait:
    @pytest.mark.parametrize("state", ["input-required", "INPUT_REQUIRED", "TASK_STATE_INPUT_REQUIRED", "auth-required", "TASK_STATE_AUTH_REQUIRED"])
    def test_waiting_states_are_found_in_either_protocol_spelling(self, state):
        wait = find_task_wait(_task(state))
        assert (wait.task_id, wait.context_id, wait.message) == ("t1", "ctx-1", "Which city?")
        assert wait.state in {"input-required", "auth-required"}

    @pytest.mark.parametrize("state", ["working", "completed", "failed", "canceled", "submitted", "TASK_STATE_COMPLETED", None, ""])
    def test_other_states_are_not_waiting(self, state):
        assert find_task_wait(_task(state)) is None

    @pytest.mark.parametrize(
        "response",
        [
            None,
            "text",
            ["list"],
            {"response": "plain"},
            {"error": {"code": -1, "message": "x"}},
            {"result": "string"},
            {"result": {"status": {"state": "input-required"}}},
            {"result": {"id": 7, "status": {"state": "input-required"}}},
        ],
        ids=["none", "string", "list", "plain-response", "jsonrpc-error", "string-result", "no-task-id", "non-string-task-id"],
    )
    def test_replies_without_a_task_are_not_waiting(self, response):
        assert find_task_wait(response) is None

    def test_flat_task_with_a_top_level_state_is_found(self):
        assert find_task_wait({"id": "t9", "state": "auth-required"}).task_id == "t9"

    def test_message_text_joins_text_parts_and_skips_other_parts(self):
        reply = _task("input-required")
        reply["result"]["status"]["message"]["parts"] = [{"text": "one"}, {"data": {"x": 1}}, {"text": ""}, "odd", {"text": "two"}]
        assert find_task_wait(reply).message == "one\ntwo"


class TestRequestState:
    def test_round_trip_returns_the_task(self):
        token = sign_request_state("agent-1", WAIT, CALLER)
        assert verify_request_state(token, "agent-1", CALLER) == {"task_id": "t1", "context_id": "ctx-1", "state": "input-required"}

    def test_another_caller_is_refused(self):
        token = sign_request_state("agent-1", WAIT, CALLER)
        with pytest.raises(A2ARequestStateError, match="not issued to this caller"):
            verify_request_state(token, "agent-1", "other@example.com")

    def test_a_caller_without_an_email_cannot_use_the_state_of_a_caller_with_one(self):
        token = sign_request_state("agent-1", WAIT, CALLER)
        with pytest.raises(A2ARequestStateError, match="not issued to this caller"):
            verify_request_state(token, "agent-1", None)

    def test_a_state_signed_for_no_caller_is_refused_for_every_caller(self):
        token = sign_request_state("agent-1", WAIT, "")
        for caller in (None, "", CALLER):
            with pytest.raises(A2ARequestStateError):
                verify_request_state(token, "agent-1", caller)

    def test_another_agent_is_refused(self):
        token = sign_request_state("agent-1", WAIT, CALLER)
        with pytest.raises(A2ARequestStateError, match="not issued for this agent"):
            verify_request_state(token, "agent-2", CALLER)

    def test_an_expired_state_is_refused(self):
        token = sign_request_state("agent-1", WAIT, CALLER, now=1000)
        with pytest.raises(A2ARequestStateError, match="expired"):
            verify_request_state(token, "agent-1", CALLER, now=1000 + REQUEST_STATE_TTL_SECONDS + 1)
        assert verify_request_state(token, "agent-1", CALLER, now=1000 + REQUEST_STATE_TTL_SECONDS)["task_id"] == "t1"

    def test_a_changed_payload_is_refused(self):
        payload, signature = sign_request_state("agent-1", WAIT, CALLER).split(".")
        body = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        body["task"] = "someone-elses-task"
        forged = base64.urlsafe_b64encode(json.dumps(body, separators=(",", ":"), sort_keys=True).encode()).decode().rstrip("=")
        with pytest.raises(A2ARequestStateError, match="not valid"):
            verify_request_state(f"{forged}.{signature}", "agent-1", CALLER)

    def test_a_state_signed_with_another_key_is_refused(self):
        token = sign_request_state("agent-1", WAIT, CALLER)
        with patch.object(module, "_signing_key", return_value=b"x" * 32):
            with pytest.raises(A2ARequestStateError, match="not valid"):
                verify_request_state(token, "agent-1", CALLER)

    @pytest.mark.parametrize("token", [None, 5, "", "nodot", "a.b.c", "!!!.???", "e30.e30", [], "abc.\u00e9\u00e9", "\u00e9.abc"], ids=["none", "int", "empty", "no-dot", "three-parts", "bad-base64", "bad-signature", "list", "non-ascii-signature", "non-ascii-payload"])
    def test_malformed_state_is_refused(self, token):
        with pytest.raises(A2ARequestStateError):
            verify_request_state(token, "agent-1", CALLER)


class TestSigningKey:
    @pytest.mark.parametrize("secret", [SecretStr("fixture-signing-secret-for-tests-32b"), "fixture-signing-secret-for-tests-32b"], ids=["secret-str", "plain-str"])  # pragma: allowlist secret
    def test_key_comes_from_the_encryption_secret_in_either_type(self, secret):
        """Some deployments and tests hold the secret as a plain string, so both types sign and verify."""
        with patch.object(module.settings, "auth_encryption_secret", secret):
            token = sign_request_state("agent-1", WAIT, CALLER)
            assert verify_request_state(token, "agent-1", CALLER)["task_id"] == "t1"

    def test_a_different_secret_gives_a_different_key(self):
        with patch.object(module.settings, "auth_encryption_secret", "first-secret-for-the-signing-key-test"):  # pragma: allowlist secret
            token = sign_request_state("agent-1", WAIT, CALLER)
        with patch.object(module.settings, "auth_encryption_secret", "second-secret-for-the-signing-key-test"):  # pragma: allowlist secret
            with pytest.raises(A2ARequestStateError, match="not valid"):
                verify_request_state(token, "agent-1", CALLER)

    def test_the_jwt_secret_does_not_sign_the_state(self):
        """The state key does not depend on the JWT secret, whose default can stay unset with RS256."""
        token = sign_request_state("agent-1", WAIT, CALLER)
        with patch.object(module.settings, "jwt_secret_key", "another-jwt-secret-that-changes-nothing"):  # pragma: allowlist secret
            assert verify_request_state(token, "agent-1", CALLER)["task_id"] == "t1"

    def test_a_missing_secret_is_a_server_error_and_not_a_client_error(self):
        token = sign_request_state("agent-1", WAIT, CALLER)
        with patch.object(module, "_signing_key", side_effect=RuntimeError("no secret")):
            with pytest.raises(RuntimeError):
                verify_request_state(token, "agent-1", CALLER)


class TestRequestStateAvailable:
    def test_a_caller_with_an_email_gets_a_state_when_the_secret_is_set(self):
        with patch.object(module.settings, "auth_encryption_secret", SecretStr("a-real-secret-value-for-the-tests-0000")):  # pragma: allowlist secret
            assert request_state_available(CALLER) is True

    @pytest.mark.parametrize("caller", [None, ""])
    def test_a_caller_without_an_email_gets_no_state(self, caller):
        with patch.object(module.settings, "auth_encryption_secret", SecretStr("a-real-secret-value-for-the-tests-0000")):  # pragma: allowlist secret
            assert request_state_available(caller) is False

    def test_the_placeholder_secret_gets_no_state(self):
        with patch.object(module.settings, "auth_encryption_secret", SecretStr("__REPLACE_ME__run_init-secrets_before_starting")):  # pragma: allowlist secret
            assert request_state_available(CALLER) is False


class TestBuildInputRequired:
    def test_result_holds_the_agent_message_and_a_state_bound_to_the_caller(self):
        result = build_input_required("agent-1", WAIT, CALLER)
        question = result.input_requests["reply"]
        assert isinstance(question, types.ElicitRequest) and question.params.message == "Which city?"
        assert question.params.requested_schema["required"] == ["reply"]
        assert verify_request_state(result.request_state, "agent-1", CALLER)["task_id"] == "t1"
        assert result.result_type == "input_required"

    @pytest.mark.parametrize("state,expected", [("auth-required", "authenticate"), ("input-required", "more input")])
    def test_an_agent_message_that_is_missing_gets_a_default_prompt(self, state, expected):
        message = build_input_required("agent-1", TaskWait("t1", state, None, ""), CALLER).input_requests["reply"].params.message
        assert expected in message


class TestReplyText:
    def test_accepted_reply_is_returned(self):
        assert reply_text({"reply": types.ElicitResult(action="accept", content={"reply": "Paris"})}) == "Paris"

    @pytest.mark.parametrize("action", ["decline", "cancel"])
    def test_declined_or_cancelled_question_has_no_reply(self, action):
        assert reply_text({"reply": types.ElicitResult(action=action)}) is None

    @pytest.mark.parametrize("value", [None, "", "   ", 5, ["x"]])
    def test_blank_or_non_text_reply_is_refused(self, value):
        assert reply_text({"reply": {"action": "accept", "content": {"reply": value}}}) is None

    @pytest.mark.parametrize("responses", [None, {}, {"other": {"action": "accept", "content": {"reply": "x"}}}, "text", {"reply": "text"}])
    def test_missing_or_misplaced_response_is_refused(self, responses):
        assert reply_text(responses) is None


class TestFollowUpParameters:
    def test_gateway_sets_the_identity_fields_from_the_verified_state(self):
        message = follow_up_parameters({"task_id": "t1", "context_id": "ctx-1"}, "Paris")["message"]
        assert (message["taskId"], message["contextId"], message["role"], message["parts"]) == ("t1", "ctx-1", "user", [{"text": "Paris"}])
        assert message["messageId"].startswith("contextforge-")

    def test_context_is_left_out_when_the_task_has_none(self):
        assert "contextId" not in follow_up_parameters({"task_id": "t1", "context_id": None}, "x")["message"]


class TestFollowUpFromRetry:
    def test_a_valid_retry_returns_the_parameters_and_the_verified_state(self):
        token = sign_request_state("agent-1", WAIT, CALLER)

        parameters, state = follow_up_from_retry(token, "agent-1", CALLER, "Paris")

        assert parameters["message"]["taskId"] == "t1" and parameters["message"]["parts"] == [{"text": "Paris"}]
        assert state["task_id"] == "t1"

    @pytest.mark.parametrize("reply", [None, "", "   "])
    def test_a_retry_without_a_reply_is_refused(self, reply):
        token = sign_request_state("agent-1", WAIT, CALLER)
        with pytest.raises(A2ARequestStateError, match="reply is required"):
            follow_up_from_retry(token, "agent-1", CALLER, reply)

    def test_a_state_for_another_caller_is_refused(self):
        token = sign_request_state("agent-1", WAIT, CALLER)
        with pytest.raises(A2ARequestStateError, match="not issued to this caller"):
            follow_up_from_retry(token, "agent-1", "other@example.com", "Paris")


class TestWrappedTask:
    def test_an_a2a_1_result_that_wraps_the_task_is_found(self):
        reply = {"jsonrpc": "2.0", "id": 1, "result": {"task": {"id": "t1", "contextId": "ctx-1", "status": {"state": "TASK_STATE_INPUT_REQUIRED", "message": {"parts": [{"text": "Which city?"}]}}}}}

        wait = find_task_wait(reply)

        assert (wait.task_id, wait.state, wait.context_id, wait.message) == ("t1", "input-required", "ctx-1", "Which city?")
