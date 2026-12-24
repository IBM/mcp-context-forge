# -*- coding: utf-8 -*-
"""Location: ./tests/unit/mcpgateway/test_schemas.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Tests for the MCP types module.
This module contains tests for the various MCP protocol type definitions
defined in the models.py module.
"""

# Standard
from datetime import datetime, timedelta, timezone
import json
import os
from unittest.mock import Mock, patch

# Third-Party
from pydantic import ValidationError
import pytest

# First-Party
from mcpgateway.common.models import (
    ClientCapabilities,
    CreateMessageResult,
    ImageContent,
    Implementation,
    InitializeRequest,
    InitializeResult,
    ListResourceTemplatesResult,
    LogLevel,
    Message,
    ModelHint,
    ModelPreferences,
    PromptArgument,
    PromptReference,
    PromptResult,
    Resource,
    ResourceContent,
    ResourceReference,
    ResourceTemplate,
    Role,
    Root,
    SamplingMessage,
    ServerCapabilities,
    TextContent,
    Tool,
    ToolResult,
)


def test_root_create_rejects_unknown_fields():
    from mcpgateway.schemas import RootCreate

    with pytest.raises(ValidationError) as excinfo:
        RootCreate(uri="https://example.com/root", unexpected=True)

    assert excinfo.value.errors()[0]["type"] == "extra_forbidden"


from mcpgateway.common.validators import SecurityValidator
from mcpgateway.schemas import (
    AdminGatewayCreate,
    AdminToolCreate,
    EventMessage,
    GatewayImpactPreview,
    GatewayRefreshResponse,
    ListFilters,
    PromptCreate,
    PromptMetrics,
    PromptRead,
    PromptUpdate,
    ResourceCreate,
    ResourceMetrics,
    ResourceRead,
    ResourceUpdate,
    ServerCreate,
    ServerInterfaceRead,
    ServerMetrics,
    ServerRead,
    ServerUpdate,
    StatusToggleRequest,
    StatusToggleResponse,
    TeamCreateRequest,
    TeamUpdateRequest,
    ToolCreate,
    ToolPreviewRequest,
    ToolRead,
    ToolUpdate,
)

PROTOCOL_VERSION = os.getenv("PROTOCOL_VERSION", "2025-03-26")


class TestMCPTypes:
    """Test suite for MCP protocol types."""

    def test_role_enum(self):
        """Test Role enum values."""
        assert Role.ASSISTANT == "assistant"
        assert Role.USER == "user"

    def test_log_level_enum(self):
        """Test LogLevel enum values."""
        assert LogLevel.DEBUG == "debug"
        assert LogLevel.INFO == "info"
        assert LogLevel.NOTICE == "notice"
        assert LogLevel.WARNING == "warning"
        assert LogLevel.ERROR == "error"
        assert LogLevel.CRITICAL == "critical"
        assert LogLevel.ALERT == "alert"
        assert LogLevel.EMERGENCY == "emergency"

    def test_text_content(self):
        """Test TextContent model."""
        content = TextContent(type="text", text="Hello, world!")
        assert content.type == "text"
        assert content.text == "Hello, world!"

        # Test serialization
        json_str = content.model_dump_json()
        loaded = json.loads(json_str)
        assert loaded["type"] == "text"
        assert loaded["text"] == "Hello, world!"

        # Test missing required field
        with pytest.raises(ValidationError):
            TextContent(type="text")

    def test_image_content(self):
        """Test ImageContent model."""
        # ImageContent now uses base64-encoded string per MCP spec
        # Standard
        import base64

        binary_data = b"binary_image_data"
        base64_data = base64.b64encode(binary_data).decode("utf-8")

        content = ImageContent(
            type="image",
            data=base64_data,
            mime_type="image/png",
        )
        assert content.type == "image"
        assert content.data == base64_data
        assert content.mime_type == "image/png"

        # Test validation errors
        with pytest.raises(ValidationError):
            ImageContent(type="image", data="data")  # Missing mime_type

    def test_resource_content(self):
        """Test ResourceContent model."""
        # Text resource
        text_resource = ResourceContent(
            type="resource",
            id="res1",
            uri="file:///example.txt",
            mime_type="text/plain",
            text="Example content",
        )
        assert text_resource.type == "resource"
        assert text_resource.uri == "file:///example.txt"
        assert text_resource.mime_type == "text/plain"
        assert text_resource.text == "Example content"
        assert text_resource.blob is None

        # Binary resource
        binary_resource = ResourceContent(
            type="resource",
            id="res2",
            uri="file:///example.bin",
            mime_type="application/octet-stream",
            blob=b"binary_data",
        )
        assert binary_resource.type == "resource"
        assert binary_resource.uri == "file:///example.bin"
        assert binary_resource.mime_type == "application/octet-stream"
        assert binary_resource.text is None
        assert binary_resource.blob == b"binary_data"

        # Minimal required fields
        minimal = ResourceContent(
            type="resource",
            id="res3",
            uri="file:///example",
        )
        assert minimal.type == "resource"
        assert minimal.uri == "file:///example"
        assert minimal.mime_type is None
        assert minimal.text is None
        assert minimal.blob is None

    def test_resource_content_serializes_mcp_mime_type_alias(self):
        """ResourceContent must serialize MIME type using MCP's camelCase field."""
        resource = ResourceContent(
            type="resource",
            id="res1",
            uri="file:///example.txt",
            mime_type="text/plain",
            text="Example content",
        )

        payload = resource.model_dump(by_alias=True, exclude_none=True)

        assert payload["mimeType"] == "text/plain"
        assert "mime_type" not in payload

    def test_message(self):
        """Test Message model with different content types."""
        text_message = Message(
            role=Role.USER,
            content=TextContent(type="text", text="Hello, world!"),
        )
        assert text_message.role == Role.USER
        assert text_message.content.type == "text"
        assert text_message.content.text == "Hello, world!"

        # ImageContent now uses base64-encoded string per MCP spec
        # Standard
        import base64

        binary_data = b"binary_image_data"
        base64_data = base64.b64encode(binary_data).decode("utf-8")

        image_message = Message(
            role=Role.ASSISTANT,
            content=ImageContent(
                type="image",
                data=base64_data,
                mime_type="image/png",
            ),
        )
        assert image_message.role == Role.ASSISTANT
        assert image_message.content.type == "image"
        assert image_message.content.data == base64_data

    def test_prompt_argument(self):
        """Test PromptArgument model."""
        # Full argument
        arg = PromptArgument(
            name="language",
            description="Programming language",
            required=True,
        )
        assert arg.name == "language"
        assert arg.description == "Programming language"
        assert arg.required is True

        # Minimal argument
        minimal = PromptArgument(name="limit")
        assert minimal.name == "limit"
        assert minimal.description is None
        assert minimal.required is False

    def test_prompt_result(self):
        """Test PromptResult model."""
        result = PromptResult(
            messages=[
                Message(
                    role=Role.USER,
                    content=TextContent(type="text", text="Hello, world!"),
                ),
                Message(
                    role=Role.ASSISTANT,
                    content=TextContent(type="text", text="Hi there!"),
                ),
            ],
            description="Example prompt result",
        )
        assert len(result.messages) == 2
        assert result.messages[0].role == Role.USER
        assert result.messages[1].role == Role.ASSISTANT
        assert result.description == "Example prompt result"

        # Test with minimal fields
        minimal = PromptResult(
            messages=[
                Message(
                    role=Role.USER,
                    content=TextContent(type="text", text="Query"),
                ),
            ],
        )
        assert len(minimal.messages) == 1
        assert minimal.description is None

    def test_tool_result(self):
        """Test ToolResult model."""
        result = ToolResult(
            content=[
                TextContent(type="text", text="Result data"),
                ImageContent(
                    type="image",
                    data=b"image_data",
                    mime_type="image/jpeg",
                ),
            ],
            is_error=False,
        )
        assert len(result.content) == 2
        assert result.content[0].type == "text"
        assert result.content[1].type == "image"
        assert result.is_error is False

        # Test error result
        error_result = ToolResult(
            content=[TextContent(type="text", text="Error message")],
            is_error=True,
        )
        assert len(error_result.content) == 1
        assert error_result.is_error is True

    def test_resource(self):
        """Test Resource model."""
        resource = Resource(
            uri="file:///example.txt",
            name="Example Resource",
            description="An example resource",
            mime_type="text/plain",
            size=1024,
        )
        assert resource.uri == "file:///example.txt"
        assert resource.name == "Example Resource"
        assert resource.description == "An example resource"
        assert resource.mime_type == "text/plain"
        assert resource.size == 1024

        # Test minimal fields
        minimal = Resource(
            uri="file:///example.bin",
            name="Minimal Example",
        )
        assert minimal.uri == "file:///example.bin"
        assert minimal.name == "Minimal Example"
        assert minimal.description is None
        assert minimal.mime_type is None
        assert minimal.size is None

    def test_resource_template(self):
        """Test ResourceTemplate model."""
        template = ResourceTemplate(
            uri_template="file:///data/{user}/{file}",
            name="User Data Template",
            description="Template for user data files",
            mime_type="application/octet-stream",
        )
        assert template.uri_template == "file:///data/{user}/{file}"
        assert template.name == "User Data Template"
        assert template.description == "Template for user data files"
        assert template.mime_type == "application/octet-stream"

        # Test minimal fields
        minimal = ResourceTemplate(
            uri_template="file:///logs/{date}.log",
            name="Log Template",
        )
        assert minimal.uri_template == "file:///logs/{date}.log"
        assert minimal.name == "Log Template"
        assert minimal.description is None
        assert minimal.mime_type is None

    def test_list_resource_templates_result(self):
        """Test ListResourceTemplatesResult model."""
        result = ListResourceTemplatesResult(
            _meta={"version": "1.0"},
            next_cursor="abc123",
            resource_templates=[
                ResourceTemplate(
                    uri_template="file:///data/{user}/{file}",
                    name="User Data Template",
                ),
                ResourceTemplate(
                    uri_template="file:///logs/{date}.log",
                    name="Log Template",
                ),
            ],
        )
        assert result.meta == {"version": "1.0"}
        assert result.next_cursor == "abc123"
        assert len(result.resource_templates) == 2
        assert result.resource_templates[0].name == "User Data Template"
        assert result.resource_templates[1].name == "Log Template"

        # Test minimal fields
        minimal = ListResourceTemplatesResult(
            resource_templates=[
                ResourceTemplate(
                    uri_template="file:///data/{file}",
                    name="Simple Template",
                ),
            ],
        )
        assert minimal.meta is None
        assert minimal.next_cursor is None
        assert len(minimal.resource_templates) == 1

    def test_root(self):
        """Test Root model."""
        root = Root(
            uri="file:///data",
            name="Data Directory",
        )
        assert root.uri == "file:///data"
        assert root.name == "Data Directory"

        # Test minimal fields
        minimal = Root(uri="file:///logs")
        assert minimal.uri == "file:///logs"
        assert minimal.name is None

    def test_implementation(self):
        """Test Implementation model."""
        impl = Implementation(name="Test Gateway", version="1.0.0")
        assert impl.name == "Test Gateway"
        assert impl.version == "1.0.0"

    def test_model_hint(self):
        """Test ModelHint model."""
        hint = ModelHint(name="gpt-4")
        assert hint.name == "gpt-4"

        # Test empty hint
        empty = ModelHint()
        assert empty.name is None

    def test_model_preferences(self):
        """Test ModelPreferences model."""
        prefs = ModelPreferences(
            cost_priority=0.8,
            speed_priority=0.5,
            intelligence_priority=0.2,
            hints=[ModelHint(name="claude-3")],
        )
        assert prefs.cost_priority == 0.8
        assert prefs.speed_priority == 0.5
        assert prefs.intelligence_priority == 0.2
        assert len(prefs.hints) == 1
        assert prefs.hints[0].name == "claude-3"

        # Test minimal fields
        minimal = ModelPreferences(
            cost_priority=0.5,
            speed_priority=0.5,
            intelligence_priority=0.5,
        )
        assert minimal.cost_priority == 0.5
        assert minimal.speed_priority == 0.5
        assert minimal.intelligence_priority == 0.5
        assert len(minimal.hints) == 0

        # Test validation (priorities must be between 0 and 1)
        with pytest.raises(ValidationError):
            ModelPreferences(
                cost_priority=1.5,  # Invalid: > 1
                speed_priority=0.5,
                intelligence_priority=0.5,
            )

    def test_client_capabilities(self):
        """Test ClientCapabilities model."""
        caps = ClientCapabilities(
            roots={"listChanged": True},
            sampling={"supports_temperature": True},
            experimental={"feature": {"enabled": True}},
        )
        assert caps.roots == {"listChanged": True}
        assert caps.sampling == {"supports_temperature": True}
        assert caps.experimental == {"feature": {"enabled": True}}

        # Test minimal fields
        minimal = ClientCapabilities()
        assert minimal.roots is None
        assert minimal.sampling is None
        assert minimal.experimental is None

    def test_server_capabilities(self):
        """Test ServerCapabilities model."""
        caps = ServerCapabilities(
            prompts={"listChanged": True},
            resources={"subscribe": True, "listChanged": True},
            tools={"listChanged": True},
            logging={"setLevel": True},
            experimental={"feature": {"enabled": True}},
        )
        assert caps.prompts == {"listChanged": True}
        assert caps.resources == {"subscribe": True, "listChanged": True}
        assert caps.tools == {"listChanged": True}
        assert caps.logging == {"setLevel": True}
        assert caps.experimental == {"feature": {"enabled": True}}

        # Test minimal fields
        minimal = ServerCapabilities()
        assert minimal.prompts is None
        assert minimal.resources is None
        assert minimal.tools is None
        assert minimal.logging is None
        assert minimal.experimental is None

    def test_server_capabilities_non_boolean_values(self):
        """Test ServerCapabilities accepts non-boolean values (MCP SDK extra='allow')."""
        caps = ServerCapabilities(
            prompts={"listChanged": True, "customField": "string_value"},
            resources={"subscribe": True, "listChanged": True, "maxSize": 1024},
            tools={"listChanged": True, "parallelism": 4, "metadata": {"key": "val"}},
        )
        assert caps.prompts == {"listChanged": True, "customField": "string_value"}
        assert caps.resources["maxSize"] == 1024
        assert caps.tools["parallelism"] == 4
        assert caps.tools["metadata"] == {"key": "val"}

    def test_initialize_request(self):
        """Test InitializeRequest model."""
        request = InitializeRequest(
            protocol_version=PROTOCOL_VERSION,
            capabilities=ClientCapabilities(roots={"listChanged": True}),
            client_info=Implementation(name="Test Client", version="1.0.0"),
        )
        assert request.protocol_version == PROTOCOL_VERSION
        assert request.capabilities.roots == {"listChanged": True}
        assert request.client_info.name == "Test Client"
        assert request.client_info.version == "1.0.0"

        # Test with field aliases
        dict_data = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {"roots": {"listChanged": True}},
            "clientInfo": {"name": "Test Client", "version": "1.0.0"},
        }
        from_dict = InitializeRequest.model_validate(dict_data)
        assert from_dict.protocol_version == PROTOCOL_VERSION
        assert from_dict.capabilities.roots == {"listChanged": True}
        assert from_dict.client_info.name == "Test Client"

    def test_initialize_result(self):
        """Test InitializeResult model."""
        result = InitializeResult(
            protocol_version=PROTOCOL_VERSION,
            capabilities=ServerCapabilities(
                prompts={"listChanged": True},
                resources={"subscribe": True},
                tools={"listChanged": True},
            ),
            server_info=Implementation(name="Test Server", version="1.0.0"),
            instructions="Example instructions for the client.",
        )
        assert result.protocol_version == PROTOCOL_VERSION
        assert result.capabilities.prompts == {"listChanged": True}
        assert result.capabilities.resources == {"subscribe": True}
        assert result.capabilities.tools == {"listChanged": True}
        assert result.server_info.name == "Test Server"
        assert result.server_info.version == "1.0.0"
        assert result.instructions == "Example instructions for the client."

        # Test with field aliases
        dict_data = {
            "protocolVersion": PROTOCOL_VERSION,
            "capabilities": {
                "prompts": {"listChanged": True},
                "resources": {"subscribe": True},
                "tools": {"listChanged": True},
            },
            "serverInfo": {"name": "Test Server", "version": "1.0.0"},
        }
        from_dict = InitializeResult.model_validate(dict_data)
        assert from_dict.protocol_version == PROTOCOL_VERSION
        assert from_dict.capabilities.prompts == {"listChanged": True}
        assert from_dict.server_info.name == "Test Server"
        assert from_dict.instructions is None

    def test_sampling_message(self):
        """Test SamplingMessage model."""
        message = SamplingMessage(
            role=Role.USER,
            content=TextContent(type="text", text="Sample text"),
        )
        assert message.role == Role.USER
        assert message.content.type == "text"
        assert message.content.text == "Sample text"

    def test_create_message_result(self):
        """Test CreateMessageResult model."""
        result = CreateMessageResult(
            content=TextContent(type="text", text="Generated response"),
            model="claude-3",
            role=Role.ASSISTANT,
            stop_reason="maxTokens",
        )
        assert result.content.type == "text"
        assert result.content.text == "Generated response"
        assert result.model == "claude-3"
        assert result.role == Role.ASSISTANT
        assert result.stop_reason == "maxTokens"

        # Test minimal fields
        minimal = CreateMessageResult(
            content=TextContent(type="text", text="Response"),
            model="gpt-4",
            role=Role.ASSISTANT,
        )
        assert minimal.content.text == "Response"
        assert minimal.model == "gpt-4"
        assert minimal.role == Role.ASSISTANT
        assert minimal.stop_reason is None

    def test_prompt_reference(self):
        """Test PromptReference model."""
        ref = PromptReference(type="ref/prompt", name="example-prompt")
        assert ref.type == "ref/prompt"
        assert ref.name == "example-prompt"

    def test_resource_reference(self):
        """Test ResourceReference model."""
        ref = ResourceReference(type="ref/resource", uri="file:///example.txt")
        assert ref.type == "ref/resource"
        assert ref.uri == "file:///example.txt"

    def test_tool(self):
        """Test Tool model."""
        tool = Tool(
            name="example-tool",
            url="http://localhost:8000/tool",
            description="An example tool",
            integration_type="MCP",
            request_type="SSE",
            headers={"Content-Type": "application/json"},
            input_schema={"type": "object", "properties": {"query": {"type": "string"}}},
            auth_type="bearer",
            auth_token="example-token",
        )
        assert tool.name == "example-tool"
        assert str(tool.url) == "http://localhost:8000/tool"
        assert tool.description == "An example tool"
        assert tool.integration_type == "MCP"
        assert tool.request_type == "SSE"
        assert tool.headers == {"Content-Type": "application/json"}
        assert tool.input_schema == {"type": "object", "properties": {"query": {"type": "string"}}}
        assert tool.auth_type == "bearer"
        assert tool.auth_token == "example-token"

        # Test minimal fields
        minimal = Tool(
            name="minimal-tool",
            url="http://localhost:8000/minimal",
        )
        assert minimal.name == "minimal-tool"
        assert str(minimal.url) == "http://localhost:8000/minimal"
        assert minimal.description is None
        assert minimal.integration_type == "MCP"  # Default value
        assert minimal.request_type == "SSE"  # Default value
        assert minimal.headers == {}  # Default value
        assert minimal.input_schema == {"type": "object", "properties": {}}  # Default value
        assert minimal.auth_type is None
        assert minimal.auth_username is None
        assert minimal.auth_password is None
        assert minimal.auth_token is None


