# -*- coding: utf-8 -*-
"""Location: ./tests/live_gateway/a2a/test_a2a_caller_path_e2e.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Black-box checks that a task row records the entry point of the call that created it (#7809).
"""

# Third-Party
import pytest

# Local
from tests.live_gateway.a2a.test_a2a_fetch_card_e2e import gateway  # noqa: F401  # pylint: disable=unused-import
from tests.live_gateway.a2a.test_a2a_input_required_e2e import _answer, _call_tool, _request, agent_server, callers, stub_agent  # noqa: F401  # pylint: disable=unused-import

pytestmark = pytest.mark.e2e

INVOKE_BODY = {"parameters": {"query": "weather"}, "interaction_type": "query"}


def _tasks(gateway, agent_id, **params):  # noqa: F811
    """Return the task summaries of the agent, newest first."""
    listed = _request(gateway, "GET", f"/v1/a2a/{agent_id}/tasks", params={"pageSize": 100, **params})
    assert listed.status_code == 200, listed.text
    return listed.json()["tasks"]


def _paths(gateway, agent_id):  # noqa: F811
    """Return ``{task id: callerPath}`` for the agent."""
    return {task["id"]: task["metadata"].get("callerPath") for task in _tasks(gateway, agent_id)}


def _create_one_task_per_entry_point(gateway, agent_server):  # noqa: F811
    """Create a task through each entry point. Return ``{entry point: task id}``."""
    agent, server_id, tool_name = agent_server
    seen = set()

    def new_task_id():
        created = set(_paths(gateway, agent["id"])) - seen
        assert len(created) == 1, created
        seen.update(created)
        return created.pop()

    ids = {}
    assert _request(gateway, "POST", f"/a2a/{agent['name']}/invoke", json=INVOKE_BODY).status_code == 200
    ids["invoke"] = new_task_id()

    rpc = {"jsonrpc": "2.0", "id": 1, "method": "SendMessage", "params": {"message": {"role": "user", "messageId": "m-1", "parts": [{"text": "weather"}]}}}
    assert _request(gateway, "POST", f"/a2a/{agent['name']}/jsonrpc", json=rpc).status_code == 200
    ids["jsonrpc"] = new_task_id()

    assert _request(gateway, "POST", f"/v1/a2a/{agent['id']}/test", json={"query": "weather"}).status_code == 200
    ids["test"] = new_task_id()

    assert "requestState" in _call_tool(gateway, server_id, tool_name)["result"]
    ids["tool"] = new_task_id()
    return ids


def test_each_entry_point_is_recorded_and_the_list_filters_on_it(gateway, agent_server):  # noqa: F811
    """A task from the invoke route, the JSON-RPC route, the test route and a tool call each carry their own entry point."""
    agent, _, _ = agent_server

    ids = _create_one_task_per_entry_point(gateway, agent_server)

    assert _paths(gateway, agent["id"]) == {task_id: path for path, task_id in ids.items()}
    for path, task_id in ids.items():
        read = _request(gateway, "GET", f"/v1/a2a/{agent['id']}/tasks/{task_id}")
        assert read.json()["metadata"]["callerPath"] == path
        assert [task["id"] for task in _tasks(gateway, agent["id"], callerPath=path)] == [task_id]


def test_follow_up_message_does_not_change_the_entry_point(gateway, agent_server):  # noqa: F811
    """A follow-up through the task route and a retry of a tool call leave the value of the creating call."""
    agent, server_id, tool_name = agent_server
    ids = _create_one_task_per_entry_point(gateway, agent_server)

    follow_up = _request(gateway, "POST", f"/v1/a2a/{agent['id']}/tasks/{ids['test']}/messages", json={"text": "Paris"})
    assert follow_up.status_code == 200, follow_up.text
    state = _call_tool(gateway, server_id, tool_name)["result"]["requestState"]
    retried = _call_tool(gateway, server_id, tool_name, **_answer(state))["result"]
    assert retried["isError"] is False

    paths = _paths(gateway, agent["id"])
    assert paths[ids["test"]] == "test", "the task route follow-up kept the value"
    assert paths[ids["tool"]] == "tool"
    assert list(paths.values()).count("tool") == 2, "a second tool call created its own tool row, and the retry created none"


def test_unknown_entry_point_filter_is_422_and_an_empty_match_is_an_empty_list(gateway, agent_server):  # noqa: F811
    """A value outside the vocabulary is rejected. A valid value with no task returns an empty list."""
    agent, _, _ = agent_server
    assert _request(gateway, "GET", f"/v1/a2a/{agent['id']}/tasks", params={"callerPath": "bogus"}).status_code == 422
    assert _tasks(gateway, agent["id"], callerPath="tool") == []