class TestEventAndAdminSchemas:
    """Test event and admin schemas."""

    def test_event_message(self):
        """Test EventMessage model."""
        now = datetime.now(timezone.utc)

        event = EventMessage(
            type="resource_updated",
            data={"uri": "/test/resource.txt", "content": "Updated content"},
            timestamp=now,
        )

        assert event.type == "resource_updated"
        assert event.data == {"uri": "/test/resource.txt", "content": "Updated content"}
        assert event.timestamp == now

        # Test with default timestamp
        default_event = EventMessage(
            type="tool_added",
            data={"name": "new-tool", "url": "http://example.com/tool"},
        )

        assert default_event.type == "tool_added"
        assert default_event.data == {"name": "new-tool", "url": "http://example.com/tool"}
        assert isinstance(default_event.timestamp, datetime)

    def test_admin_tool_create(self):
        """Test AdminToolCreate model."""
        tool = AdminToolCreate(
            name="admin-tool",
            url="http://example.com/admin-tool",
            description="Admin tool",
            integration_type="MCP",
            headers='{"Content-Type": "application/json"}',
            input_schema='{"type": "object", "properties": {"query": {"type": "string"}}}',
        )

        assert tool.name == "admin-tool"
        assert tool.url == "http://example.com/admin-tool"
        assert tool.description == "Admin tool"
        assert tool.integration_type == "MCP"

        # JSON string fields should be parsed into dictionaries
        assert isinstance(tool.headers, dict)
        assert tool.headers == {"Content-Type": "application/json"}
        assert isinstance(tool.input_schema, dict)
        assert tool.input_schema["type"] == "object"

        # Test with invalid JSON
        with pytest.raises(ValidationError):
            AdminToolCreate(
                name="invalid-tool",
                url="http://example.com/invalid",
                headers="invalid json",
            )

    def test_admin_gateway_create(self):
        """Test AdminGatewayCreate model."""
        gateway = AdminGatewayCreate(
            name="Admin Gateway",
            url="http://admin-gateway.example.com",
            description="Admin gateway instance",
        )

        assert gateway.name == "Admin Gateway"
        assert gateway.url == "http://admin-gateway.example.com"
        assert gateway.description == "Admin gateway instance"

        # Minimal gateway
        minimal = AdminGatewayCreate(
            name="Minimal Admin Gateway",
            url="http://minimal-admin.example.com",
        )

        assert minimal.name == "Minimal Admin Gateway"
        assert minimal.url == "http://minimal-admin.example.com"
        assert minimal.description is None


class TestServerSchemas:
    """Test server-related schemas."""

    def test_server_create(self):
        """Test ServerCreate model."""
        # Use valid UUIDs for associations
        tool_id1 = "550e8400e29b41d4a716446655440001"  # pragma: allowlist secret
        tool_id2 = "550e8400e29b41d4a716446655440002"  # pragma: allowlist secret
        tool_id3 = "550e8400e29b41d4a716446655440003"  # pragma: allowlist secret
        resource_id1 = "550e8400e29b41d4a716446655440004"  # pragma: allowlist secret
        resource_id2 = "550e8400e29b41d4a716446655440005"  # pragma: allowlist secret
        prompt_id1 = "550e8400e29b41d4a716446655440006"  # pragma: allowlist secret

        server = ServerCreate(
            name="Test Server",
            description="Test server instance",
            icon="http://example.com/server.png",
            associated_tools=[tool_id1, tool_id2, tool_id3],
            associated_resources=[resource_id1, resource_id2],
            associated_prompts=[prompt_id1],
        )

        assert server.name == "Test Server"
        assert server.description == "Test server instance"
        assert server.icon == "http://example.com/server.png"
        assert server.associated_tools == [tool_id1, tool_id2, tool_id3]
        assert server.associated_resources == [resource_id1, resource_id2]
        assert server.associated_prompts == [prompt_id1]

        # Test with comma-separated strings for associations
        csv_server = ServerCreate(
            name="CSV Server",
            description="Server with comma-separated values",
            associated_tools=f"{tool_id1},{tool_id2},{tool_id3}",
            associated_resources=f"{resource_id1},{resource_id2}",
            associated_prompts=prompt_id1,
        )

        assert csv_server.name == "CSV Server"
        assert csv_server.associated_tools == [tool_id1, tool_id2, tool_id3]
        assert csv_server.associated_resources == [resource_id1, resource_id2]
        assert csv_server.associated_prompts == [prompt_id1]

        # Minimal server
        minimal = ServerCreate(
            name="Minimal Server",
        )

        assert minimal.name == "Minimal Server"
        assert minimal.description is None
        assert minimal.icon is None
        assert minimal.associated_tools is None
        assert minimal.associated_resources is None
        assert minimal.associated_prompts is None

    def test_server_update(self):
        """Test ServerUpdate model."""
        # Use valid UUIDs for associations
        tool_id1 = "550e8400e29b41d4a716446655440010"  # pragma: allowlist secret
        tool_id2 = "550e8400e29b41d4a716446655440011"  # pragma: allowlist secret
        resource_id1 = "550e8400e29b41d4a716446655440012"  # pragma: allowlist secret
        resource_id2 = "550e8400e29b41d4a716446655440013"  # pragma: allowlist secret
        prompt_id1 = "550e8400e29b41d4a716446655440014"  # pragma: allowlist secret

        update = ServerUpdate(
            name="Updated Server",
            description="Updated description",
            icon="http://example.com/updated.png",
            associated_tools=[tool_id1, tool_id2],
            associated_resources=[resource_id1, resource_id2],
            associated_prompts=[prompt_id1],
        )

        assert update.name == "Updated Server"
        assert update.description == "Updated description"
        assert update.icon == "http://example.com/updated.png"
        assert update.associated_tools == [tool_id1, tool_id2]
        assert update.associated_resources == [resource_id1, resource_id2]
        assert update.associated_prompts == [prompt_id1]

        # Test with comma-separated strings
        csv_update = ServerUpdate(
            associated_tools=f"{tool_id1},{tool_id2}",
            associated_resources=f"{resource_id1},{resource_id2}",
            associated_prompts=prompt_id1,
        )

        assert csv_update.name is None
        assert csv_update.description is None
        assert csv_update.icon is None
        assert csv_update.associated_tools == [tool_id1, tool_id2]
        assert csv_update.associated_resources == [resource_id1, resource_id2]
        assert csv_update.associated_prompts == [prompt_id1]

    def test_server_create_with_empty_items_in_list(self):
        """Test ServerCreate split_comma_separated validator with empty items in list.

        This test covers the schema handling for:
        - Empty/None items in the list
        - Empty strings after stripping
        """
        tool_id1 = "550e8400e29b41d4a716446655440010"  # pragma: allowlist secret
        tool_id2 = "550e8400e29b41d4a716446655440011"  # pragma: allowlist secret

        # Test with None items in list
        server_with_none = ServerCreate(name="Test Server", associated_tools=[tool_id1, None, tool_id2])
        assert server_with_none.associated_tools == [tool_id1, tool_id2]

        # Test with empty string items in list
        server_with_empty_str = ServerCreate(name="Test Server", associated_tools=[tool_id1, "", tool_id2])
        assert server_with_empty_str.associated_tools == [tool_id1, tool_id2]

        # Test with whitespace-only string items in list
        server_with_whitespace = ServerCreate(name="Test Server", associated_tools=[tool_id1, "   ", tool_id2])
        assert server_with_whitespace.associated_tools == [tool_id1, tool_id2]

        # Test with mixed empty items
        server_with_mixed = ServerCreate(name="Test Server", associated_tools=[tool_id1, None, "", "  ", tool_id2])
        assert server_with_mixed.associated_tools == [tool_id1, tool_id2]

        # Test with all fields having empty items
        resource_id1 = "550e8400e29b41d4a716446655440012"  # pragma: allowlist secret
        prompt_id1 = "550e8400e29b41d4a716446655440014"  # pragma: allowlist secret
        agent_id1 = "550e8400e29b41d4a716446655440015"  # pragma: allowlist secret

        server_all_fields = ServerCreate(
            name="Test Server",
            associated_tools=[tool_id1, None, ""],
            associated_resources=["", resource_id1, None],
            associated_prompts=[None, prompt_id1, "  "],
            associated_a2a_agents=["  ", None, agent_id1],
        )
        assert server_all_fields.associated_tools == [tool_id1]
        assert server_all_fields.associated_resources == [resource_id1]
        assert server_all_fields.associated_prompts == [prompt_id1]
        assert server_all_fields.associated_a2a_agents == [agent_id1]

    def test_server_create_with_invalid_uuid_in_list(self):
        """Test ServerCreate split_comma_separated validator with invalid UUID.

        This test covers the schema handling for non-UUID values in association lists.
        """
        # Test with invalid UUID format (tool name instead of ID)
        with pytest.raises(ValueError) as exc_info:
            ServerCreate(name="Test Server", associated_tools=["my-tool-name"])  # Not a valid UUID
        assert "Invalid ID format: 'my-tool-name'" in str(exc_info.value)
        assert "associated_tools" in str(exc_info.value)
        assert "associated_tools must contain UUID values, not names" in str(exc_info.value)

        # Test with invalid UUID in associated_resources
        with pytest.raises(ValueError) as exc_info:
            ServerCreate(name="Test Server", associated_resources=["resource-name"])
        assert "Invalid ID format: 'resource-name'" in str(exc_info.value)

        # Test with invalid UUID in associated_prompts
        with pytest.raises(ValueError) as exc_info:
            ServerCreate(name="Test Server", associated_prompts=["prompt-name"])
        assert "Invalid ID format: 'prompt-name'" in str(exc_info.value)

        # Test with invalid UUID in associated_a2a_agents
        with pytest.raises(ValueError) as exc_info:
            ServerCreate(name="Test Server", associated_a2a_agents=["agent-name"])
        assert "Invalid ID format: 'agent-name'" in str(exc_info.value)

        # Test with mixed valid and invalid UUIDs
        valid_uuid = "550e8400e29b41d4a716446655440010"  # pragma: allowlist secret
        with pytest.raises(ValueError) as exc_info:
            ServerCreate(name="Test Server", associated_tools=[valid_uuid, "invalid-tool"])
        assert "Invalid ID format: 'invalid-tool'" in str(exc_info.value)

    def test_server_update_with_empty_items_in_list(self):
        """Test ServerUpdate split_comma_separated validator with empty items in list.

        This test covers the schema handling for:
        - Empty/None items in the list
        - Empty strings after stripping
        """
        tool_id1 = "550e8400e29b41d4a716446655440010"  # pragma: allowlist secret
        tool_id2 = "550e8400e29b41d4a716446655440011"  # pragma: allowlist secret

        # Test with None items in list
        update_with_none = ServerUpdate(associated_tools=[tool_id1, None, tool_id2])
        assert update_with_none.associated_tools == [tool_id1, tool_id2]

        # Test with empty string items in list
        update_with_empty_str = ServerUpdate(associated_tools=[tool_id1, "", tool_id2])
        assert update_with_empty_str.associated_tools == [tool_id1, tool_id2]

        # Test with whitespace-only string items in list
        update_with_whitespace = ServerUpdate(associated_tools=[tool_id1, "   ", tool_id2])
        assert update_with_whitespace.associated_tools == [tool_id1, tool_id2]

        # Test with mixed empty items
        update_with_mixed = ServerUpdate(associated_tools=[tool_id1, None, "", "  ", tool_id2])
        assert update_with_mixed.associated_tools == [tool_id1, tool_id2]

        # Test with all fields having empty items
        resource_id1 = "550e8400e29b41d4a716446655440012"  # pragma: allowlist secret
        prompt_id1 = "550e8400e29b41d4a716446655440014"  # pragma: allowlist secret
        agent_id1 = "550e8400e29b41d4a716446655440015"  # pragma: allowlist secret

        update_all_fields = ServerUpdate(
            associated_tools=[tool_id1, None, ""], associated_resources=["", resource_id1, None], associated_prompts=[None, prompt_id1, "  "], associated_a2a_agents=["  ", None, agent_id1]
        )
        assert update_all_fields.associated_tools == [tool_id1]
        assert update_all_fields.associated_resources == [resource_id1]
        assert update_all_fields.associated_prompts == [prompt_id1]
        assert update_all_fields.associated_a2a_agents == [agent_id1]

    def test_server_update_with_invalid_uuid_in_list(self):
        """Test ServerUpdate split_comma_separated validator with invalid UUID.

        This test covers the schema handling for non-UUID values in association lists.
        """
        # Test with invalid UUID format (tool name instead of ID)
        with pytest.raises(ValueError) as exc_info:
            ServerUpdate(associated_tools=["my-tool-name"])  # Not a valid UUID
        assert "Invalid ID format: 'my-tool-name'" in str(exc_info.value)
        assert "associated_tools" in str(exc_info.value)
        assert "associated_tools must contain UUID values, not names" in str(exc_info.value)

        # Test with invalid UUID in associated_resources
        with pytest.raises(ValueError) as exc_info:
            ServerUpdate(associated_resources=["resource-name"])
        assert "Invalid ID format: 'resource-name'" in str(exc_info.value)

        # Test with invalid UUID in associated_prompts
        with pytest.raises(ValueError) as exc_info:
            ServerUpdate(associated_prompts=["prompt-name"])
        assert "Invalid ID format: 'prompt-name'" in str(exc_info.value)

        # Test with invalid UUID in associated_a2a_agents
        with pytest.raises(ValueError) as exc_info:
            ServerUpdate(associated_a2a_agents=["agent-name"])
        assert "Invalid ID format: 'agent-name'" in str(exc_info.value)

        # Test with mixed valid and invalid UUIDs
        valid_uuid = "550e8400e29b41d4a716446655440010"  # pragma: allowlist secret
        with pytest.raises(ValueError) as exc_info:
            ServerUpdate(associated_tools=[valid_uuid, "invalid-tool"])
        assert "Invalid ID format: 'invalid-tool'" in str(exc_info.value)

    def test_server_read(self):
        """Test ServerRead model."""
        now = datetime.now(timezone.utc)
        one_hour_ago = now - timedelta(hours=1)

        server = ServerRead(
            id="1",
            name="Test Server",
            description="Test server instance",
            icon="http://example.com/server.png",
            created_at=one_hour_ago,
            updated_at=now,
            enabled=True,
            associated_tools=["1", "2", "3"],
            associated_resources=["4", "5"],
            associated_prompts=["6"],
            metrics=ServerMetrics(
                total_executions=100,
                successful_executions=95,
                failed_executions=5,
                failure_rate=0.05,
                min_response_time=0.1,
                max_response_time=2.0,
                avg_response_time=0.5,
                last_execution_time=now,
            ),
        )

        assert server.id == "1"
        assert server.name == "Test Server"
        assert server.description == "Test server instance"
        assert server.icon == "http://example.com/server.png"
        assert server.created_at == one_hour_ago
        assert server.updated_at == now
        assert server.enabled is True
        assert server.associated_tools == ["1", "2", "3"]
        assert server.associated_resources == ["4", "5"]
        assert server.associated_prompts == ["6"]
        assert server.metrics.total_executions == 100
        assert server.metrics.successful_executions == 95

        # Test root validator for associated IDs
        server_with_objects = ServerRead(
            id="f1548803b0ff4bf7833b762b0a8c5c34",  # pragma: allowlist secret
            name="Object Server",
            description="Server with object associations",
            icon="http://example.com/object_server.png",
            created_at=one_hour_ago,
            updated_at=now,
            enabled=True,
            associated_tools=[Mock(id="10"), Mock(id="11")],
            associated_resources=[Mock(id="12")],
            associated_prompts=[Mock(id="13")],
            metrics=ServerMetrics(
                total_executions=10,
                successful_executions=10,
                failed_executions=0,
                failure_rate=0.0,
            ),
        )

        assert server_with_objects.associated_tools == ["10", "11"]
        assert server_with_objects.associated_resources == ["12"]
        assert server_with_objects.associated_prompts == ["13"]


class TestServerInstructionsSchema:
    """The operator ``instructions`` field on the server schemas."""

    def test_defaults_to_not_set(self):
        """An absent field means "not set"; the field is not in ``model_fields_set``."""
        assert ServerCreate(name="s").instructions is None
        assert "instructions" not in ServerUpdate(name="s").model_fields_set

    def test_empty_string_is_kept(self):
        """An empty string is a real value: "send no instructions"."""
        assert ServerCreate(name="s", instructions="").instructions == ""
        assert "instructions" in ServerUpdate(instructions="").model_fields_set

    def test_explicit_null_is_tracked_on_update(self):
        """An explicit null on update is a supplied field, so it can clear the value."""
        update = ServerUpdate(instructions=None)
        assert "instructions" in update.model_fields_set
        assert update.instructions is None

    def test_text_is_not_sanitized(self):
        """Markdown and angle brackets pass through unchanged."""
        text = "Use `now` before <tz> lookups.\n\n- one\n- two"
        assert ServerCreate(name="s", instructions=text).instructions == text

    @pytest.mark.parametrize("model", [ServerCreate, ServerUpdate])
    def test_over_length_text_is_rejected(self, model):
        """Text over the description limit fails validation."""
        limit = SecurityValidator.MAX_DESCRIPTION_LENGTH
        assert model(name="s", instructions="x" * limit).instructions == "x" * limit
        with pytest.raises(ValidationError):
            model(name="s", instructions="x" * (limit + 1))


class TestToggleAndListSchemas:
    """Test status toggle and list filter schemas."""

    def test_status_toggle_request(self):
        """Test StatusToggleRequest model."""
        request = StatusToggleRequest(activate=True)
        assert request.activate is True

        request_off = StatusToggleRequest(activate=False)
        assert request_off.activate is False

    def test_status_toggle_response(self):
        """Test StatusToggleResponse model."""
        response = StatusToggleResponse(
            id=1,
            name="Test Item",
            is_active=True,
            message="Item activated successfully",
        )

        assert response.id == 1
        assert response.name == "Test Item"
        assert response.is_active is True
        assert response.message == "Item activated successfully"

    def test_list_filters(self):
        """Test ListFilters model."""
        filters = ListFilters(include_inactive=True)
        assert filters.include_inactive is True

        # Test default value
        default_filters = ListFilters()
        assert default_filters.include_inactive is False


DANGEROUS_HTML = "<script>alert('xss')</script>"
SAFE_STRING = "Hello, this is safe."
SAFE_BYTES = b"Some binary safe content"
DANGEROUS_HTML_BYTES = DANGEROUS_HTML.encode("utf-8")
NON_UTF8_BYTES = b"\x80\x81\x82"


# Tests for ResourceCreate
def test_resource_create_with_safe_string():
    r = ResourceCreate(uri="some-uri", name="test.txt", content=SAFE_STRING)
    assert isinstance(r.content, str)


def test_resource_create_with_dangerous_html_string():
    with pytest.raises(ValueError, match="Content contains HTML tags"):
        ResourceCreate(uri="some-uri", name="dangerous.html", content=DANGEROUS_HTML)


def test_resource_create_with_safe_bytes():
    r = ResourceCreate(uri="some-uri", name="test.bin", content=SAFE_BYTES)
    assert isinstance(r.content, bytes)


def test_resource_create_with_dangerous_html_bytes():
    with pytest.raises(ValueError, match="Content contains HTML tags"):
        ResourceCreate(uri="some-uri", name="dangerous.html", content=DANGEROUS_HTML_BYTES)


def test_resource_create_with_non_utf8_bytes():
    with pytest.raises(ValueError, match="Content must be UTF-8 decodable"):
        ResourceCreate(uri="some-uri", name="nonutf8.bin", content=NON_UTF8_BYTES)


class TestTeamXSSValidation:
    """Test XSS prevention in team schemas."""

    def test_team_name_blocks_script_tag(self):
        """Script tags in team name should be rejected (via strict pattern)."""
        with pytest.raises(ValidationError, match="can only contain"):
            TeamCreateRequest(name="<script>alert(1)</script>", description="test")

    def test_team_name_blocks_img_onerror(self):
        """Event handlers in team name should be rejected (via strict pattern)."""
        with pytest.raises(ValidationError, match="can only contain"):
            TeamCreateRequest(name="<img src=x onerror=alert(1)>", description="test")

    def test_team_name_blocks_iframe(self):
        """Iframe tags in team name should be rejected (via strict pattern)."""
        with pytest.raises(ValidationError, match="can only contain"):
            TeamCreateRequest(name="<iframe src='evil.com'></iframe>", description="test")

    def test_team_description_blocks_script(self):
        """Script tags in description should be rejected."""
        with pytest.raises(ValidationError, match="contains HTML tags"):
            TeamCreateRequest(name="Valid Team", description="<script>alert(1)</script>")

    def test_team_name_blocks_javascript_url(self):
        """javascript: URLs in team name should be rejected (via strict pattern since ':' not allowed)."""
        with pytest.raises(ValidationError, match="can only contain"):
            TeamCreateRequest(name="javascript:alert(1)", description="test")

    def test_team_name_blocks_special_characters(self):
        """Special characters like < > should be rejected."""
        with pytest.raises(ValidationError, match="can only contain"):
            TeamCreateRequest(name="Team <Engineering>", description="test")

    def test_team_name_blocks_ampersand(self):
        """Ampersand should be rejected (strict mode)."""
        with pytest.raises(ValidationError, match="can only contain"):
            TeamCreateRequest(name="R&D Team", description="test")

    def test_valid_team_name_allowed(self):
        """Normal team names should pass validation."""
        team = TeamCreateRequest(name="Engineering Team", description="Our engineering team")
        assert team.name == "Engineering Team"

    def test_valid_team_name_with_allowed_chars(self):
        """Names with allowed special chars should pass."""
        team = TeamCreateRequest(name="Dev_Team-2024.v1", description="Development team")
        assert team.name == "Dev_Team-2024.v1"

    def test_update_team_name_blocks_xss(self):
        """TeamUpdateRequest should also block XSS (via strict pattern)."""
        with pytest.raises(ValidationError, match="can only contain"):
            TeamUpdateRequest(name="<script>alert(1)</script>")

    def test_update_team_description_blocks_xss(self):
        """TeamUpdateRequest description should block XSS."""
        with pytest.raises(ValidationError, match="contains HTML tags"):
            TeamUpdateRequest(description="<iframe src='evil'></iframe>")

    def test_update_team_name_blocks_special_characters(self):
        """TeamUpdateRequest should block special characters."""
        with pytest.raises(ValidationError, match="can only contain"):
            TeamUpdateRequest(name="Team <Test>")

    def test_description_blocks_javascript_url(self):
        """javascript: URLs in description should be rejected via XSS check."""
        with pytest.raises(ValidationError, match="contains script patterns"):
            TeamCreateRequest(name="Valid Team", description="Click javascript:alert(1)")

    def test_description_blocks_onerror_event(self):
        """Event handlers in description should be rejected via XSS check."""
        with pytest.raises(ValidationError, match="contains script patterns"):
            TeamCreateRequest(name="Valid Team", description='test onerror="alert(1)"')


class TestSchemaValidators:
    """Targeted validator coverage for tool/resource/global config schemas."""

    def test_tool_create_request_type_by_integration(self):
        """MCP and A2A integrations should accept only allowed request types."""
        with pytest.raises(ValidationError, match="Cannot manually create MCP tools"):
            ToolCreate(name="mcp-tool", integration_type="MCP", request_type="STDIO", url="http://example.com")

        with pytest.raises(ValidationError, match="Cannot manually create A2A tools"):
            ToolCreate(name="a2a-tool", integration_type="A2A", request_type="POST", url="http://example.com")

        with pytest.raises(ValidationError, match="not allowed"):
            ToolCreate(name="bad-tool", integration_type="REST", request_type="SSE", url="http://example.com")

    def test_tool_create_auth_assembly(self):
        """Auth fields should assemble into encoded auth values."""
        basic_tool = ToolCreate(
            name="basic-tool",
            integration_type="REST",
            request_type="GET",
            url="http://example.com",
            auth_type="basic",
            auth_username="user",
            auth_password="pass",
        )
        assert basic_tool.auth.auth_type == "basic"
        assert basic_tool.auth.auth_value

        bearer_tool = ToolCreate(
            name="bearer-tool",
            integration_type="REST",
            request_type="GET",
            url="http://example.com",
            auth_type="bearer",
            auth_token="token123",
        )
        assert bearer_tool.auth.auth_type == "bearer"
        assert bearer_tool.auth.auth_value

        headers_tool = ToolCreate(
            name="headers-tool",
            integration_type="REST",
            request_type="GET",
            url="http://example.com",
            auth_type="authheaders",
            auth_header_key="X-Auth",
            auth_header_value="secret",
        )
        assert headers_tool.auth.auth_type == "authheaders"
        assert headers_tool.auth.auth_value

        empty_headers_tool = ToolCreate(
            name="headers-tool-empty",
            integration_type="REST",
            request_type="GET",
            url="http://example.com",
            auth_type="authheaders",
        )
        assert empty_headers_tool.auth.auth_type == "authheaders"
        assert empty_headers_tool.auth.auth_value is None

    def test_tool_create_assemble_auth_debug_extra_does_not_include_sensitive_fields(self):
        """ToolCreate debug logs should exclude raw secret values."""
        values = {
            "auth_type": "basic",
            "auth_username": "user",
            "auth_password": "secret-password",  # pragma: allowlist secret
            "auth_token": "secret-token",
            "auth_header_key": "X-API-Key",
            "auth_header_value": "secret-header",
        }

        with patch("mcpgateway.schemas.logger.debug") as mock_debug:
            ToolCreate.assemble_auth(values.copy())

        extra = mock_debug.call_args.kwargs["extra"]
        assert "auth_password" not in extra
        assert "auth_token" not in extra
        assert "auth_header_value" not in extra
        assert extra["auth_type"] == "basic"
        assert extra["auth_assembled"] is True

    def test_tool_update_assemble_auth_debug_extra_does_not_include_sensitive_fields(self):
        """ToolUpdate debug logs should exclude raw secret values."""
        values = {
            "auth_type": "bearer",
            "auth_username": "user",
            "auth_password": "secret-password",  # pragma: allowlist secret
            "auth_token": "secret-token",
            "auth_header_key": "X-API-Key",
            "auth_header_value": "secret-header",
        }

        with patch("mcpgateway.schemas.logger.debug") as mock_debug:
            ToolUpdate.assemble_auth(values.copy())

        extra = mock_debug.call_args.kwargs["extra"]
        assert "auth_password" not in extra
        assert "auth_token" not in extra
        assert "auth_header_value" not in extra
        assert extra["auth_type"] == "bearer"
        assert extra["auth_assembled"] is True

    def test_tool_create_sets_default_timeout(self):
        """REST passthrough tools should default timeout_ms when missing."""
        tool = ToolCreate(name="rest-tool", integration_type="REST", request_type="GET", url="http://example.com")
        assert tool.timeout_ms == 20000

    def test_tool_update_extracts_base_url_and_path(self):
        """ToolUpdate should parse URL into base_url and path_template."""
        update = ToolUpdate(integration_type="REST", url="https://example.com/api/v1")
        assert update.base_url == "https://example.com"
        assert update.path_template == "/api/v1"

    def test_tool_update_validation_errors(self):
        """ToolUpdate validators should reject invalid passthrough configs."""
        with pytest.raises(ValidationError, match="path_template must start"):
            ToolUpdate(path_template="no-leading-slash")

        with pytest.raises(ValidationError, match="timeout_ms must be a positive integer"):
            ToolUpdate(timeout_ms=0)

        with pytest.raises(ValidationError, match="Invalid host/scheme"):
            ToolUpdate(allowlist=["not a host"])

        with pytest.raises(ValidationError, match="Unknown plugin"):
            ToolUpdate(plugin_chain_pre=["unknown_plugin"])

    def test_tool_update_validator_helpers(self):
        """Directly exercise allowlist/plugin validators for edge cases."""
        assert ToolUpdate.validate_allowlist(None) is None
        with pytest.raises(ValueError, match="allowlist must be a list"):
            ToolUpdate.validate_allowlist("not-a-list")
        with pytest.raises(ValueError, match="Invalid type in allowlist"):
            ToolUpdate.validate_allowlist([123])

        with pytest.raises(ValueError, match="Unknown plugin"):
            ToolUpdate.validate_plugin_chain(["unknown_plugin"])

    def test_resource_description_truncation(self):
        """ResourceCreate should truncate overly long descriptions."""
        long_desc = "x" * (SecurityValidator.MAX_DESCRIPTION_LENGTH + 5)
        ResourceCreate(uri="resource://test", name="resource", description=long_desc, content="data")

    def test_gateway_create_with_valid_gateway_modes(self):
        """Test GatewayCreate accepts valid gateway_mode values."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        # Test with cache mode (default)
        gateway = GatewayCreate(
            name="Test Gateway",
            url="https://example.com",
            transport="SSE",
            gateway_mode="cache",
        )
        assert gateway.gateway_mode == "cache"

        # Test with direct_proxy mode
        gateway = GatewayCreate(
            name="Test Gateway",
            url="https://example.com",
            transport="SSE",
            gateway_mode="direct_proxy",
        )
        assert gateway.gateway_mode == "direct_proxy"

        # Test default value
        gateway = GatewayCreate(
            name="Test Gateway",
            url="https://example.com",
            transport="SSE",
        )
        assert gateway.gateway_mode == "cache"

    def test_gateway_create_with_invalid_gateway_mode(self):
        """Test GatewayCreate rejects invalid gateway_mode values."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with pytest.raises(ValidationError) as exc_info:
            GatewayCreate(
                name="Test Gateway",
                url="https://example.com",
                transport="SSE",
                gateway_mode="invalid_mode",
            )

        # Check that the error mentions the pattern validation
        assert "gateway_mode" in str(exc_info.value)

    def test_gateway_update_with_valid_gateway_modes(self):
        """Test GatewayUpdate accepts valid gateway_mode values."""
        # First-Party
        from mcpgateway.schemas import GatewayUpdate

        # Test updating to cache mode
        update = GatewayUpdate(gateway_mode="cache")
        assert update.gateway_mode == "cache"

        # Test updating to direct_proxy mode
        update = GatewayUpdate(gateway_mode="direct_proxy")
        assert update.gateway_mode == "direct_proxy"

        # Test None (no update)
        update = GatewayUpdate()
        assert update.gateway_mode is None

    def test_gateway_update_with_invalid_gateway_mode(self):
        """Test GatewayUpdate rejects invalid gateway_mode values."""
        # First-Party
        from mcpgateway.schemas import GatewayUpdate

        with pytest.raises(ValidationError) as exc_info:
            GatewayUpdate(gateway_mode="invalid_mode")

        # Check that the error mentions the pattern validation
        assert "gateway_mode" in str(exc_info.value)

    def test_gateway_read_includes_gateway_mode(self):
        """Test GatewayRead includes gateway_mode field with default."""
        # First-Party
        from mcpgateway.schemas import GatewayRead

        # Test with explicit cache mode
        gateway = GatewayRead(
            id="gw-123",
            name="Test Gateway",
            slug="test-gateway",
            url="https://example.com",
            transport="STREAMABLEHTTP",
            gateway_mode="cache",
        )
        assert gateway.gateway_mode == "cache"

        # Test with direct_proxy mode
        gateway = GatewayRead(
            id="gw-123",
            name="Test Gateway",
            slug="test-gateway",
            url="https://example.com",
            transport="STREAMABLEHTTP",
            gateway_mode="direct_proxy",
        )
        assert gateway.gateway_mode == "direct_proxy"

    @pytest.mark.parametrize(
        "oauth_config,expected",
        [
            ({"registration_method": "cimd", "client_id": "c"}, "cimd"),
            ({"registration_method": "dcr"}, "dcr"),
            ({"client_id": "c"}, None),
            (None, None),
        ],
    )
    def test_gateway_read_exposes_registration_method(self, oauth_config, expected):
        """GatewayRead mirrors oauth_config.registration_method, including through masking."""
        # First-Party
        from mcpgateway.schemas import GatewayRead

        gateway = GatewayRead(id="gw-1", name="Test Gateway", slug="test-gateway", url="https://example.com", transport="STREAMABLEHTTP", oauth_config=oauth_config)
        assert gateway.registration_method == expected
        assert gateway.masked().registration_method == expected

    def test_gateway_read_tool_count_defaults_to_zero(self):
        """GatewayRead.tool_count should default to 0 and serialize as toolCount."""
        # First-Party
        from mcpgateway.schemas import GatewayRead

        gateway = GatewayRead(
            id="gw-tc",
            name="Tool Count GW",
            slug="tool-count-gw",
            url="https://example.com",
            transport="STREAMABLEHTTP",
        )
        assert gateway.tool_count == 0
        dumped = gateway.model_dump(by_alias=True)
        assert dumped["toolCount"] == 0

    def test_gateway_read_tool_count_set_explicitly(self):
        """GatewayRead.tool_count should accept an explicit value."""
        # First-Party
        from mcpgateway.schemas import GatewayRead

        gateway = GatewayRead(
            id="gw-tc2",
            name="Tool Count GW 2",
            slug="tool-count-gw-2",
            url="https://example.com",
            transport="STREAMABLEHTTP",
            tool_count=5,
        )
        assert gateway.tool_count == 5
        dumped = gateway.model_dump(by_alias=True)
        assert dumped["toolCount"] == 5

    def test_resource_subscription_rejects_empty_subscriber_id(self):
        """ResourceSubscription should reject empty subscriber IDs."""
        # First-Party
        from mcpgateway.schemas import ResourceSubscription

        with pytest.raises(ValidationError) as exc_info:
            ResourceSubscription(uri="resource://one", subscriber_id="")

        assert "Subscriber ID cannot be empty" in str(exc_info.value)

    def test_resource_subscription_rejects_unsafe_email_like_subscriber_id(self):
        """Email-like IDs should still honor unsafe-character validation pattern."""
        # First-Party
        from mcpgateway.common.validators import SecurityValidator
        from mcpgateway.schemas import ResourceSubscription

        with patch.object(SecurityValidator, "VALIDATION_UNSAFE_URI_PATTERN", "@"):
            with pytest.raises(ValidationError) as exc_info:
                ResourceSubscription(uri="resource://one", subscriber_id="user@example.com")

        assert "Subscriber ID cannot contain HTML special characters" in str(exc_info.value)

    def test_resource_subscription_rejects_too_long_email_like_subscriber_id(self):
        """Email-like IDs should respect max-length limits."""
        # First-Party
        from mcpgateway.common.validators import SecurityValidator
        from mcpgateway.schemas import ResourceSubscription

        long_subscriber = "a" * (SecurityValidator.MAX_NAME_LENGTH + 1)
        with pytest.raises(ValidationError) as exc_info:
            ResourceSubscription(uri="resource://one", subscriber_id=long_subscriber)

        assert "Subscriber ID exceeds maximum length" in str(exc_info.value)

    @pytest.mark.parametrize(
        "schema_cls,kwargs",
        [
            (ToolCreate, {"name": "t", "integration_type": "REST", "request_type": "GET", "url": "http://x.com"}),
            (ResourceCreate, {"uri": "test://x", "name": "x", "content": ""}),
            (PromptCreate, {"name": "p", "template": "hi"}),
        ],
    )
    def test_visibility_validator_rejects_invalid_values(self, schema_cls, kwargs):
        """ToolCreate, ResourceCreate, and PromptCreate must reject invalid visibility strings."""
        with pytest.raises(ValidationError, match="literal_error"):
            schema_cls(**kwargs, visibility="bogus")


class TestGatewayCreateCamelCase:
    """Verify GatewayCreate accepts camelCase input and serializes to camelCase output.

    Regression tests for #3577 — GatewayCreate previously extended BaseModel
    directly, missing alias_generator and populate_by_name from
    BaseModelWithConfigDict, so camelCase fields were silently ignored.
    """

    def test_accepts_camel_case_fields(self):
        """GatewayCreate must accept camelCase field names."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        gw = GatewayCreate(
            name="test-gw",
            url="https://example.com",
            authType="bearer",
            authToken="tok123",
            passthroughHeaders=["X-Request-Id"],
            gatewayMode="direct_proxy",
            refreshIntervalSeconds=120,
            oneTimeAuth=True,
            caCertificate="PEM-DATA",
        )
        assert gw.auth_type == "bearer"
        assert gw.auth_token == "tok123"
        assert gw.passthrough_headers == ["X-Request-Id"]
        assert gw.gateway_mode == "direct_proxy"
        assert gw.refresh_interval_seconds == 120
        assert gw.one_time_auth is True
        assert gw.ca_certificate == "PEM-DATA"

    def test_accepts_snake_case_fields(self):
        """GatewayCreate must still accept snake_case field names."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        gw = GatewayCreate(
            name="test-gw",
            url="https://example.com",
            auth_type="basic",
            auth_username="user",
            auth_password="pass",
            passthrough_headers=["Authorization"],
            gateway_mode="cache",
        )
        assert gw.auth_type == "basic"
        assert gw.auth_username == "user"
        assert gw.auth_password == "pass"
        assert gw.passthrough_headers == ["Authorization"]
        assert gw.gateway_mode == "cache"

    def test_serializes_to_camel_case(self):
        """GatewayCreate.model_dump(by_alias=True) must use camelCase keys."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        gw = GatewayCreate(
            name="test-gw",
            url="https://example.com",
            auth_type="bearer",
            auth_token="tok",
            passthrough_headers=["X-Foo"],
            gateway_mode="direct_proxy",
            refresh_interval_seconds=300,
        )
        data = gw.model_dump(by_alias=True)
        assert "authType" in data
        assert "authToken" in data
        assert "passthroughHeaders" in data
        assert "gatewayMode" in data
        assert "refreshIntervalSeconds" in data
        # snake_case keys must NOT appear in aliased output
        assert "auth_type" not in data
        assert "passthrough_headers" not in data

    def test_consistent_with_gateway_update(self):
        """GatewayCreate and GatewayUpdate must both accept camelCase."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate, GatewayUpdate

        create = GatewayCreate(name="gw", url="https://example.com", authType="bearer", authToken="t")
        update = GatewayUpdate(authType="basic", authUsername="u", authPassword="p")
        assert create.auth_type == "bearer"
        assert update.auth_type == "basic"

        # Both must serialize identically for shared fields
        create_keys = set(create.model_dump(by_alias=True).keys())
        update_keys = set(update.model_dump(by_alias=True, exclude_none=True).keys())
        for key in update_keys:
            assert key in create_keys, f"GatewayUpdate alias '{key}' missing from GatewayCreate"


class TestMcpServerIdProductTerminologyAlias:
    """`gateway_id` request bodies may additionally spell it `mcp_server_id` (mcp-context-forge#6544).

    The API's internal field name and response key stay `gateway_id` for now — only
    request-side acceptance changes, so these tests also pin down that the output
    key is unaffected.
    """

    def test_tool_create_accepts_mcp_server_id(self):
        """ToolCreate (no camelCase alias_generator) accepts the new snake_case name."""
        # First-Party
        from mcpgateway.schemas import ToolCreate

        tool = ToolCreate(name="t", url="http://example.com", mcp_server_id="gw-1")
        assert tool.gateway_id == "gw-1"

    def test_tool_create_still_accepts_gateway_id(self):
        """The existing field name keeps working."""
        # First-Party
        from mcpgateway.schemas import ToolCreate

        tool = ToolCreate(name="t", url="http://example.com", gateway_id="gw-1")
        assert tool.gateway_id == "gw-1"

    def test_tool_update_accepts_mcp_server_id_and_camel_case(self):
        """ToolUpdate uses BaseModelWithConfigDict, so the camelCase spelling must also work."""
        # First-Party
        from mcpgateway.schemas import ToolUpdate

        assert ToolUpdate(mcp_server_id="gw-2").gateway_id == "gw-2"
        assert ToolUpdate(mcpServerId="gw-3").gateway_id == "gw-3"
        # Pre-existing spellings are unaffected.
        assert ToolUpdate(gateway_id="gw-4").gateway_id == "gw-4"
        assert ToolUpdate(gatewayId="gw-5").gateway_id == "gw-5"

    def test_resource_create_accepts_mcp_server_id(self):
        # First-Party
        from mcpgateway.schemas import ResourceCreate

        resource = ResourceCreate(uri="file:///x", name="r", content="c", mcp_server_id="gw-6")
        assert resource.gateway_id == "gw-6"

    def test_prompt_create_accepts_mcp_server_id_and_camel_case(self):
        # First-Party
        from mcpgateway.schemas import PromptCreate

        assert PromptCreate(name="p", template="t", mcp_server_id="gw-7").gateway_id == "gw-7"
        assert PromptCreate(name="p", template="t", mcpServerId="gw-8").gateway_id == "gw-8"

    def test_gateway_handshake_request_accepts_mcp_server_id(self):
        # First-Party
        from mcpgateway.schemas import GatewayHandshakeRequest

        req = GatewayHandshakeRequest(base_url="https://example.com", mcp_server_id="gw-9")
        assert req.gateway_id == "gw-9"

    def test_response_still_serializes_under_existing_key(self):
        """Output aliasing is a documented follow-up, not part of this change.

        Until it lands, the response key stays exactly what it is today
        regardless of which accepted input spelling populated the field.
        """
        # First-Party
        from mcpgateway.schemas import ToolUpdate

        data = ToolUpdate(mcp_server_id="gw-10").model_dump(by_alias=True, exclude_unset=True)
        assert data == {"gatewayId": "gw-10"}


class TestServerCreateRequestProductTerminologyAlias:
    """The virtual-server create body may use `virtual_server` as well as `server` (mcp-context-forge#6544)."""

    def test_accepts_legacy_server_key(self):
        # First-Party
        from mcpgateway.schemas import ServerCreateRequest

        payload = ServerCreateRequest.model_validate({"server": {"name": "s1"}, "team_id": None, "visibility": "public"})
        assert payload.server.name == "s1"
        assert payload.visibility == "public"

    def test_accepts_virtual_server_key(self):
        # First-Party
        from mcpgateway.schemas import ServerCreateRequest

        payload = ServerCreateRequest.model_validate({"virtual_server": {"name": "s2"}, "team_id": "team-1", "visibility": "team"})
        assert payload.server.name == "s2"
        assert payload.team_id == "team-1"


class TestProductTerminologyAliasConflicts:
    """Conflicting spellings of one field fail validation (#6544)."""

    @pytest.mark.parametrize(
        ("factory", "kwargs"),
        [
            (ToolCreate, {"name": "t", "url": "http://example.com"}),
            (ToolUpdate, {}),
            (ResourceCreate, {"uri": "file:///x", "name": "r", "content": "c"}),
            (PromptCreate, {"name": "p", "template": "t"}),
        ],
    )
    def test_conflicting_gateway_id_spellings_rejected(self, factory, kwargs):
        with pytest.raises(ValueError, match="Conflicting values"):
            factory.model_validate({**kwargs, "gateway_id": "a", "mcp_server_id": "b"})

    def test_matching_spellings_accepted(self):
        assert ToolUpdate.model_validate({"gatewayId": "a", "mcpServerId": "a"}).gateway_id == "a"

    def test_conflicting_server_keys_rejected(self):
        # First-Party
        from mcpgateway.schemas import ServerCreateRequest

        with pytest.raises(ValueError, match="Conflicting values"):
            ServerCreateRequest.model_validate({"server": {"name": "a"}, "virtual_server": {"name": "b"}})

    def test_missing_server_keys_rejected(self):
        # First-Party
        from mcpgateway.schemas import ServerCreateRequest

        with pytest.raises(ValueError):
            ServerCreateRequest.model_validate({"team_id": "t"})

    def test_openapi_property_names_unchanged(self):
        """The first accepted spelling keeps the pre-alias OpenAPI property name."""
        assert "gatewayId" in ToolUpdate.model_json_schema()["properties"]
        assert "gatewayId" in PromptCreate.model_json_schema()["properties"]
        # First-Party
        from mcpgateway.schemas import GatewayHandshakeRequest

        assert "gatewayId" in GatewayHandshakeRequest.model_json_schema()["properties"]
        assert "gateway_id" in ToolCreate.model_json_schema()["properties"]
        assert "gateway_id" in ResourceCreate.model_json_schema()["properties"]


class TestServerCreateCamelCase:
    """Verify ServerCreate accepts camelCase association fields.

    Regression tests for #6956 — ServerCreate previously extended BaseModel
    directly, so associatedTools / associatedResources were silently ignored
    while snake_case worked and responses already used camelCase.
    """

    _TOOL_ID = "550e8400e29b41d4a716446655440000"  # pragma: allowlist secret
    _RESOURCE_ID = "6ba7b8109dad11d180b400c04fd430c8"  # pragma: allowlist secret

    def test_accepts_camel_case_associated_tools(self):
        """ServerCreate must accept associatedTools (camelCase)."""
        # First-Party
        from mcpgateway.schemas import ServerCreate

        server = ServerCreate.model_validate(
            {
                "name": "test-server",
                "associatedTools": [self._TOOL_ID],
                "associatedResources": [self._RESOURCE_ID],
            }
        )
        assert server.associated_tools == [self._TOOL_ID]
        assert server.associated_resources == [self._RESOURCE_ID]

    def test_accepts_snake_case_associated_tools(self):
        """ServerCreate must still accept snake_case association fields."""
        # First-Party
        from mcpgateway.schemas import ServerCreate

        server = ServerCreate(
            name="test-server",
            associated_tools=[self._TOOL_ID],
            associated_resources=[self._RESOURCE_ID],
        )
        assert server.associated_tools == [self._TOOL_ID]
        assert server.associated_resources == [self._RESOURCE_ID]

    def test_serializes_to_camel_case(self):
        """ServerCreate.model_dump(by_alias=True) must use camelCase keys."""
        # First-Party
        from mcpgateway.schemas import ServerCreate

        server = ServerCreate(
            name="test-server",
            associated_tools=[self._TOOL_ID],
        )
        data = server.model_dump(by_alias=True)
        assert "associatedTools" in data
        assert data["associatedTools"] == [self._TOOL_ID]
        assert "associated_tools" not in data

    def test_consistent_with_server_update(self):
        """ServerCreate and ServerUpdate must both accept camelCase associations."""
        # First-Party
        from mcpgateway.schemas import ServerCreate, ServerUpdate

        create = ServerCreate.model_validate({"name": "srv", "associatedTools": [self._TOOL_ID]})
        update = ServerUpdate.model_validate({"associatedTools": [self._TOOL_ID]})
        assert create.associated_tools == [self._TOOL_ID]
        assert update.associated_tools == [self._TOOL_ID]


class TestTitleSchemas:
    """Test title field in schema models."""

    def test_tool_schemas_with_title(self):
        """Test ToolCreate, ToolUpdate, and ToolRead pass title field."""
        tool_create = ToolCreate(name="test-tool", url="http://example.com", title="My Custom Tool Title")
        assert tool_create.title == "My Custom Tool Title"

        tool_update = ToolUpdate(title="Updated Title")
        assert tool_update.title == "Updated Title"

        tool_read = ToolRead(
            id="1",
            name="test-tool",
            originalName="test-tool-original",
            url="http://example.com",
            title="Read Tool Title",
            description="Test Tool Description",
            requestType="rpc",
            integrationType="JSON",
            headers={},
            inputSchema={},
            annotations={},
            jsonpathFilter="",
            auth={"type": "none"},
            enabled=True,
            deprecated=False,
            reachable=True,
            gatewayId="gw-1",
            gatewaySlug="gw-1-slug",
            customName="test-tool-custom",
            customNameSlug="test-tool-custom-slug",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            metrics=ServerMetrics(
                total_executions=0,
                successful_executions=0,
                failed_executions=0,
                failure_rate=0.0,
            ),
        )
        assert tool_read.title == "Read Tool Title"

    def test_resource_schemas_with_title(self):
        """Test ResourceCreate, ResourceUpdate, and ResourceRead pass title field."""
        resource_create = ResourceCreate(uri="test://uri", name="test-resource", content="data", title="My Custom Resource Title")
        assert resource_create.title == "My Custom Resource Title"

        resource_update = ResourceUpdate(title="Updated Resource Title")
        assert resource_update.title == "Updated Resource Title"

        resource_read = ResourceRead(
            id="1",
            uri="test://uri",
            name="test-resource",
            title="Read Resource Title",
            description="Test Resource Description",
            mimeType="text/plain",
            size=1024,
            enabled=True,
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            metrics=ResourceMetrics(
                total_executions=0,
                successful_executions=0,
                failed_executions=0,
                failure_rate=0.0,
            ),
        )
        assert resource_read.title == "Read Resource Title"

    def test_prompt_schemas_with_title(self):
        """Test PromptCreate, PromptUpdate, and PromptRead pass title field."""
        prompt_create = PromptCreate(name="test-prompt", title="My Custom Prompt Title", template="Hello {{name}}")
        assert prompt_create.title == "My Custom Prompt Title"

        prompt_update = PromptUpdate(title="Updated Prompt Title")
        assert prompt_update.title == "Updated Prompt Title"

        prompt_read = PromptRead(
            id="1",
            name="test-prompt",
            originalName="test-prompt-original",
            customName="test-prompt-custom",
            customNameSlug="test-prompt-custom-slug",
            description="Test Prompt Description",
            template="Hello {{name}}",
            arguments=[],
            enabled=True,
            title="Read Prompt Title",
            created_at=datetime.now(timezone.utc),
            updated_at=datetime.now(timezone.utc),
            metrics=PromptMetrics(
                total_executions=0,
                successful_executions=0,
                failed_executions=0,
                failure_rate=0.0,
            ),
        )
        assert prompt_read.title == "Read Prompt Title"


class TestAuthValidationErrors:
    """Test error handling in auth validation for GatewayCreate, GatewayUpdate, A2AAgentCreate, A2AAgentUpdate."""

    def test_gateway_create_invalid_query_param_key(self):
        """Test GatewayCreate field validator rejects invalid query_param_key format."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        # Test the field validator directly by calling it
        with pytest.raises(ValueError, match="Query parameter key must start with a letter or underscore"):
            GatewayCreate.validate_auth_query_param_key("123invalid")

    def test_gateway_update_invalid_query_param_key(self):
        """Test GatewayUpdate field validator rejects invalid query_param_key format."""
        # First-Party
        from mcpgateway.schemas import GatewayUpdate

        # Test the field validator directly by calling it
        with pytest.raises(ValueError, match="Query parameter key must start with a letter or underscore"):
            GatewayUpdate.validate_auth_query_param_key("@invalid")

    def test_gateway_create_invalid_auth_type(self):
        """Test GatewayCreate rejects invalid auth_type."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with pytest.raises(ValidationError) as exc_info:
            GatewayCreate(url="http://example.com", name="test", auth_type="invalid_type")
        assert "Invalid 'auth_type'" in str(exc_info.value)

    def test_gateway_update_invalid_auth_type(self):
        """Test GatewayUpdate rejects invalid auth_type."""
        # First-Party
        from mcpgateway.schemas import GatewayUpdate

        with pytest.raises(ValidationError) as exc_info:
            GatewayUpdate(auth_type="invalid_type")
        assert "Invalid 'auth_type'" in str(exc_info.value)

    @pytest.mark.parametrize(
        ("model_name", "base_fields"),
        [
            ("create", {"name": "test", "url": "https://mcp.example.com"}),
            ("update", {}),
        ],
    )
    def test_gateway_oauth_config_accepts_allowed_post_oauth_redirect(self, model_name, base_fields):
        """Gateway POST and PUT schemas accept trusted post-OAuth redirects."""
        from mcpgateway.schemas import GatewayCreate, GatewayUpdate

        model = GatewayCreate if model_name == "create" else GatewayUpdate
        with patch("mcpgateway.schemas.settings") as mock_settings:
            mock_settings.app_domain = "https://gateway.example.com"
            mock_settings.oauth_redirect_allowed_origin = "https://app.example.org"
            gateway = model(
                **base_fields,
                oauth_config={"redirect_uri_after_oauth": "https://app.example.org/oauth-complete"},
            )

        assert gateway.oauth_config["redirect_uri_after_oauth"] == "https://app.example.org/oauth-complete"

    @pytest.mark.parametrize(
        ("model_name", "base_fields"),
        [
            ("create", {"name": "test", "url": "https://mcp.example.com"}),
            ("update", {}),
        ],
    )
    @pytest.mark.parametrize("redirect", ["", " ", None, "https://evil.example/oauth-complete", "/oauth-complete", "/\\evil.example/oauth-complete", 123])
    def test_gateway_oauth_config_rejects_invalid_post_oauth_redirect(self, model_name, base_fields, redirect):
        """Gateway POST and PUT schemas reject untrusted or malformed redirects."""
        from mcpgateway.schemas import GatewayCreate, GatewayUpdate

        model = GatewayCreate if model_name == "create" else GatewayUpdate
        with patch("mcpgateway.schemas.settings") as mock_settings:
            mock_settings.app_domain = "https://gateway.example.com"
            mock_settings.oauth_redirect_allowed_origin = "https://app.example.org"
            with pytest.raises(ValidationError, match="redirect_uri_after_oauth"):
                model(**base_fields, oauth_config={"redirect_uri_after_oauth": redirect})

    def test_a2a_agent_create_invalid_auth_type(self):
        """Test A2AAgentCreate rejects invalid auth_type."""
        # First-Party
        from mcpgateway.schemas import A2AAgentCreate

        with pytest.raises(ValidationError) as exc_info:
            A2AAgentCreate(name="test", uaid="test@example.com", auth_type="invalid_type")
        assert "Invalid 'auth_type'" in str(exc_info.value)

    def test_a2a_agent_update_invalid_auth_type(self):
        """Test A2AAgentUpdate rejects invalid auth_type."""
        # First-Party
        from mcpgateway.schemas import A2AAgentUpdate

        with pytest.raises(ValidationError) as exc_info:
            A2AAgentUpdate(auth_type="invalid_type")
        assert "Invalid 'auth_type'" in str(exc_info.value)

    def test_gateway_create_query_param_missing_key(self):
        """Test GatewayCreate validation when query param key is missing."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with patch("mcpgateway.schemas.settings") as mock_settings:
            mock_settings.insecure_allow_queryparam_auth = True

            with pytest.raises(ValidationError) as exc_info:
                GatewayCreate(
                    name="test-gateway",
                    url="http://example.com",
                    auth_type="query_param",
                    auth_query_param_value="secret123",
                    # Missing: auth_query_param_key
                )

            assert "auth_query_param_key is required" in str(exc_info.value)

    def test_gateway_create_query_param_missing_value(self):
        """Test GatewayCreate validation when query param value is missing."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with patch("mcpgateway.schemas.settings") as mock_settings:
            mock_settings.insecure_allow_queryparam_auth = True

            with pytest.raises(ValidationError) as exc_info:
                GatewayCreate(
                    name="test-gateway",
                    url="http://example.com",
                    auth_type="query_param",
                    auth_query_param_key="api_key",
                    # Missing: auth_query_param_value
                )

            assert "auth_query_param_value is required" in str(exc_info.value)

    def test_gateway_create_query_param_disabled(self):
        """Test GatewayCreate validation when query param auth is disabled."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with patch("mcpgateway.schemas.settings") as mock_settings:
            mock_settings.insecure_allow_queryparam_auth = False

            with pytest.raises(ValidationError) as exc_info:
                GatewayCreate(
                    name="test-gateway",
                    url="http://example.com",
                    auth_type="query_param",
                    auth_query_param_key="api_key",
                    auth_query_param_value="secret123",
                )

            assert "Query parameter authentication is disabled" in str(exc_info.value)
            assert "INSECURE_ALLOW_QUERYPARAM_AUTH=true" in str(exc_info.value)

    def test_gateway_create_query_param_host_not_allowed(self):
        """Test GatewayCreate validation when host is not in allowlist."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with patch("mcpgateway.schemas.settings") as mock_settings:
            mock_settings.insecure_allow_queryparam_auth = True
            mock_settings.insecure_queryparam_auth_allowed_hosts = ["allowed.com", "trusted.org"]

            with pytest.raises(ValidationError) as exc_info:
                GatewayCreate(
                    name="test-gateway",
                    url="http://forbidden.com/api",
                    auth_type="query_param",
                    auth_query_param_key="api_key",
                    auth_query_param_value="secret123",
                )

            assert "not in the allowed hosts" in str(exc_info.value)
            assert "forbidden.com" in str(exc_info.value)
            assert "allowed.com" in str(exc_info.value)

    def test_gateway_create_authheaders_empty_list(self):
        """Test GatewayCreate validation when auth_headers list is empty."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with pytest.raises(ValidationError) as exc_info:
            GatewayCreate(
                name="test-gateway",
                url="http://example.com",
                auth_type="authheaders",
                auth_headers=[],
            )

        assert "either 'auth_headers' list or both" in str(exc_info.value).lower()

    def test_gateway_create_authheaders_no_valid_keys(self):
        """Test GatewayCreate validation when auth_headers has no valid keys."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with pytest.raises(ValidationError) as exc_info:
            GatewayCreate(
                name="test-gateway",
                url="http://example.com",
                auth_type="authheaders",
                auth_headers=[
                    {"value": "only-value"},  # Missing key
                    {"key": "", "value": "empty-key"},  # Empty key
                ],
            )

        assert "at least one valid header with a key must be provided" in str(exc_info.value)

    def test_gateway_create_authheaders_invalid_key_format(self):
        """Test GatewayCreate validation when auth_headers has invalid key format."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with pytest.raises(ValidationError) as exc_info:
            GatewayCreate(
                name="test-gateway",
                url="http://example.com",
                auth_type="authheaders",
                auth_headers=[
                    {"key": "Invalid@Key!", "value": "test"},
                ],
            )

        assert "Invalid header key format" in str(exc_info.value)
        assert "Invalid@Key!" in str(exc_info.value)

    def test_gateway_create_authheaders_excessive_headers(self):
        """Test GatewayCreate validation when auth_headers exceeds limit."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        # Create 101 headers (exceeds 100 limit)
        headers = [{"key": f"Header-{i}", "value": f"value-{i}"} for i in range(101)]

        with pytest.raises(ValidationError) as exc_info:
            GatewayCreate(
                name="test-gateway",
                url="http://example.com",
                auth_type="authheaders",
                auth_headers=headers,
            )

        assert "Maximum of 100 headers allowed" in str(exc_info.value)

    def test_gateway_create_authheaders_duplicate_keys_warning(self, caplog):
        """Test GatewayCreate logs warning for duplicate header keys."""
        # Standard
        import logging

        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with caplog.at_level(logging.WARNING, logger="mcpgateway.schemas"):
            gw = GatewayCreate(
                name="test-gateway",
                url="http://example.com",
                auth_type="authheaders",
                auth_headers=[
                    {"key": "X-API-Key", "value": "first"},
                    {"key": "X-API-Key", "value": "second"},  # Duplicate
                    {"key": "Authorization", "value": "Bearer token"},
                ],
            )

        assert gw.auth_type == "authheaders"
        assert "Duplicate header keys detected" in caplog.text
        assert "X-API-Key" in caplog.text

    def test_gateway_create_authheaders_empty_value_allowed(self):
        """Test GatewayCreate allows empty header values."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        gw = GatewayCreate(
            name="test-gateway",
            url="http://example.com",
            auth_type="authheaders",
            auth_headers=[
                {"key": "X-Empty-Header", "value": ""},
                {"key": "X-Valid-Header", "value": "test"},
            ],
        )

        assert gw.auth_type == "authheaders"

    def test_gateway_create_authheaders_non_dict_items_rejected(self):
        """Test GatewayCreate rejects non-dict items in auth_headers."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with pytest.raises(ValidationError):
            GatewayCreate(
                name="test-gateway",
                url="http://example.com",
                auth_type="authheaders",
                auth_headers=[
                    "invalid-string",
                    {"key": "Valid-Header", "value": "test"},
                    None,
                ],
            )

    def test_gateway_create_authheaders_legacy_missing_key(self):
        """Test GatewayCreate validation for legacy format missing key."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with pytest.raises(ValidationError) as exc_info:
            GatewayCreate(
                name="test-gateway",
                url="http://example.com",
                auth_type="authheaders",
                auth_header_value="test-value",
                # Missing: auth_header_key
            )

        assert "either 'auth_headers' list or both 'auth_header_key' and 'auth_header_value' must be provided" in str(exc_info.value)

    def test_gateway_create_authheaders_legacy_missing_value(self):
        """Test GatewayCreate validation for legacy format missing value."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with pytest.raises(ValidationError) as exc_info:
            GatewayCreate(
                name="test-gateway",
                url="http://example.com",
                auth_type="authheaders",
                auth_header_key="X-API-Key",
                # Missing: auth_header_value
            )

        assert "either 'auth_headers' list or both 'auth_header_key' and 'auth_header_value' must be provided" in str(exc_info.value)

    def test_authentication_values_rejects_oauth(self):
        """AuthenticationValues raises ValidationError when auth_type is 'oauth'."""
        # First-Party
        from mcpgateway.schemas import AuthenticationValues

        with pytest.raises(ValidationError) as exc_info:
            AuthenticationValues(auth_type="oauth")
        assert "oauth" in str(exc_info.value).lower()

    def test_authentication_values_rejects_oauth_case_insensitive(self):
        """AuthenticationValues rejects oauth regardless of case."""
        # First-Party
        from mcpgateway.schemas import AuthenticationValues

        for value in ("OAuth", "OAUTH", "oAuth"):
            with pytest.raises(ValidationError):
                AuthenticationValues(auth_type=value)

    def test_authentication_values_accepts_valid_auth_types(self):
        """AuthenticationValues accepts basic, bearer, and authheaders."""
        # First-Party
        from mcpgateway.schemas import AuthenticationValues

        for auth_type in ("basic", "bearer", "authheaders"):
            obj = AuthenticationValues(auth_type=auth_type)
            assert obj.auth_type == auth_type


class TestGatewayIdentitySigningValidation:
    """Per-gateway sign_claims needs a configured IDENTITY_CLAIMS_SECRET."""

    @pytest.mark.parametrize("schema_name", ["GatewayCreate", "GatewayUpdate"])
    def test_sign_claims_without_secret_rejected(self, schema_name):
        """Saving sign_claims=true without a claims secret is a validation error."""
        # First-Party
        from mcpgateway import schemas

        with patch.object(schemas.settings, "identity_claims_secret", None):
            with pytest.raises(ValidationError, match="IDENTITY_CLAIMS_SECRET"):
                getattr(schemas, schema_name)(name="gw", url="http://example.com", identity_propagation={"sign_claims": True})

    @pytest.mark.parametrize("schema_name", ["GatewayCreate", "GatewayUpdate"])
    def test_sign_claims_with_secret_accepted(self, schema_name):
        """A configured claims secret lets sign_claims=true save."""
        # Third-Party
        from pydantic import SecretStr

        # First-Party
        from mcpgateway import schemas

        with patch.object(schemas.settings, "identity_claims_secret", SecretStr("x" * 40)):
            gw = getattr(schemas, schema_name)(name="gw", url="http://example.com", identity_propagation={"sign_claims": True})
        assert gw.identity_propagation == {"sign_claims": True}

    def test_sign_claims_false_needs_no_secret(self):
        """Unsigned propagation saves without a claims secret."""
        # First-Party
        from mcpgateway import schemas

        with patch.object(schemas.settings, "identity_claims_secret", None):
            schemas.GatewayCreate(name="gw", url="http://example.com", identity_propagation={"sign_claims": False})


class TestGatewayTransportValidation:
    """Test transport validation on GatewayCreate and GatewayUpdate."""

    def test_gateway_create_valid_uppercase(self):
        """GatewayCreate accepts uppercase transport values."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        gw = GatewayCreate(name="gw", url="http://example.com", transport="SSE")
        assert gw.transport == "SSE"

        gw = GatewayCreate(name="gw", url="http://example.com", transport="STREAMABLEHTTP")
        assert gw.transport == "STREAMABLEHTTP"

    def test_gateway_create_valid_lowercase(self):
        """GatewayCreate accepts lowercase and normalizes to uppercase."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        gw = GatewayCreate(name="gw", url="http://example.com", transport="sse")
        assert gw.transport == "SSE"

        gw = GatewayCreate(name="gw", url="http://example.com", transport="streamablehttp")
        assert gw.transport == "STREAMABLEHTTP"

    def test_gateway_create_valid_mixed_case(self):
        """GatewayCreate accepts mixed case and normalizes to uppercase."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        gw = GatewayCreate(name="gw", url="http://example.com", transport="Sse")
        assert gw.transport == "SSE"

        gw = GatewayCreate(name="gw", url="http://example.com", transport="StreamableHttp")
        assert gw.transport == "STREAMABLEHTTP"

    def test_gateway_create_supported_transports(self):
        """GatewayCreate accepts only SSE and STREAMABLEHTTP."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        for transport in ("SSE", "STREAMABLEHTTP"):
            gw = GatewayCreate(name="gw", url="http://example.com", transport=transport)
            assert gw.transport == transport

    def test_gateway_create_rejects_http_and_stdio(self):
        """GatewayCreate rejects HTTP and STDIO (not supported at runtime)."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        for transport in ("HTTP", "STDIO", "http", "stdio"):
            with pytest.raises(ValidationError, match="Invalid transport type"):
                GatewayCreate(name="gw", url="http://example.com", transport=transport)

    def test_gateway_create_invalid_transport(self):
        """GatewayCreate rejects invalid transport values."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with pytest.raises(ValidationError, match="Invalid transport type"):
            GatewayCreate(name="gw", url="http://example.com", transport="invalid")

    def test_gateway_create_empty_transport(self):
        """GatewayCreate rejects empty transport string."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with pytest.raises(ValidationError, match="Invalid transport type"):
            GatewayCreate(name="gw", url="http://example.com", transport="")

    def test_gateway_create_non_string_transport(self):
        """GatewayCreate rejects non-string transport values."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        with pytest.raises(ValidationError, match="Transport must be a string"):
            GatewayCreate(name="gw", url="http://example.com", transport=123)

    def test_gateway_create_whitespace_padded(self):
        """GatewayCreate strips whitespace from transport values."""
        # First-Party
        from mcpgateway.schemas import GatewayCreate

        gw = GatewayCreate(name="gw", url="http://example.com", transport=" sse ")
        assert gw.transport == "SSE"

        gw = GatewayCreate(name="gw", url="http://example.com", transport="  streamablehttp  ")
        assert gw.transport == "STREAMABLEHTTP"

    def test_gateway_update_valid_transport(self):
        """GatewayUpdate accepts valid transport values (case-insensitive)."""
        # First-Party
        from mcpgateway.schemas import GatewayUpdate

        update = GatewayUpdate(transport="SSE")
        assert update.transport == "SSE"

        update = GatewayUpdate(transport="sse")
        assert update.transport == "SSE"

    def test_gateway_update_invalid_transport(self):
        """GatewayUpdate rejects invalid transport values."""
        # First-Party
        from mcpgateway.schemas import GatewayUpdate

        with pytest.raises(ValidationError, match="Invalid transport type"):
            GatewayUpdate(transport="invalid")

    def test_gateway_update_none_transport(self):
        """GatewayUpdate accepts None for optional transport field."""
        # First-Party
        from mcpgateway.schemas import GatewayUpdate

        update = GatewayUpdate()
        assert update.transport is None

        update = GatewayUpdate(transport=None)
        assert update.transport is None

    def test_gateway_update_empty_transport(self):
        """GatewayUpdate rejects empty transport string."""
        # First-Party
        from mcpgateway.schemas import GatewayUpdate

        with pytest.raises(ValidationError, match="Invalid transport type"):
            GatewayUpdate(transport="")

    def test_gateway_update_non_string_transport(self):
        """GatewayUpdate rejects non-string transport values."""
        # First-Party
        from mcpgateway.schemas import GatewayUpdate

        with pytest.raises(ValidationError, match="Transport must be a string"):
            GatewayUpdate(transport=123)


class TestToolOutputSchemaShapes:
    """A tool may declare any JSON Schema as its outputSchema, not only an object (issue #6575)."""

    @pytest.mark.parametrize(
        "schema",
        [
            pytest.param({"type": "array", "items": {"type": "integer"}}, id="array"),
            pytest.param({"type": "string"}, id="string"),
            pytest.param({"type": "number"}, id="number"),
            pytest.param({"type": "boolean"}, id="boolean"),
        ],
    )
    def test_non_object_output_schema_is_accepted(self, schema):
        tool = ToolCreate(name="shapes", url="https://example.com/shapes", integration_type="REST", request_type="GET", output_schema=schema)
        assert tool.output_schema == schema

    @pytest.mark.parametrize("value", [pytest.param([1, 2, 3], id="list"), pytest.param("text", id="string"), pytest.param(7, id="number"), pytest.param(False, id="boolean")])
    def test_tool_result_carries_any_json_value(self, value):
        result = ToolResult(content=[], structured_content=value)
        assert result.structured_content == value


class TestMcpServerIdResponseAlias:
    """Responses carrying ``gateway_id`` also emit ``mcp_server_id`` (issue #6544)."""

    _NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)

    @classmethod
    def _tool(cls, gateway_id):
        return ToolRead.model_validate(
            {
                "id": "t1",
                "original_name": "tool",
                "request_type": "POST",
                "integration_type": "REST",
                "url": None,
                "description": None,
                "headers": None,
                "annotations": {},
                "jsonpath_filter": None,
                "auth": None,
                "input_schema": {"type": "object"},
                "created_at": cls._NOW,
                "updated_at": cls._NOW,
                "enabled": True,
                "deprecated": False,
                "reachable": True,
                "gateway_id": gateway_id,
                "name": "tool",
                "gateway_slug": "gw",
                "custom_name": "tool",
                "custom_name_slug": "tool",
            }
        )

    @classmethod
    def _resource(cls, gateway_id):
        return ResourceRead.model_validate({"id": "r1", "uri": "test://r", "name": "r", "description": None, "mime_type": None, "size": None, "created_at": cls._NOW, "updated_at": cls._NOW, "enabled": True, "gateway_id": gateway_id})

    @classmethod
    def _prompt(cls, gateway_id):
        return PromptRead.model_validate(
            {
                "id": "p1",
                "name": "p",
                "original_name": "p",
                "custom_name": "p",
                "custom_name_slug": "p",
                "description": None,
                "template": "hi",
                "arguments": [],
                "created_at": cls._NOW,
                "updated_at": cls._NOW,
                "enabled": True,
                "gateway_id": gateway_id,
            }
        )

    @pytest.mark.parametrize("model", [ToolRead, ResourceRead, PromptRead, GatewayRefreshResponse, GatewayImpactPreview])
    def test_serialization_schema_lists_alias(self, model):
        properties = model.model_json_schema(mode="serialization")["properties"]
        assert "mcpServerId" in properties
        assert "gatewayId" in properties

    @pytest.mark.parametrize("model", [ToolRead, ResourceRead, PromptRead, GatewayRefreshResponse, GatewayImpactPreview])
    def test_alias_openapi_type_matches_gateway_id(self, model):
        properties = model.model_json_schema(mode="serialization")["properties"]
        assert properties["mcpServerId"].get("type") == properties["gatewayId"].get("type")
        assert properties["mcpServerId"].get("anyOf") == properties["gatewayId"].get("anyOf")

    @pytest.mark.parametrize("build", ["_tool", "_resource", "_prompt"])
    def test_read_models_emit_both_keys_with_a_gateway(self, build):
        record = getattr(self, build)("gw-1")
        dumped = record.model_dump(by_alias=True)
        assert dumped["gatewayId"] == dumped["mcpServerId"] == "gw-1"

    @pytest.mark.parametrize("build", ["_tool", "_resource", "_prompt"])
    def test_read_models_emit_null_alias_without_a_gateway(self, build):
        dumped = getattr(self, build)(None).model_dump(by_alias=True)
        assert dumped["gatewayId"] is None
        assert dumped["mcpServerId"] is None

    @pytest.mark.parametrize("build", ["_tool", "_resource", "_prompt"])
    def test_exclude_none_drops_alias_with_gateway_id(self, build):
        dumped = getattr(self, build)(None).model_dump(by_alias=True, exclude_none=True)
        assert "gatewayId" not in dumped
        assert "mcpServerId" not in dumped

    @pytest.mark.parametrize("build", ["_tool", "_resource", "_prompt"])
    def test_json_key_order_is_unchanged_by_the_alias(self, build):
        keys = list(getattr(self, build)("gw-1").model_dump(by_alias=True))
        assert keys[0] == "id"
        assert keys[-1] == "mcpServerId"

    def test_refresh_response_emits_both_keys(self):
        response = GatewayRefreshResponse(gateway_id="gw-1", duration_ms=1, refreshed_at=datetime.now(timezone.utc))
        dumped = response.model_dump(by_alias=True)
        assert dumped["gatewayId"] == dumped["mcpServerId"] == "gw-1"

    def test_impact_preview_emits_both_keys(self):
        dumped = GatewayImpactPreview(gateway_id="gw-1", servers=[]).model_dump(by_alias=True)
        assert dumped["gatewayId"] == dumped["mcpServerId"] == "gw-1"

    def test_alias_in_response_body_is_ignored_on_input(self):
        response = GatewayImpactPreview.model_validate({"gateway_id": "gw-1", "servers": [], "mcp_server_id": "other"})
        assert response.mcp_server_id == "gw-1"


class TestVirtualServerIdAlias:
    """``server_id`` also reads and writes as ``virtual_server_id`` (issue #6544)."""

    _NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)

    def test_interface_response_emits_both_keys(self):
        interface = ServerInterfaceRead(id="i1", server_id="srv-1", protocol="a2a", binding="https://agent.example.com/a2a", enabled=True, created_at=self._NOW, updated_at=self._NOW)
        dumped = interface.model_dump()
        assert dumped["server_id"] == dumped["virtual_server_id"] == "srv-1"

    def test_interface_serialization_schema_lists_alias(self):
        properties = ServerInterfaceRead.model_json_schema(mode="serialization")["properties"]
        assert properties["virtual_server_id"]["type"] == properties["server_id"]["type"] == "string"

    @pytest.mark.parametrize("key", ["server_id", "serverId", "virtual_server_id", "virtualServerId"])
    def test_tool_preview_request_accepts_every_spelling(self, key):
        assert ToolPreviewRequest.model_validate({key: "srv-1"}).server_id == "srv-1"

    @pytest.mark.parametrize("mode", ["validation", "serialization"])
    def test_tool_preview_request_schema_keeps_its_property_name(self, mode):
        """The aliases do not rename the OpenAPI property, so generated clients keep their wire name (#6544)."""
        assert list(ToolPreviewRequest.model_json_schema(mode=mode)["properties"]) == ["arguments", "serverId"]

    def test_tool_preview_request_without_a_server_stays_global(self):
        assert ToolPreviewRequest().server_id is None

    def test_tool_preview_request_accepts_identical_spellings(self):
        assert ToolPreviewRequest.model_validate({"server_id": "srv-1", "virtual_server_id": "srv-1"}).server_id == "srv-1"

    def test_tool_preview_request_rejects_conflicting_spellings(self):
        with pytest.raises(ValidationError, match="Conflicting values"):
            ToolPreviewRequest.model_validate({"server_id": "srv-1", "virtual_server_id": "srv-2"})

    def test_tool_preview_request_still_validates_length(self):
        with pytest.raises(ValidationError):
            ToolPreviewRequest.model_validate({"virtual_server_id": "x" * 37})


class TestA2AAgentSkills:
    """Skills are a typed top-level field on A2A agent create and update schemas."""

    VALID_SKILL = {"id": "summarize", "name": "Summarize", "description": "Summarize text", "tags": ["text"]}

    def test_create_accepts_valid_skill_and_keeps_capabilities_untouched(self):
        from mcpgateway.schemas import A2AAgentCreate

        agent = A2AAgentCreate(name="a", endpoint_url="https://agent.example.com", capabilities={"streaming": True}, skills=[self.VALID_SKILL])

        assert agent.skills[0].tags == ["text"]
        assert agent.capabilities == {"streaming": True}

    @pytest.mark.parametrize("missing", ["id", "name", "description", "tags"])
    def test_create_rejects_skill_missing_required_key(self, missing):
        from mcpgateway.schemas import A2AAgentCreate

        skill = {k: v for k, v in self.VALID_SKILL.items() if k != missing}
        with pytest.raises(ValidationError):
            A2AAgentCreate(name="a", endpoint_url="https://agent.example.com", skills=[skill])

    def test_update_with_only_skills_leaves_capabilities_unset(self):
        from mcpgateway.schemas import A2AAgentUpdate

        update = A2AAgentUpdate(skills=[self.VALID_SKILL])

        assert update.model_fields_set == {"skills"}

    def test_update_rejects_skill_without_tags(self):
        from mcpgateway.schemas import A2AAgentUpdate

        with pytest.raises(ValidationError):
            A2AAgentUpdate(skills=[{"id": "s", "name": "n", "description": "d"}])

    def test_skill_keeps_extra_agent_card_fields(self):
        from mcpgateway.schemas import A2AAgentCreate

        agent = A2AAgentCreate(name="a", endpoint_url="https://agent.example.com", skills=[{**self.VALID_SKILL, "examples": ["x"]}])

        assert agent.skills[0].model_dump()["examples"] == ["x"]

    @pytest.mark.parametrize("field,value", [("name", "<script>alert(1)</script>"), ("description", "<img src=x onerror=alert(1)>"), ("id", "<script>x</script>")])
    def test_skill_rejects_markup(self, field, value):
        from mcpgateway.schemas import A2AAgentSkill

        with pytest.raises(ValidationError):
            A2AAgentSkill(**{**self.VALID_SKILL, field: value})

    def test_skill_rejects_markup_in_tag(self):
        from mcpgateway.schemas import A2AAgentSkill

        with pytest.raises(ValidationError):
            A2AAgentSkill(**{**self.VALID_SKILL, "tags": ["<script>x</script>"]})

    def test_skill_rejects_oversized_values(self):
        from mcpgateway.schemas import A2AAgentSkill

        with pytest.raises(ValidationError):
            A2AAgentSkill(**{**self.VALID_SKILL, "tags": ["x" * 100000]})
        with pytest.raises(ValidationError):
            A2AAgentSkill(**{**self.VALID_SKILL, "tags": ["t"] * 51})
        with pytest.raises(ValidationError):
            A2AAgentSkill(**{**self.VALID_SKILL, "name": "n" * 100000})

    def test_skill_rejects_deeply_nested_extra_field(self):
        from mcpgateway.schemas import A2AAgentSkill

        nested: dict = {}
        for _ in range(500):
            nested = {"a": nested}
        with pytest.raises(ValidationError):
            A2AAgentSkill(**{**self.VALID_SKILL, "extra": nested})

    def test_create_and_update_reject_too_many_skills(self):
        from mcpgateway.schemas import A2AAgentCreate, A2AAgentUpdate

        skills = [{**self.VALID_SKILL, "id": f"s{i}"} for i in range(101)]
        with pytest.raises(ValidationError):
            A2AAgentCreate(name="a", endpoint_url="https://agent.example.com", skills=skills)
        with pytest.raises(ValidationError):
            A2AAgentUpdate(skills=skills)

    def test_create_and_update_reject_duplicate_skill_ids(self):
        from mcpgateway.schemas import A2AAgentCreate, A2AAgentUpdate

        with pytest.raises(ValidationError, match="Duplicate skill id"):
            A2AAgentCreate(name="a", endpoint_url="https://agent.example.com", skills=[self.VALID_SKILL, self.VALID_SKILL])
        with pytest.raises(ValidationError, match="Duplicate skill id"):
            A2AAgentUpdate(skills=[self.VALID_SKILL, self.VALID_SKILL])
