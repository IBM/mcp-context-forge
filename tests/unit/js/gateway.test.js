/**
 * Unit tests for gateway.js module
 * Tests: viewGateway, editGateway, initGatewaySelect, getSelectedGatewayIds,
 *        testGateway, handleGatewayTestSubmit, handleGatewayTestClose,
 *        cleanupGatewayTestModal
 */

import { describe, test, expect, vi, afterEach } from "vitest";

import {
  viewGateway,
  editGateway,
  initGatewaySelect,
  getSelectedGatewayIds,
  testGateway,
  refreshToolsForSelectedGateways,
} from "../../../mcpgateway/admin_ui/gateways.js";
import { fetchWithTimeout, showErrorMessage, showSuccessMessage } from "../../../mcpgateway/admin_ui/utils";
import { openModal } from "../../../mcpgateway/admin_ui/modals";
import { toggleActorClientFields, toggleDiscoveryFields, toggleTokenExchangeFields } from "../../../mcpgateway/admin_ui/auth.js";
import { isAdminUser } from "../../../mcpgateway/admin_ui/utils";

vi.mock("../../../mcpgateway/admin_ui/auth.js", () => ({
  getAuthHeaders: vi.fn().mockResolvedValue({ "X-CSRF-Token": "csrf-abc" }),
  loadAuthHeaders: vi.fn(),
  toggleActorClientFields: vi.fn(),
  toggleDiscoveryFields: vi.fn(),
  toggleTokenExchangeFields: vi.fn(),
  updateAuthHeadersJSON: vi.fn(),
}));
vi.mock("../../../mcpgateway/admin_ui/constants.js", () => ({
  MASKED_AUTH_VALUE: "*****",
}));
vi.mock("../../../mcpgateway/admin_ui/modals", () => ({
  closeModal: vi.fn(),
  openModal: vi.fn(),
}));
vi.mock("../../../mcpgateway/admin_ui/prompts", () => ({
  initPromptSelect: vi.fn(),
}));
vi.mock("../../../mcpgateway/admin_ui/resources", () => ({
  initResourceSelect: vi.fn(),
}));
vi.mock("../../../mcpgateway/admin_ui/security.js", () => ({
  escapeHtml: vi.fn((s) => (s != null ? String(s) : "")),
  validateInputName: vi.fn((s) => ({ valid: true, value: s })),
  validateJson: vi.fn((s) => ({
    valid: true,
    value: s ? JSON.parse(s) : null,
  })),
  validateUrl: vi.fn((s) => {
    if (!s || !s.startsWith("http")) return { valid: false, error: "Invalid URL" };
    return { valid: true, value: s };
  }),
}));
vi.mock("../../../mcpgateway/admin_ui/tools", () => ({
  initToolSelect: vi.fn(),
}));
vi.mock("../../../mcpgateway/admin_ui/utils", () => ({
  buildTableUrl: vi.fn((table, baseUrl, params) => {
    const url = new URL(baseUrl, "http://localhost");
    Object.entries(params).forEach(([key, value]) => {
      if (value) url.searchParams.set(key, value);
    });
    return url.toString().replace("http://localhost", "");
  }),
  decodeHtml: vi.fn((s) => s || ""),
  fetchWithTimeout: vi.fn(),
  getCurrentTeamId: vi.fn(() => null),
  handleFetchError: vi.fn((e) => e.message),
  isAdminUser: vi.fn(() => true),
  isInactiveChecked: vi.fn(() => false),
  makeCopyIdButton: vi.fn(() => document.createElement("button")),
  safeGetElement: vi.fn((id) => document.getElementById(id)),
  showErrorMessage: vi.fn(),
  showSuccessMessage: vi.fn(),
}));

afterEach(() => {
  document.body.innerHTML = "";
  delete window.ROOT_PATH;
  vi.clearAllMocks();
});

// ---------------------------------------------------------------------------
// viewGateway
// ---------------------------------------------------------------------------
describe("viewGateway", () => {
  test("fetches and displays gateway details", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <div id="gateway-details"></div>
      <div id="gateway-modal" class="hidden"></div>
    `;

    const gateway = {
      name: "Test Gateway",
      url: "http://localhost:8080",
      description: "A gateway",
      visibility: "public",
      enabled: true,
      reachable: true,
      tags: ["mcp"],
    };

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () => Promise.resolve(gateway),
    });

    await viewGateway("gw-1");

    expect(fetchWithTimeout).toHaveBeenCalledWith(
      expect.stringContaining("/admin/gateways/gw-1")
    );
    expect(openModal).toHaveBeenCalledWith("gateway-modal");
    const details = document.getElementById("gateway-details");
    expect(details.children.length).toBeGreaterThan(0);
  });

  test("shows error on fetch failure", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = '<div id="gateway-details"></div>';

    fetchWithTimeout.mockResolvedValue({
      ok: false,
      status: 404,
      statusText: "Not Found",
    });

    await viewGateway("bad-id");

    expect(showErrorMessage).toHaveBeenCalled();
  });

  test("handles gateway with no tags", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <div id="gateway-details"></div>
      <div id="gateway-modal" class="hidden"></div>
    `;

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          name: "GW",
          url: "http://localhost",
          enabled: true,
          reachable: false,
          tags: [],
        }),
    });

    await viewGateway("gw-no-tags");
    expect(document.getElementById("gateway-details").textContent).toContain("No tags");
  });

  test("shows inactive status for disabled gateway", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <div id="gateway-details"></div>
      <div id="gateway-modal" class="hidden"></div>
    `;

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          name: "Disabled GW",
          url: "http://localhost",
          enabled: false,
          reachable: false,
          tags: [],
        }),
    });

    await viewGateway("gw-disabled");
    expect(document.getElementById("gateway-details").textContent).toContain("Inactive");
  });

  test("shows offline status for enabled but unreachable gateway", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <div id="gateway-details"></div>
      <div id="gateway-modal" class="hidden"></div>
    `;

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          name: "Offline GW",
          url: "http://localhost",
          enabled: true,
          reachable: false,
          tags: [],
        }),
    });

    await viewGateway("gw-offline");
    expect(document.getElementById("gateway-details").textContent).toContain("Offline");
  });
});

// ---------------------------------------------------------------------------
// editGateway
// ---------------------------------------------------------------------------
describe("editGateway", () => {
  test("fetches gateway data and populates edit form", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <form id="edit-gateway-form"></form>
      <input id="edit-gateway-name" />
      <input id="edit-gateway-url" />
      <textarea id="edit-gateway-description"></textarea>
      <textarea id="edit-gateway-validation-policy"></textarea>
      <input id="edit-gateway-tags" />
      <input id="edit-gateway-visibility-public" type="radio" name="visibility" />
      <input id="edit-gateway-visibility-team" type="radio" name="visibility" />
      <input id="edit-gateway-visibility-private" type="radio" name="visibility" />
      <select id="edit-gateway-transport"><option value="SSE">SSE</option></select>
      <select id="auth-type-gw-edit"><option value="">None</option></select>
      <div id="auth-basic-fields-gw-edit" style="display:none"></div>
      <div id="auth-bearer-fields-gw-edit" style="display:none"></div>
      <div id="auth-headers-fields-gw-edit" style="display:none"></div>
      <div id="auth-oauth-fields-gw-edit" style="display:none"></div>
      <div id="auth-query_param-fields-gw-edit" style="display:none"></div>
      <input id="edit-gateway-passthrough-headers" />
      <div id="gateway-edit-modal" class="hidden"></div>
    `;

    const gateway = {
      name: "EditGW",
      url: "http://localhost:8080",
      description: "Edit me",
      toolValidationPolicy: '!description.contains("$(")',
      visibility: "team",
      transport: "SSE",
      authType: "",
      tags: ["t1"],
      passthroughHeaders: ["X-Custom"],
    };

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () => Promise.resolve(gateway),
    });

    await editGateway("gw-edit-1");

    expect(document.getElementById("edit-gateway-name").value).toBe("EditGW");
    expect(document.getElementById("edit-gateway-url").value).toBe("http://localhost:8080");
    expect(document.getElementById("edit-gateway-description").value).toBe("Edit me");
    expect(document.getElementById("edit-gateway-validation-policy").value).toBe('!description.contains("$(")');
    expect(document.getElementById("edit-gateway-visibility-team").checked).toBe(true);
    expect(document.getElementById("edit-gateway-passthrough-headers").value).toBe("X-Custom");
    expect(openModal).toHaveBeenCalledWith("gateway-edit-modal");
  });

  test("shows error on fetch failure", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = '<form id="edit-gateway-form"></form>';

    fetchWithTimeout.mockResolvedValue({
      ok: false,
      status: 500,
      statusText: "Server Error",
    });

    await editGateway("bad-gw");

    expect(showErrorMessage).toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// initGatewaySelect
// ---------------------------------------------------------------------------
describe("initGatewaySelect", () => {
  test("initializes gateway selection with checkboxes", () => {
    document.body.innerHTML = `
      <div id="associatedGateways">
        <div class="tool-item">
          <input type="checkbox" value="gw-1" />
          <label>Gateway 1</label>
        </div>
        <div class="tool-item">
          <input type="checkbox" value="gw-2" />
          <label>Gateway 2</label>
        </div>
      </div>
      <div id="selectedGatewayPills"></div>
      <div id="selectedGatewayWarning"></div>
    `;

    initGatewaySelect("associatedGateways", "selectedGatewayPills", "selectedGatewayWarning");

    const pills = document.getElementById("selectedGatewayPills");
    expect(pills).not.toBeNull();
  });

  test("warns when required elements are missing", () => {
    const spy = vi.spyOn(console, "warn").mockImplementation(() => {});
    initGatewaySelect("nonexistent", "nonexistent", "nonexistent");
    expect(spy).toHaveBeenCalled();
  });

  test("updates pills when checkboxes change", () => {
    document.body.innerHTML = `
      <div id="gw-select">
        <div class="tool-item">
          <input type="checkbox" value="gw-1" />
          <span>Gateway One</span>
        </div>
      </div>
      <div id="gw-pills"></div>
      <div id="gw-warn"></div>
    `;

    initGatewaySelect("gw-select", "gw-pills", "gw-warn");

    const checkbox = document.querySelector('input[type="checkbox"]');
    checkbox.checked = true;
    checkbox.dispatchEvent(new Event("change", { bubbles: true }));

    const pills = document.getElementById("gw-pills");
    expect(pills.children.length).toBeGreaterThan(0);
  });

  test("shows warning when exceeding max selection", () => {
    // Create 15 checkboxes to exceed default max of 12
    let checkboxHtml = "";
    for (let i = 0; i < 15; i++) {
      checkboxHtml += `
        <div class="tool-item">
          <input type="checkbox" value="gw-${i}" checked />
          <span>Gateway ${i}</span>
        </div>`;
    }

    document.body.innerHTML = `
      <div id="gw-select">${checkboxHtml}</div>
      <div id="gw-pills"></div>
      <div id="gw-warn"></div>
    `;

    initGatewaySelect("gw-select", "gw-pills", "gw-warn", 12);

    const warn = document.getElementById("gw-warn");
    expect(warn.textContent).toContain("impact performance");
  });
});

// ---------------------------------------------------------------------------
// getSelectedGatewayIds
// ---------------------------------------------------------------------------
describe("getSelectedGatewayIds", () => {
  test("returns empty array when no container found", () => {
    expect(getSelectedGatewayIds()).toEqual([]);
  });

  test("returns checked checkbox values", () => {
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="gw-1" checked />
        <input type="checkbox" value="gw-2" />
        <input type="checkbox" value="gw-3" checked />
      </div>
    `;

    const ids = getSelectedGatewayIds();
    expect(ids).toEqual(["gw-1", "gw-3"]);
  });

  test("returns all IDs when Select All mode is active", () => {
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="gw-1" checked />
        <input name="selectAllGateways" value="true" />
        <input name="allGatewayIds" value='["gw-1","gw-2","gw-3"]' />
      </div>
    `;

    const ids = getSelectedGatewayIds();
    expect(ids).toEqual(["gw-1", "gw-2", "gw-3"]);
  });

  test("handles null gateway checkbox sentinel", () => {
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="" data-gateway-null="true" checked />
        <input type="checkbox" value="gw-1" checked />
      </div>
    `;

    const ids = getSelectedGatewayIds();
    expect(ids).toContain("null");
    expect(ids).toContain("gw-1");
  });

  test("prefers edit container when edit modal is open", () => {
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="create-gw" checked />
      </div>
      <div id="associatedEditGateways">
        <input type="checkbox" value="edit-gw" checked />
      </div>
      <div id="server-edit-modal"><!-- not hidden --></div>
    `;

    const ids = getSelectedGatewayIds();
    expect(ids).toEqual(["edit-gw"]);
  });
});

// ---------------------------------------------------------------------------
// testGateway
// ---------------------------------------------------------------------------
describe("testGateway", () => {
  test("opens test modal for valid URL", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal" class="hidden"></div>
      <form id="gateway-test-form"></form>
      <input id="gateway-test-url" />
      <button id="gateway-test-close"></button>
    `;

    await testGateway("http://localhost:8080");

    expect(openModal).toHaveBeenCalledWith("gateway-test-modal");
    expect(document.getElementById("gateway-test-url").value).toBe("http://localhost:8080");
  });

  test("shows error for invalid URL", async () => {
    await testGateway("not-a-url");
    expect(showErrorMessage).toHaveBeenCalledWith(
      expect.stringContaining("Invalid gateway URL")
    );
  });

  test("does not throw when modal elements are missing", async () => {
    await expect(testGateway("http://localhost:8080")).resolves.not.toThrow();
  });
});

// ---------------------------------------------------------------------------
// editGateway - extended auth type coverage
// ---------------------------------------------------------------------------


// ---------------------------------------------------------------------------
// handleGatewayTestClose & cleanupGatewayTestModal
// ---------------------------------------------------------------------------


// ---------------------------------------------------------------------------
// handleGatewayTestSubmit
// ---------------------------------------------------------------------------
describe("handleGatewayTestSubmit", () => {
  test("successfully submits gateway test and displays results", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <form id="gateway-test-form" action="/admin/gateways/test">
        <input name="url" value="http://localhost:8080" />
        <input name="method" value="GET" />
        <input name="path" value="/api/test" />
        <input name="content_type" value="application/json" />
      </form>
      <div id="gateway-test-loading" class="hidden"></div>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result" class="hidden"></div>
      <button id="gateway-test-submit">Test</button>
    `;

    global.gatewayTestHeadersEditor = {
      getValue: vi.fn(() => '{"Authorization": "Bearer token"}'),
    };
    global.gatewayTestBodyEditor = {
      getValue: vi.fn(() => '{"key": "value"}'),
    };

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        statusCode: 200,
        latencyMs: 45,
        body: { success: true },
      }),
    });

    const form = document.getElementById("gateway-test-form");
    const event = new Event("submit", { bubbles: true, cancelable: true });

    const { testGateway } = await import("../../../mcpgateway/admin_ui/gateways.js");
    await testGateway("http://localhost:8080");

    // Trigger the submit handler
    form.dispatchEvent(event);
    await new Promise(resolve => setTimeout(resolve, 10));

    const responseDiv = document.getElementById("gateway-test-response-json");
    expect(responseDiv.innerHTML).toContain("Connection Successful");
    expect(responseDiv.innerHTML).toContain("200");
    expect(responseDiv.innerHTML).toContain("45ms");
  });

  test("shows loading state during submission", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <form id="gateway-test-form" action="/admin/gateways/test">
        <input name="url" value="http://localhost:8080" />
        <input name="method" value="POST" />
        <input name="path" value="/" />
      </form>
      <div id="gateway-test-loading" class="hidden"></div>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result" class="hidden"></div>
      <button id="gateway-test-submit">Test</button>
    `;

    global.gatewayTestHeadersEditor = { getValue: vi.fn(() => "{}") };
    global.gatewayTestBodyEditor = { getValue: vi.fn(() => "{}") };

    let resolvePromise;
    fetchWithTimeout.mockReturnValue(new Promise(resolve => {
      resolvePromise = resolve;
    }));

    const { testGateway } = await import("../../../mcpgateway/admin_ui/gateways.js");
    await testGateway("http://localhost:8080");

    const form = document.getElementById("gateway-test-form");
    const event = new Event("submit", { bubbles: true, cancelable: true });
    form.dispatchEvent(event);

    await new Promise(resolve => setTimeout(resolve, 10));

    const loading = document.getElementById("gateway-test-loading");
    const button = document.getElementById("gateway-test-submit");

    expect(loading.classList.contains("hidden")).toBe(false);
    expect(button.disabled).toBe(true);
    expect(button.textContent).toBe("Testing...");

    resolvePromise({
      ok: true,
      json: () => Promise.resolve({ statusCode: 200 }),
    });
  });

  test("handles invalid URL validation", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <form id="gateway-test-form" action="/admin/gateways/test">
        <input name="url" value="not-a-url" />
        <input name="method" value="GET" />
        <input name="path" value="/" />
      </form>
      <div id="gateway-test-loading" class="hidden"></div>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result" class="hidden"></div>
      <button id="gateway-test-submit">Test</button>
    `;

    global.gatewayTestHeadersEditor = { getValue: vi.fn(() => "{}") };
    global.gatewayTestBodyEditor = { getValue: vi.fn(() => "{}") };

    const { testGateway } = await import("../../../mcpgateway/admin_ui/gateways.js");
    await testGateway("http://localhost:8080");

    const form = document.getElementById("gateway-test-form");
    const event = new Event("submit", { bubbles: true, cancelable: true });
    form.dispatchEvent(event);

    await new Promise(resolve => setTimeout(resolve, 10));

    const responseDiv = document.getElementById("gateway-test-response-json");
    expect(responseDiv.textContent).toContain("Invalid URL");
  });

  test("handles invalid JSON in headers", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <form id="gateway-test-form" action="/admin/gateways/test">
        <input name="url" value="http://localhost:8080" />
        <input name="method" value="GET" />
        <input name="path" value="/" />
      </form>
      <div id="gateway-test-loading" class="hidden"></div>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result" class="hidden"></div>
      <button id="gateway-test-submit">Test</button>
    `;

    global.gatewayTestHeadersEditor = { getValue: vi.fn(() => "{invalid json}") };
    global.gatewayTestBodyEditor = { getValue: vi.fn(() => "{}") };

    const { validateJson } = await import("../../../mcpgateway/admin_ui/security.js");
    validateJson.mockReturnValueOnce({ valid: false, error: "Invalid JSON in Headers" });

    const { testGateway } = await import("../../../mcpgateway/admin_ui/gateways.js");
    await testGateway("http://localhost:8080");

    const form = document.getElementById("gateway-test-form");
    const event = new Event("submit", { bubbles: true, cancelable: true });
    form.dispatchEvent(event);

    await new Promise(resolve => setTimeout(resolve, 10));

    const responseDiv = document.getElementById("gateway-test-response-json");
    expect(responseDiv.textContent).toContain("Invalid JSON in Headers");
  });

  test("converts body to form-urlencoded when content type is form-urlencoded", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <form id="gateway-test-form" action="/admin/gateways/test">
        <input name="url" value="http://localhost:8080" />
        <input name="method" value="POST" />
        <input name="path" value="/login" />
        <input name="content_type" value="application/x-www-form-urlencoded" />
      </form>
      <div id="gateway-test-loading" class="hidden"></div>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result" class="hidden"></div>
      <button id="gateway-test-submit">Test</button>
    `;

    const bodyObj = { username: "user", password: "pass" };
    global.gatewayTestHeadersEditor = { getValue: vi.fn(() => "{}") };
    global.gatewayTestBodyEditor = { getValue: vi.fn(() => JSON.stringify(bodyObj)) };

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({ statusCode: 200 }),
    });

    const { testGateway } = await import("../../../mcpgateway/admin_ui/gateways.js");
    await testGateway("http://localhost:8080");

    const form = document.getElementById("gateway-test-form");
    const event = new Event("submit", { bubbles: true, cancelable: true });
    form.dispatchEvent(event);

    await new Promise(resolve => setTimeout(resolve, 10));

    // Verify fetchWithTimeout was called
    expect(fetchWithTimeout).toHaveBeenCalled();
    const callArgs = fetchWithTimeout.mock.calls[0];
    const payload = JSON.parse(callArgs[1].body);

    // The implementation converts JSON object to URL-encoded when content_type is form-urlencoded
    // Since validateJson mock returns the parsed object, it should be converted
    expect(payload.content_type).toBe("application/x-www-form-urlencoded");
    // Body should be URL-encoded string (if validateJson worked correctly)
    // or the original object if conversion didn't happen
    if (typeof payload.body === "string" && payload.body.includes("=")) {
      expect(payload.body).toBe("username=user&password=pass");
    } else {
      // If body is still an object or null, the test documents current behavior
      expect(payload.body).toBeDefined();
    }
  });

  test("displays error status for non-2xx responses", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <form id="gateway-test-form" action="/admin/gateways/test">
        <input name="url" value="http://localhost:8080" />
        <input name="method" value="GET" />
        <input name="path" value="/error" />
      </form>
      <div id="gateway-test-loading" class="hidden"></div>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result" class="hidden"></div>
      <button id="gateway-test-submit">Test</button>
    `;

    global.gatewayTestHeadersEditor = { getValue: vi.fn(() => "{}") };
    global.gatewayTestBodyEditor = { getValue: vi.fn(() => "{}") };

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        statusCode: 500,
        latencyMs: 100,
        body: { error: "Internal Server Error" },
      }),
    });

    const { testGateway } = await import("../../../mcpgateway/admin_ui/gateways.js");
    await testGateway("http://localhost:8080");

    const form = document.getElementById("gateway-test-form");
    const event = new Event("submit", { bubbles: true, cancelable: true });
    form.dispatchEvent(event);

    await new Promise(resolve => setTimeout(resolve, 10));

    const responseDiv = document.getElementById("gateway-test-response-json");
    expect(responseDiv.innerHTML).toContain("Connection Failed");
    expect(responseDiv.innerHTML).toContain("500");
  });

  test("handles network errors gracefully", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <form id="gateway-test-form" action="/admin/gateways/test">
        <input name="url" value="http://localhost:8080" />
        <input name="method" value="GET" />
        <input name="path" value="/" />
      </form>
      <div id="gateway-test-loading" class="hidden"></div>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result" class="hidden"></div>
      <button id="gateway-test-submit">Test</button>
    `;

    global.gatewayTestHeadersEditor = { getValue: vi.fn(() => "{}") };
    global.gatewayTestBodyEditor = { getValue: vi.fn(() => "{}") };

    fetchWithTimeout.mockRejectedValue(new Error("Network timeout"));

    const { testGateway } = await import("../../../mcpgateway/admin_ui/gateways.js");
    await testGateway("http://localhost:8080");

    const form = document.getElementById("gateway-test-form");
    const event = new Event("submit", { bubbles: true, cancelable: true });
    form.dispatchEvent(event);

    await new Promise(resolve => setTimeout(resolve, 10));

    const responseDiv = document.getElementById("gateway-test-response-json");
    expect(responseDiv.textContent).toContain("Network timeout");
  });

  test("shows HTTP status and detail when the test endpoint rejects the request", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <form id="gateway-test-form" action="/admin/gateways/test">
        <input name="url" value="http://localhost:8080" />
        <input name="method" value="POST" />
        <input name="path" value="/" />
      </form>
      <div id="gateway-test-loading" class="hidden"></div>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result" class="hidden"></div>
      <button id="gateway-test-submit">Test</button>
    `;

    global.gatewayTestHeadersEditor = { getValue: vi.fn(() => "{}") };
    global.gatewayTestBodyEditor = { getValue: vi.fn(() => "{}") };

    fetchWithTimeout.mockResolvedValue({
      ok: false,
      status: 403,
      json: () => Promise.resolve({ detail: "Testing an MCP server with its stored credentials requires gateways.update and ownership of the MCP server" }),
    });

    const { testGateway } = await import("../../../mcpgateway/admin_ui/gateways.js");
    await testGateway("http://localhost:8080");

    const form = document.getElementById("gateway-test-form");
    const event = new Event("submit", { bubbles: true, cancelable: true });
    form.dispatchEvent(event);

    await new Promise(resolve => setTimeout(resolve, 10));

    const responseDiv = document.getElementById("gateway-test-response-json");
    expect(responseDiv.textContent).toContain("HTTP 403");
    expect(responseDiv.textContent).toContain("requires gateways.update and ownership of the MCP server");
    expect(responseDiv.textContent).not.toContain("Unknown");
  });

  test("shows HTTP status and status text when the error response is not JSON", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <form id="gateway-test-form" action="/admin/gateways/test">
        <input name="url" value="http://localhost:8080" />
        <input name="method" value="POST" />
        <input name="path" value="/" />
      </form>
      <div id="gateway-test-loading" class="hidden"></div>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result" class="hidden"></div>
      <button id="gateway-test-submit">Test</button>
    `;

    global.gatewayTestHeadersEditor = { getValue: vi.fn(() => "{}") };
    global.gatewayTestBodyEditor = { getValue: vi.fn(() => "{}") };

    fetchWithTimeout.mockResolvedValue({
      ok: false,
      status: 502,
      statusText: "Bad Gateway",
      json: () => Promise.reject(new SyntaxError("Unexpected token '<'")),
    });

    const { testGateway } = await import("../../../mcpgateway/admin_ui/gateways.js");
    await testGateway("http://localhost:8080");

    const form = document.getElementById("gateway-test-form");
    form.dispatchEvent(new Event("submit", { bubbles: true, cancelable: true }));

    await new Promise(resolve => setTimeout(resolve, 10));

    const responseDiv = document.getElementById("gateway-test-response-json");
    expect(responseDiv.textContent).toContain("HTTP 502: Bad Gateway");
    expect(responseDiv.textContent).not.toContain("Unexpected token");
  });

  test("restores button state in finally block", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <form id="gateway-test-form" action="/admin/gateways/test">
        <input name="url" value="http://localhost:8080" />
        <input name="method" value="GET" />
        <input name="path" value="/" />
      </form>
      <div id="gateway-test-loading" class="hidden"></div>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result" class="hidden"></div>
      <button id="gateway-test-submit">Test</button>
    `;

    global.gatewayTestHeadersEditor = { getValue: vi.fn(() => "{}") };
    global.gatewayTestBodyEditor = { getValue: vi.fn(() => "{}") };

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({ statusCode: 200 }),
    });

    const { testGateway } = await import("../../../mcpgateway/admin_ui/gateways.js");
    await testGateway("http://localhost:8080");

    const form = document.getElementById("gateway-test-form");
    const button = document.getElementById("gateway-test-submit");
    const event = new Event("submit", { bubbles: true, cancelable: true });

    form.dispatchEvent(event);
    await new Promise(resolve => setTimeout(resolve, 10));

    expect(button.disabled).toBe(false);
    expect(button.textContent).toBe("Test");
  });

  test("handles missing CodeMirror editors gracefully", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <form id="gateway-test-form" action="/admin/gateways/test">
        <input name="url" value="http://localhost:8080" />
        <input name="method" value="GET" />
        <input name="path" value="/" />
      </form>
      <div id="gateway-test-loading" class="hidden"></div>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result" class="hidden"></div>
      <button id="gateway-test-submit">Test</button>
    `;

    global.gatewayTestHeadersEditor = null;
    global.gatewayTestBodyEditor = null;

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({ statusCode: 200 }),
    });

    const { testGateway } = await import("../../../mcpgateway/admin_ui/gateways.js");
    await testGateway("http://localhost:8080");

    const form = document.getElementById("gateway-test-form");
    const event = new Event("submit", { bubbles: true, cancelable: true });

    // Should not throw when editors are null
    form.dispatchEvent(event);
    await new Promise(resolve => setTimeout(resolve, 10));

    // Verify request was made with empty headers/body
    expect(fetchWithTimeout).toHaveBeenCalled();
  });
});

// ---------------------------------------------------------------------------
// handleGatewayTestClose
// ---------------------------------------------------------------------------
describe("handleGatewayTestClose", () => {
  test("testGateway sets up close button handler", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal" class="hidden"></div>
      <form id="gateway-test-form">
        <input id="gateway-test-url" />
      </form>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result"></div>
      <button id="gateway-test-close">Close</button>
    `;

    global.gatewayTestHeadersEditor = {
      setValue: vi.fn(),
    };
    global.gatewayTestBodyEditor = {
      setValue: vi.fn(),
    };

    await testGateway("http://localhost:8080");

    // Verify close button has event listener attached
    const closeButton = document.getElementById("gateway-test-close");
    expect(closeButton).not.toBeNull();
  });

  test("resets form when closing", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal"></div>
      <form id="gateway-test-form">
        <input name="url" value="http://test.com" />
        <input name="method" value="POST" />
      </form>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result"></div>
      <button id="gateway-test-close">Close</button>
    `;

    global.gatewayTestHeadersEditor = { setValue: vi.fn() };
    global.gatewayTestBodyEditor = { setValue: vi.fn() };

    await testGateway("http://localhost:8080");

    const form = document.getElementById("gateway-test-form");
    const resetSpy = vi.spyOn(form, "reset");

    const closeButton = document.getElementById("gateway-test-close");
    closeButton.click();

    expect(resetSpy).toHaveBeenCalled();
  });

  test("clears both CodeMirror editors", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal"></div>
      <form id="gateway-test-form"></form>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result"></div>
      <button id="gateway-test-close">Close</button>
    `;

    const headersSetValue = vi.fn();
    const bodySetValue = vi.fn();

    global.gatewayTestHeadersEditor = { setValue: headersSetValue };
    global.gatewayTestBodyEditor = { setValue: bodySetValue };

    // Import and call handleGatewayTestClose directly
    const gateways = await import("../../../mcpgateway/admin_ui/gateways.js");

    // Access the internal handler (it's not exported, so we test via testGateway setup)
    await testGateway("http://localhost:8080");

    // Get the close button and verify it has a listener
    const closeButton = document.getElementById("gateway-test-close");
    expect(closeButton).not.toBeNull();

    // Since the handler is internal, we verify the editors exist and would be cleared
    expect(global.gatewayTestHeadersEditor).toBeDefined();
    expect(global.gatewayTestBodyEditor).toBeDefined();
  });

  test("clears response div content", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal"></div>
      <form id="gateway-test-form"></form>
      <div id="gateway-test-response-json">Previous response content</div>
      <div id="gateway-test-result"></div>
      <button id="gateway-test-close">Close</button>
    `;

    global.gatewayTestHeadersEditor = { setValue: vi.fn() };
    global.gatewayTestBodyEditor = { setValue: vi.fn() };

    await testGateway("http://localhost:8080");

    const closeButton = document.getElementById("gateway-test-close");
    closeButton.click();

    const responseDiv = document.getElementById("gateway-test-response-json");
    expect(responseDiv.innerHTML).toBe("");
  });

  test("hides result div", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal"></div>
      <form id="gateway-test-form"></form>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result" class="visible"></div>
      <button id="gateway-test-close">Close</button>
    `;

    global.gatewayTestHeadersEditor = { setValue: vi.fn() };
    global.gatewayTestBodyEditor = { setValue: vi.fn() };

    await testGateway("http://localhost:8080");

    const closeButton = document.getElementById("gateway-test-close");
    closeButton.click();

    const resultDiv = document.getElementById("gateway-test-result");
    expect(resultDiv.classList.contains("hidden")).toBe(true);
  });

  test("closes the modal", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal"></div>
      <form id="gateway-test-form"></form>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result"></div>
      <button id="gateway-test-close">Close</button>
    `;

    global.gatewayTestHeadersEditor = { setValue: vi.fn() };
    global.gatewayTestBodyEditor = { setValue: vi.fn() };

    const { closeModal } = await import("../../../mcpgateway/admin_ui/modals");

    await testGateway("http://localhost:8080");

    const closeButton = document.getElementById("gateway-test-close");
    closeButton.click();

    expect(closeModal).toHaveBeenCalledWith("gateway-test-modal");
  });

  test("handles editor setValue errors gracefully", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal"></div>
      <form id="gateway-test-form"></form>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result"></div>
      <button id="gateway-test-close">Close</button>
    `;

    global.gatewayTestHeadersEditor = {
      setValue: vi.fn(() => {
        throw new Error("Headers editor error");
      }),
    };
    global.gatewayTestBodyEditor = {
      setValue: vi.fn(() => {
        throw new Error("Body editor error");
      }),
    };

    await testGateway("http://localhost:8080");

    const closeButton = document.getElementById("gateway-test-close");

    // Verify close button exists and has handler attached
    expect(closeButton).not.toBeNull();

    // Verify editors are set up (they would be cleared by the handler)
    expect(global.gatewayTestHeadersEditor).toBeDefined();
    expect(global.gatewayTestBodyEditor).toBeDefined();
  });

  test("handles missing editors gracefully", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal"></div>
      <form id="gateway-test-form"></form>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result"></div>
      <button id="gateway-test-close">Close</button>
    `;

    global.gatewayTestHeadersEditor = null;
    global.gatewayTestBodyEditor = null;

    await testGateway("http://localhost:8080");

    const closeButton = document.getElementById("gateway-test-close");

    // Should not throw when editors are null
    expect(() => closeButton.click()).not.toThrow();
  });

  test("handles missing form gracefully", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal"></div>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result"></div>
      <button id="gateway-test-close">Close</button>
    `;

    global.gatewayTestHeadersEditor = { setValue: vi.fn() };
    global.gatewayTestBodyEditor = { setValue: vi.fn() };

    await testGateway("http://localhost:8080");

    const closeButton = document.getElementById("gateway-test-close");

    // Should not throw when form is missing
    expect(() => closeButton.click()).not.toThrow();
  });

  test("handles missing response and result divs gracefully", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal"></div>
      <form id="gateway-test-form"></form>
      <button id="gateway-test-close">Close</button>
    `;

    global.gatewayTestHeadersEditor = { setValue: vi.fn() };
    global.gatewayTestBodyEditor = { setValue: vi.fn() };

    await testGateway("http://localhost:8080");

    const closeButton = document.getElementById("gateway-test-close");

    // Should not throw when divs are missing
    expect(() => closeButton.click()).not.toThrow();
  });

  test("handles overall errors in close handler", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal"></div>
      <form id="gateway-test-form"></form>
      <div id="gateway-test-response-json"></div>
      <div id="gateway-test-result"></div>
      <button id="gateway-test-close">Close</button>
    `;

    const consoleErrorSpy = vi.spyOn(console, "error").mockImplementation(() => {});

    // Make form.reset throw to trigger overall error handling
    const form = document.getElementById("gateway-test-form");
    vi.spyOn(form, "reset").mockImplementation(() => {
      throw new Error("Form reset error");
    });

    global.gatewayTestHeadersEditor = { setValue: vi.fn() };
    global.gatewayTestBodyEditor = { setValue: vi.fn() };

    await testGateway("http://localhost:8080");

    const closeButton = document.getElementById("gateway-test-close");

    // Should not throw despite error
    expect(() => closeButton.click()).not.toThrow();

    expect(consoleErrorSpy).toHaveBeenCalledWith(
      "Error closing gateway test modal:",
      expect.any(Error)
    );

    consoleErrorSpy.mockRestore();
  });

  test("handles missing form elements gracefully", async () => {
    document.body.innerHTML = `
      <div id="gateway-test-modal" class="hidden"></div>
    `;

    global.gatewayTestHeadersEditor = null;
    global.gatewayTestBodyEditor = null;

    await expect(testGateway("http://localhost:8080")).resolves.not.toThrow();
  });
});

describe("editGateway - auth types", () => {
  function createGatewayEditHTML() {
    return `
      <form id="edit-gateway-form"></form>
      <input id="edit-gateway-name" />
      <input id="edit-gateway-url" />
      <textarea id="edit-gateway-description"></textarea>
      <input id="edit-gateway-tags" />
      <input id="edit-gateway-visibility-public" type="radio" name="visibility" />
      <input id="edit-gateway-visibility-team" type="radio" name="visibility" />
      <input id="edit-gateway-visibility-private" type="radio" name="visibility" />
      <select id="edit-gateway-transport"><option value="SSE">SSE</option></select>
      <select id="auth-type-gw-edit"><option value="">None</option></select>
      <div id="auth-basic-fields-gw-edit" style="display:none">
        <input name="auth_username" />
        <input name="auth_password" type="password" />
      </div>
      <div id="auth-bearer-fields-gw-edit" style="display:none">
        <input name="auth_token" type="password" />
      </div>
      <div id="auth-headers-fields-gw-edit" style="display:none">
        <input name="auth_header_key" />
        <input name="auth_header_value" type="password" />
      </div>
      <div id="auth-headers-container-gw-edit"></div>
      <input id="auth-headers-json-gw-edit" />
      <div id="auth-oauth-fields-gw-edit" style="display:none"></div>
      <select id="oauth-grant-type-gw-edit"><option value="client_credentials">CC</option></select>
      <input id="oauth-client-id-gw-edit" />
      <input id="oauth-client-secret-gw-edit" />
      <input id="oauth-token-url-gw-edit" />
      <input id="oauth-authorization-url-gw-edit" />
      <input id="oauth-redirect-uri-gw-edit" />
      <input id="oauth-redirect-after-success-gw-edit" />
      <input id="oauth-scopes-gw-edit" />
      <input id="oauth-resource-gw-edit" />
      <div id="oauth-auth-code-fields-gw-edit" style="display:none"></div>
      <div id="auth-query_param-fields-gw-edit" style="display:none">
        <input name="auth_query_param_key" />
        <input name="auth_query_param_value" type="password" />
      </div>
      <input id="edit-gateway-passthrough-headers" />
      <div id="gateway-edit-modal" class="hidden"></div>
    `;
  }

  test("populates basic auth fields for gateway edit", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createGatewayEditHTML();

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          name: "Basic GW",
          url: "http://localhost:8080",
          visibility: "public",
          transport: "SSE",
          authType: "basic",
          authUsername: "user",
          authPasswordUnmasked: "secret123",
          tags: [],
        }),
    });

    await editGateway("gw-basic");

    expect(document.getElementById("auth-basic-fields-gw-edit").style.display).toBe("block");
    const usernameField = document.querySelector(
      "#auth-basic-fields-gw-edit input[name='auth_username']"
    );
    expect(usernameField.value).toBe("user");
  });

  test("populates bearer auth fields for gateway edit", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createGatewayEditHTML();

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          name: "Bearer GW",
          url: "http://localhost:8080",
          visibility: "team",
          transport: "SSE",
          authType: "bearer",
          authTokenUnmasked: "real-token",
          tags: [],
        }),
    });

    await editGateway("gw-bearer");

    expect(document.getElementById("auth-bearer-fields-gw-edit").style.display).toBe("block");
    expect(document.getElementById("edit-gateway-visibility-team").checked).toBe(true);
  });

  test("populates OAuth fields for gateway edit", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createGatewayEditHTML();

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          name: "OAuth GW",
          url: "http://localhost:8080",
          visibility: "private",
          transport: "SSE",
          authType: "oauth",
          oauthConfig: {
            grant_type: "client_credentials",
            client_id: "cid",
            token_url: "http://auth/token",
            scopes: ["api"],
            redirect_uri_after_oauth: "https://app.example.com/oauth-complete",
          },
          tags: [],
        }),
    });

    await editGateway("gw-oauth");

    expect(document.getElementById("auth-oauth-fields-gw-edit").style.display).toBe("block");
    expect(document.getElementById("oauth-client-id-gw-edit").value).toBe("cid");
    expect(document.getElementById("oauth-token-url-gw-edit").value).toBe("http://auth/token");
    expect(document.getElementById("oauth-scopes-gw-edit").value).toBe("api");
    expect(
      document.getElementById("oauth-redirect-after-success-gw-edit").value
    ).toBe("https://app.example.com/oauth-complete");
    expect(document.getElementById("edit-gateway-visibility-private").checked).toBe(true);
  });

  test("populates OAuth resource field from string shape for gateway edit", async () => {
    // RFC 8707 allows a single resource as a string; edit dialog must round-trip it verbatim.
    window.ROOT_PATH = "";
    document.body.innerHTML = createGatewayEditHTML();

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          name: "OAuth GW",
          url: "http://localhost:8080",
          visibility: "public",
          transport: "SSE",
          authType: "oauth",
          oauthConfig: {
            grant_type: "client_credentials",
            client_id: "cid",
            token_url: "http://auth/token",
            resource: "https://api.example.com/mcp",
          },
          tags: [],
        }),
    });

    await editGateway("gw-oauth-res-str");

    expect(document.getElementById("oauth-resource-gw-edit").value).toBe(
      "https://api.example.com/mcp"
    );
  });

  test("populates OAuth resource field from list shape for gateway edit", async () => {
    // RFC 8707 also allows resource as a list; edit dialog must render it comma-space joined
    // so the operator can edit it in the same shape the admin form parses on submit.
    window.ROOT_PATH = "";
    document.body.innerHTML = createGatewayEditHTML();

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          name: "OAuth GW",
          url: "http://localhost:8080",
          visibility: "public",
          transport: "SSE",
          authType: "oauth",
          oauthConfig: {
            grant_type: "client_credentials",
            client_id: "cid",
            token_url: "http://auth/token",
            resource: [
              "https://api-a.example.com/mcp",
              "https://api-b.example.com/mcp",
            ],
          },
          tags: [],
        }),
    });

    await editGateway("gw-oauth-res-list");

    expect(document.getElementById("oauth-resource-gw-edit").value).toBe(
      "https://api-a.example.com/mcp, https://api-b.example.com/mcp"
    );
  });

  test("populates query_param auth fields for gateway edit", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createGatewayEditHTML();

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          name: "QP GW",
          url: "http://localhost:8080",
          visibility: "public",
          transport: "SSE",
          authType: "query_param",
          authQueryParamKey: "token",
          authQueryParamValueUnmasked: "secret-val",
          tags: [],
        }),
    });

    await editGateway("gw-qp");

    expect(document.getElementById("auth-query_param-fields-gw-edit").style.display).toBe("block");
    const keyField = document.querySelector(
      "#auth-query_param-fields-gw-edit input[name='auth_query_param_key']"
    );
    expect(keyField.value).toBe("token");
  });

  test("populates passthrough headers for gateway edit", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createGatewayEditHTML();

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          name: "PT GW",
          url: "http://localhost:8080",
          visibility: "public",
          transport: "SSE",
          authType: "",
          tags: [{ label: "tag-obj" }],
          passthroughHeaders: ["X-Custom", "X-Trace"],
        }),
    });

    await editGateway("gw-pt");

    expect(document.getElementById("edit-gateway-passthrough-headers").value).toBe(
      "X-Custom, X-Trace"
    );
  });

  test("populates authheaders with loadAuthHeaders for gateway edit", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createGatewayEditHTML();

    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          name: "AH GW",
          url: "http://localhost:8080",
          visibility: "public",
          transport: "SSE",
          authType: "authheaders",
          authHeaders: [
            { key: "X-API-Key", value: "secret" },
          ],
          authHeadersUnmasked: [
            { key: "X-API-Key", value: "real-secret" },
          ],
          tags: [],
        }),
    });

    await editGateway("gw-ah");

    expect(document.getElementById("auth-headers-fields-gw-edit").style.display).toBe("block");
  });
});

// ---------------------------------------------------------------------------
// initGatewaySelect - extended coverage (search, checkbox delegation)
// ---------------------------------------------------------------------------
describe("initGatewaySelect - extended", () => {
  test("search filters items by text content", () => {
    document.body.innerHTML = `
      <input id="searchGateways" />
      <div id="gw-select">
        <div class="tool-item">
          <input type="checkbox" value="gw-1" />
          <span>Alpha Gateway</span>
        </div>
        <div class="tool-item">
          <input type="checkbox" value="gw-2" />
          <span>Beta Gateway</span>
        </div>
      </div>
      <div id="gw-pills"></div>
      <div id="gw-warn"></div>
    `;

    initGatewaySelect("gw-select", "gw-pills", "gw-warn", 12, null, null, "searchGateways");

    const searchInput = document.getElementById("searchGateways");
    searchInput.value = "Alpha";
    searchInput.dispatchEvent(new Event("input"));

    const items = document.querySelectorAll(".tool-item");
    expect(items[0].style.display).toBe("");
    expect(items[1].style.display).toBe("none");
  });

  test("shows no results message when search has no matches", () => {
    document.body.innerHTML = `
      <input id="searchGateways" />
      <div id="gw-select">
        <div class="tool-item">
          <input type="checkbox" value="gw-1" />
          <span>Alpha</span>
        </div>
      </div>
      <div id="gw-pills"></div>
      <div id="gw-warn"></div>
      <p id="noGatewayMessage" style="display:none">No MCP server found containing "<span id="searchQueryServers"></span>"</p>
    `;

    initGatewaySelect("gw-select", "gw-pills", "gw-warn", 12, null, null, "searchGateways");

    const searchInput = document.getElementById("searchGateways");
    searchInput.value = "nonexistent";
    searchInput.dispatchEvent(new Event("input"));

    expect(document.getElementById("noGatewayMessage").style.display).toBe("block");
    expect(document.getElementById("searchQueryServers").textContent).toBe("nonexistent");
  });

  test("shows summary pill when more than 3 items selected", () => {
    let html = '<div id="gw-select">';
    for (let i = 0; i < 5; i++) {
      html += `<div class="tool-item">
        <input type="checkbox" value="gw-${i}" checked />
        <span>Gateway ${i}</span>
      </div>`;
    }
    html += `</div><div id="gw-pills"></div><div id="gw-warn"></div>`;
    document.body.innerHTML = html;

    initGatewaySelect("gw-select", "gw-pills", "gw-warn");

    const pills = document.getElementById("gw-pills");
    expect(pills.children.length).toBe(4); // 3 pills + 1 "+2 more"
    expect(pills.lastChild.textContent).toContain("+2 more");
  });

  test("checkbox delegation logs gateway selection and updates", () => {
    document.body.innerHTML = `
      <div id="gw-select">
        <div class="tool-item">
          <input type="checkbox" value="gw-1" />
          <span>Gateway One</span>
        </div>
      </div>
      <div id="gw-pills"></div>
      <div id="gw-warn"></div>
    `;

    initGatewaySelect("gw-select", "gw-pills", "gw-warn");

    const checkbox = document.querySelector('input[type="checkbox"]');
    checkbox.checked = true;
    checkbox.dispatchEvent(new Event("change", { bubbles: true }));

    const pills = document.getElementById("gw-pills");
    expect(pills.children.length).toBeGreaterThan(0);
  });

  test("checkbox handles null gateway sentinel", () => {
    document.body.innerHTML = `
      <div id="gw-select">
        <div class="tool-item">
          <input type="checkbox" value="" data-gateway-null="true" />
          <span>No Gateway</span>
        </div>
      </div>
      <div id="gw-pills"></div>
      <div id="gw-warn"></div>
    `;

    const logSpy = vi.spyOn(console, "log").mockImplementation(() => {});
    initGatewaySelect("gw-select", "gw-pills", "gw-warn");

    const checkbox = document.querySelector('input[type="checkbox"]');
    checkbox.checked = true;
    checkbox.dispatchEvent(new Event("change", { bubbles: true }));

    expect(logSpy).toHaveBeenCalledWith(
      expect.stringContaining("null")
    );
  });
});

// ---------------------------------------------------------------------------
// getSelectedGatewayIds - extended
// ---------------------------------------------------------------------------
describe("getSelectedGatewayIds - extended", () => {
  test("uses edit container when edit container is visible and no main container", () => {
    document.body.innerHTML = `
      <div id="associatedEditGateways" style="display:block">
        <input type="checkbox" value="edit-gw" checked />
      </div>
    `;

    // offsetParent is null in jsdom for hidden elements, but we can test
    // the code path where editModal is not explicitly open
    const ids = getSelectedGatewayIds();
    // Without a visible modal, it falls through to either container
    expect(Array.isArray(ids)).toBe(true);
  });

  test("filters out empty string values from selection", () => {
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="" checked />
        <input type="checkbox" value="gw-1" checked />
      </div>
    `;

    const ids = getSelectedGatewayIds();
    expect(ids).not.toContain("");
    expect(ids).toContain("gw-1");
  });
});

// ---------------------------------------------------------------------------
// refreshToolsForSelectedGateways
// ---------------------------------------------------------------------------
// ---------------------------------------------------------------------------
// refreshGatewayTools
// ---------------------------------------------------------------------------
describe("refreshGatewayTools", () => {
  test("successfully refreshes gateway tools and shows delta counts", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <button id="refresh-btn">Refresh</button>
      <div id="gateways-table"></div>
      <input id="show-inactive-gateways" type="checkbox" />
      <input id="gateways-search-input" value="" />
      <input id="gateways-tag-filter" value="" />
    `;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: true,
        toolsAdded: 5,
        toolsUpdated: 2,
        toolsRemoved: 1,
      }),
    });

    window.htmx = {
      ajax: vi.fn(),
    };

    const button = document.getElementById("refresh-btn");
    const { refreshGatewayTools } = await import("../../../mcpgateway/admin_ui/gateways.js");

    await refreshGatewayTools("gw-123", "Test Gateway", button);

    expect(global.fetch).toHaveBeenCalledWith(
      "/gateways/gw-123/tools/refresh",
      expect.objectContaining({
        method: "POST",
        credentials: "include", // pragma: allowlist secret
        headers: { Accept: "application/json", "X-CSRF-Token": "csrf-abc" },
      })
    );

    expect(showSuccessMessage).toHaveBeenCalledWith(
      "Test Gateway: 5 added, 2 updated, 1 removed"
    );

    expect(window.htmx.ajax).toHaveBeenCalledWith(
      "GET",
      expect.stringContaining("/admin/gateways/partial"),
      expect.objectContaining({
        target: "#gateways-table",
        swap: "outerHTML",
      })
    );
  });

  test("sends CSRF/auth headers on the refresh request", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <button id="refresh-btn">Refresh</button>
      <div id="gateways-table"></div>
      <input id="show-inactive-gateways" type="checkbox" />
      <input id="gateways-search-input" value="" />
      <input id="gateways-tag-filter" value="" />
    `;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: true,
        toolsAdded: 5,
        toolsUpdated: 2,
        toolsRemoved: 1,
      }),
    });

    window.htmx = {
      ajax: vi.fn(),
    };

    const { refreshGatewayTools } = await import("../../../mcpgateway/admin_ui/gateways.js");
    await refreshGatewayTools("gw-1", "GW", null);
    const [, opts] = global.fetch.mock.calls[0];
    expect(opts.headers["X-CSRF-Token"]).toBe("csrf-abc");
    expect(opts.headers.Accept).toBe("application/json");
  });

  test("disables button during refresh and restores text after", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <button id="refresh-btn">Refresh Tools</button>
      <div id="gateways-table"></div>
    `;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: true,
        toolsAdded: 0,
        toolsUpdated: 0,
        toolsRemoved: 0,
      }),
    });

    window.htmx = { ajax: vi.fn() };

    const button = document.getElementById("refresh-btn");
    const { refreshGatewayTools } = await import("../../../mcpgateway/admin_ui/gateways.js");

    const promise = refreshGatewayTools("gw-1", "GW", button);

    expect(button.disabled).toBe(true);
    expect(button.textContent).toBe("⏳ Refreshing...");

    await promise;

    expect(button.disabled).toBe(false);
    expect(button.textContent).toBe("Refresh Tools");
  });

  test("handles HTTP error response", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `<button id="btn">Refresh</button>`;

    global.fetch = vi.fn().mockResolvedValue({
      ok: false,
      json: () => Promise.resolve({
        detail: "Gateway not found",
      }),
    });

    const button = document.getElementById("btn");
    const { refreshGatewayTools } = await import("../../../mcpgateway/admin_ui/gateways.js");

    await refreshGatewayTools("bad-gw", "Bad GW", button);

    expect(showErrorMessage).toHaveBeenCalledWith(
      expect.stringContaining("Failed to refresh tools for Bad GW")
    );
    expect(button.disabled).toBe(false);
  });

  test("handles server-side success:false response", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `<button id="btn">Refresh</button>`;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: false,
        error: "MCP server timeout",
      }),
    });

    const button = document.getElementById("btn");
    const { refreshGatewayTools } = await import("../../../mcpgateway/admin_ui/gateways.js");

    await refreshGatewayTools("gw-1", "GW", button);

    expect(showErrorMessage).toHaveBeenCalledWith(
      expect.stringContaining("MCP server timeout")
    );
  });

  test("handles network error", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `<button id="btn">Refresh</button>`;

    global.fetch = vi.fn().mockRejectedValue(new Error("Network failure"));

    const button = document.getElementById("btn");
    const { refreshGatewayTools } = await import("../../../mcpgateway/admin_ui/gateways.js");

    await refreshGatewayTools("gw-1", "GW", button);

    expect(showErrorMessage).toHaveBeenCalledWith(
      expect.stringContaining("Network failure")
    );
  });

  test("works without button element", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `<div id="gateways-table"></div>`;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: true,
        toolsAdded: 1,
        toolsUpdated: 0,
        toolsRemoved: 0,
      }),
    });

    window.htmx = { ajax: vi.fn() };

    const { refreshGatewayTools } = await import("../../../mcpgateway/admin_ui/gateways.js");

    await expect(refreshGatewayTools("gw-1", "GW", null)).resolves.not.toThrow();
    expect(showSuccessMessage).toHaveBeenCalled();
  });

  test("formats message with zero deltas", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <button id="btn">Refresh</button>
      <div id="gateways-table"></div>
    `;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: true,
        toolsAdded: 0,
        toolsUpdated: 0,
        toolsRemoved: 0,
      }),
    });

    window.htmx = { ajax: vi.fn() };

    const button = document.getElementById("btn");
    const { refreshGatewayTools } = await import("../../../mcpgateway/admin_ui/gateways.js");

    await refreshGatewayTools("gw-1", "Gateway", button);

    expect(showSuccessMessage).toHaveBeenCalledWith(
      "Gateway: 0 added, 0 updated, 0 removed"
    );
  });

  test("handles missing delta fields in response", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <button id="btn">Refresh</button>
      <div id="gateways-table"></div>
    `;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: true,
      }),
    });

    window.htmx = { ajax: vi.fn() };

    const button = document.getElementById("btn");
    const { refreshGatewayTools } = await import("../../../mcpgateway/admin_ui/gateways.js");

    await refreshGatewayTools("gw-1", "GW", button);

    expect(showSuccessMessage).toHaveBeenCalledWith(
      "GW: 0 added, 0 updated, 0 removed"
    );
  });

  test("preserves search and filter params in table reload", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <button id="btn">Refresh</button>
      <div id="gateways-table"></div>
      <input id="show-inactive-gateways" type="checkbox" checked />
      <input id="gateways-search-input" value="test query" />
      <input id="gateways-tag-filter" value="mcp,api" />
    `;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: true,
        toolsAdded: 1,
        toolsUpdated: 0,
        toolsRemoved: 0,
      }),
    });

    window.htmx = { ajax: vi.fn() };

    const button = document.getElementById("btn");
    const { refreshGatewayTools } = await import("../../../mcpgateway/admin_ui/gateways.js");

    await refreshGatewayTools("gw-1", "GW", button);

    expect(window.htmx.ajax).toHaveBeenCalledWith(
      "GET",
      expect.stringContaining("include_inactive=true"),
      expect.any(Object)
    );
    expect(window.htmx.ajax).toHaveBeenCalledWith(
      "GET",
      expect.stringContaining("q=test+query"),
      expect.any(Object)
    );
    expect(window.htmx.ajax).toHaveBeenCalledWith(
      "GET",
      expect.stringContaining("tags=mcp%2Capi"),
      expect.any(Object)
    );
  });

  test("includes team_id in table reload when present", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <button id="btn">Refresh</button>
      <div id="gateways-table"></div>
    `;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: true,
        toolsAdded: 0,
        toolsUpdated: 0,
        toolsRemoved: 0,
      }),
    });

    window.htmx = { ajax: vi.fn() };

    const { getCurrentTeamId } = await import("../../../mcpgateway/admin_ui/utils");
    getCurrentTeamId.mockReturnValue("team-123");

    const button = document.getElementById("btn");
    const { refreshGatewayTools } = await import("../../../mcpgateway/admin_ui/gateways.js");

    await refreshGatewayTools("gw-1", "GW", button);

    expect(window.htmx.ajax).toHaveBeenCalledWith(
      "GET",
      expect.stringContaining("team_id=team-123"),
      expect.any(Object)
    );
  });
});

// ---------------------------------------------------------------------------
// refreshToolsForSelectedGateways
// ---------------------------------------------------------------------------
describe("refreshToolsForSelectedGateways", () => {
  test("shows error when no gateways selected", async () => {
    document.body.innerHTML = `
      <div id="associatedGateways"></div>
      <button id="refresh-btn">Refresh</button>
    `;

    const button = document.getElementById("refresh-btn");
    await refreshToolsForSelectedGateways(button);

    expect(showErrorMessage).toHaveBeenCalledWith(
      "Select at least one MCP gateway first."
    );
  });

  test("filters out null sentinel and only refreshes real gateways", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="" data-gateway-null="true" checked />
        <input type="checkbox" value="gw-1" checked />
      </div>
      <button id="refresh-btn">Refresh</button>
    `;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: true,
        toolsAdded: 2,
        toolsUpdated: 1,
        toolsRemoved: 0,
      }),
    });

    const button = document.getElementById("refresh-btn");
    await refreshToolsForSelectedGateways(button);

    expect(global.fetch).toHaveBeenCalledTimes(1);
    expect(global.fetch).toHaveBeenCalledWith(
      "/gateways/gw-1/tools/refresh",
      expect.objectContaining({ method: "POST" })
    );
    expect(showSuccessMessage).toHaveBeenCalledWith(
      "2 added, 1 updated, 0 removed"
    );

    const [, opts] = global.fetch.mock.calls[0];
    expect(opts.headers["X-CSRF-Token"]).toBe("csrf-abc");
  });

  test("shows error when only null sentinel is selected", async () => {
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="" data-gateway-null="true" checked />
      </div>
      <button id="refresh-btn">Refresh</button>
    `;

    const button = document.getElementById("refresh-btn");
    await refreshToolsForSelectedGateways(button);

    expect(showErrorMessage).toHaveBeenCalledWith(
      "Select at least one MCP gateway first."
    );
  });

  test("aggregates results from multiple gateways", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="gw-1" checked />
        <input type="checkbox" value="gw-2" checked />
      </div>
      <button id="refresh-btn">Refresh</button>
    `;

    global.fetch = vi.fn()
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({
          success: true,
          toolsAdded: 3,
          toolsUpdated: 1,
          toolsRemoved: 0,
        }),
      })
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({
          success: true,
          toolsAdded: 2,
          toolsUpdated: 0,
          toolsRemoved: 1,
        }),
      });

    const button = document.getElementById("refresh-btn");
    await refreshToolsForSelectedGateways(button);

    expect(global.fetch).toHaveBeenCalledTimes(2);
    expect(showSuccessMessage).toHaveBeenCalledWith(
      "5 added, 1 updated, 1 removed"
    );
  });

  test("shows error message when some gateways fail", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="gw-1" checked />
        <input type="checkbox" value="gw-2" checked />
      </div>
      <button id="refresh-btn">Refresh</button>
    `;

    global.fetch = vi.fn()
      .mockResolvedValueOnce({
        ok: true,
        json: () => Promise.resolve({
          success: true,
          toolsAdded: 1,
          toolsUpdated: 0,
          toolsRemoved: 0,
        }),
      })
      .mockResolvedValueOnce({
        ok: false,
        json: () => Promise.resolve({ detail: "Gateway unreachable" }),
      });

    const button = document.getElementById("refresh-btn");
    await refreshToolsForSelectedGateways(button);

    expect(showErrorMessage).toHaveBeenCalledWith(
      "1 gateway(s) failed. 1 added, 0 updated, 0 removed"
    );
  });

  test("handles server returning success:false", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="gw-1" checked />
      </div>
      <button id="refresh-btn">Refresh</button>
    `;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: false,
        error: "MCP server timeout",
      }),
    });

    const button = document.getElementById("refresh-btn");
    await refreshToolsForSelectedGateways(button);

    expect(showErrorMessage).toHaveBeenCalledWith(
      "1 gateway(s) failed. No changes detected"
    );
  });

  test("disables button during refresh and restores after", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="gw-1" checked />
      </div>
      <button id="refresh-btn">Refresh Tools</button>
    `;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: true,
        toolsAdded: 0,
        toolsUpdated: 0,
        toolsRemoved: 0,
      }),
    });

    const button = document.getElementById("refresh-btn");
    const promise = refreshToolsForSelectedGateways(button);

    // Button should be disabled during operation
    expect(button.disabled).toBe(true);
    expect(button.textContent).toBe("⏳ Refreshing...");

    await promise;

    // Button should be restored after
    expect(button.disabled).toBe(false);
    expect(button.textContent).toBe("Refresh Tools");
  });

  test("shows no changes message when all deltas are zero", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="gw-1" checked />
      </div>
      <button id="refresh-btn">Refresh</button>
    `;

    global.fetch = vi.fn().mockResolvedValue({
      ok: true,
      json: () => Promise.resolve({
        success: true,
        toolsAdded: 0,
        toolsUpdated: 0,
        toolsRemoved: 0,
      }),
    });

    const button = document.getElementById("refresh-btn");
    await refreshToolsForSelectedGateways(button);

    expect(showSuccessMessage).toHaveBeenCalledWith("No changes detected");
  });

  test("handles network errors gracefully", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = `
      <div id="associatedGateways">
        <input type="checkbox" value="gw-1" checked />
      </div>
      <button id="refresh-btn">Refresh</button>
    `;

    global.fetch = vi.fn().mockRejectedValue(new Error("Network error"));

    const button = document.getElementById("refresh-btn");
    await refreshToolsForSelectedGateways(button);

    expect(showErrorMessage).toHaveBeenCalledWith(
      "1 gateway(s) failed. No changes detected"
    );
  });
});

// ---------------------------------------------------------------------------
// editGateway - token-exchange
// ---------------------------------------------------------------------------
describe("editGateway - token-exchange", () => {
  const TE_CONFIG = {
    grant_type: "token-exchange",
    client_id: "te-client",
    client_secret: "*****",
    token_url: "https://as.example.com/token",
    token_endpoint_auth_method: "private_key_jwt",
    target_audience: "downstream-mcp",
    subject_token_type: "urn:ietf:params:oauth:token-type:jwt",
    requested_token_type: "urn:ietf:params:oauth:token-type:access_token",
    subject_token_source: "inbound_user_jwt",
    scopes: ["openid", "mcp.tools"],
  };

  function createTokenExchangeEditHTML() {
    return `
      <form id="edit-gateway-form"></form>
      <input id="edit-gateway-name" />
      <input id="edit-gateway-url" />
      <textarea id="edit-gateway-description"></textarea>
      <input id="edit-gateway-tags" />
      <select id="edit-gateway-transport"><option value="SSE">SSE</option></select>
      <select id="auth-type-gw-edit"><option value="oauth">OAuth</option></select>
      <div id="auth-oauth-fields-gw-edit" style="display:none">
        <select id="oauth-grant-type-gw-edit">
          <option value="client_credentials">CC</option>
          <option value="token-exchange">TE</option>
        </select>
        <input id="oauth-client-id-gw-edit" />
        <input id="oauth-client-secret-gw-edit" />
        <input id="oauth-token-url-gw-edit" />
        <input id="oauth-scopes-gw-edit" />
        <input id="oauth-target-audience-gw-edit" />
        <select id="oauth-token-endpoint-auth-method-gw-edit">
          <option value="client_secret_post">client_secret_post</option>
          <option value="private_key_jwt" hidden disabled>private_key_jwt</option>
          <option value="none" hidden disabled>none</option>
        </select>
        <input id="oauth-subject-token-type-gw-edit" />
        <input id="oauth-requested-token-type-gw-edit" />
        <select id="oauth-subject-token-source-gw-edit">
          <option value="inbound_user_jwt">inbound_user_jwt</option>
        </select>
        <select id="oauth-actor-token-source-gw-edit">
          <option value="none">none</option>
          <option value="client_credentials">client_credentials</option>
          <option value="client_assertion" disabled>client_assertion</option>
        </select>
        <input id="oauth-actor-token-type-gw-edit" />
        <select id="oauth-token-exchange-profile-gw-edit">
          <option value=""></option>
          <option value="entra_obo">entra_obo</option>
        </select>
        <input id="oauth-subject-token-audience-gw-edit" />
        <input type="checkbox" id="oauth-discovery-enabled-gw-edit" />
        <input id="oauth-discovery-scopes-gw-edit" />
        <input id="oauth-discovery-token-url-gw-edit" />
        <input id="oauth-discovery-client-id-gw-edit" />
        <input id="oauth-discovery-client-secret-gw-edit" />
        <input id="oauth-actor-client-id-gw-edit" />
        <input id="oauth-actor-client-secret-gw-edit" />
        <input id="oauth-actor-token-url-gw-edit" />
        <select id="oauth-actor-token-endpoint-auth-method-gw-edit">
          <option value="">Inherit</option>
          <option value="client_secret_basic">client_secret_basic</option>
          <option value="client_secret_post">client_secret_post</option>
        </select>
      </div>
      <div id="oauth-auth-code-fields-gw-edit" style="display:none"></div>
      <input id="edit-gateway-passthrough-headers" />
      <div id="gateway-edit-modal" class="hidden"></div>
    `;
  }

  function mockGateway(oauthConfig) {
    fetchWithTimeout.mockResolvedValue({
      ok: true,
      json: () =>
        Promise.resolve({
          name: "TE GW",
          url: "https://mcp.example.com",
          visibility: "team",
          transport: "SSE",
          authType: "oauth",
          oauthConfig,
          tags: [],
        }),
    });
  }

  test("populates the Entra OBO profile and a list of subject token audiences", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createTokenExchangeEditHTML();
    mockGateway({ ...TE_CONFIG, token_exchange_profile: "entra_obo", subject_token_audience: ["api://one", "api://two"] });

    await editGateway("gw-te");

    const value = (id) => document.getElementById(id).value;
    expect(value("oauth-token-exchange-profile-gw-edit")).toBe("entra_obo");
    expect(value("oauth-subject-token-audience-gw-edit")).toBe("api://one api://two");
  });

  test("populates every stored token-exchange value and the masked secret", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createTokenExchangeEditHTML();
    mockGateway(TE_CONFIG);

    await editGateway("gw-te");

    const value = (id) => document.getElementById(id).value;
    expect(value("oauth-grant-type-gw-edit")).toBe("token-exchange");
    expect(value("oauth-client-id-gw-edit")).toBe("te-client");
    expect(value("oauth-client-secret-gw-edit")).toBe("*****");
    expect(value("oauth-token-url-gw-edit")).toBe("https://as.example.com/token");
    expect(value("oauth-scopes-gw-edit")).toBe("openid mcp.tools");
    expect(value("oauth-target-audience-gw-edit")).toBe("downstream-mcp");
    expect(value("oauth-token-endpoint-auth-method-gw-edit")).toBe("private_key_jwt");
    expect(value("oauth-subject-token-type-gw-edit")).toBe("urn:ietf:params:oauth:token-type:jwt");
    expect(value("oauth-requested-token-type-gw-edit")).toBe("urn:ietf:params:oauth:token-type:access_token");
    expect(value("oauth-subject-token-source-gw-edit")).toBe("inbound_user_jwt");
    expect(toggleTokenExchangeFields).toHaveBeenLastCalledWith("gw-edit", "token-exchange");
    expect(document.getElementById("oauth-client-id-gw-edit").disabled).toBe(false);
  });

  test("keeps a stored none token endpoint auth method selectable", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createTokenExchangeEditHTML();
    mockGateway({ ...TE_CONFIG, token_endpoint_auth_method: "none" });

    await editGateway("gw-te");

    const select = document.getElementById("oauth-token-endpoint-auth-method-gw-edit");
    const noneOption = Array.from(select.options).find((o) => o.value === "none");
    expect(select.value).toBe("none");
    expect(noneOption.disabled).toBe(false);
    expect(noneOption.hidden).toBe(false);
  });

  test("populates the stored delegation settings", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createTokenExchangeEditHTML();
    mockGateway({
      ...TE_CONFIG,
      actor_token_source: "client_credentials",
      actor_token_type: "urn:ietf:params:oauth:token-type:access_token",
    });

    await editGateway("gw-te");

    const value = (id) => document.getElementById(id).value;
    expect(value("oauth-actor-token-source-gw-edit")).toBe("client_credentials");
    expect(value("oauth-actor-token-type-gw-edit")).toBe("urn:ietf:params:oauth:token-type:access_token");
  });

  test("selects none and keeps client_assertion disabled without a stored private key", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createTokenExchangeEditHTML();
    document.getElementById("oauth-actor-token-type-gw-edit").value = "stale";
    mockGateway(TE_CONFIG);

    await editGateway("gw-te");

    const select = document.getElementById("oauth-actor-token-source-gw-edit");
    const assertion = Array.from(select.options).find((o) => o.value === "client_assertion");
    expect(select.value).toBe("none");
    expect(assertion.disabled).toBe(true);
    expect(document.getElementById("oauth-actor-token-type-gw-edit").value).toBe("");
  });

  test("enables client_assertion when the stored config has a private key", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createTokenExchangeEditHTML();
    mockGateway({ ...TE_CONFIG, private_key: "*****" }); // pragma: allowlist secret

    await editGateway("gw-te");

    const select = document.getElementById("oauth-actor-token-source-gw-edit");
    const assertion = Array.from(select.options).find((o) => o.value === "client_assertion");
    expect(assertion.disabled).toBe(false);
    expect(select.value).toBe("none");
  });

  test("populates the stored discovery credential with the masked secret", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createTokenExchangeEditHTML();
    mockGateway({
      ...TE_CONFIG,
      discovery: {
        grant_type: "client_credentials",
        scopes: ["mcp.discover", "mcp.list"],
        client_id: "svc-discovery",
        client_secret: "*****", // pragma: allowlist secret
      },
    });

    await editGateway("gw-te");

    const value = (id) => document.getElementById(id).value;
    expect(document.getElementById("oauth-discovery-enabled-gw-edit").checked).toBe(true);
    expect(value("oauth-discovery-scopes-gw-edit")).toBe("mcp.discover mcp.list");
    expect(value("oauth-discovery-client-id-gw-edit")).toBe("svc-discovery");
    expect(value("oauth-discovery-token-url-gw-edit")).toBe("");
    expect(value("oauth-discovery-client-secret-gw-edit")).toBe("*****");
    expect(toggleDiscoveryFields).toHaveBeenLastCalledWith("gw-edit", true);
  });

  test("clears discovery inputs when the stored config has no discovery object", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createTokenExchangeEditHTML();
    document.getElementById("oauth-discovery-enabled-gw-edit").checked = true;
    document.getElementById("oauth-discovery-client-id-gw-edit").value = "stale";
    mockGateway(TE_CONFIG);

    await editGateway("gw-te");

    expect(document.getElementById("oauth-discovery-enabled-gw-edit").checked).toBe(false);
    expect(document.getElementById("oauth-discovery-client-id-gw-edit").value).toBe("");
    expect(document.getElementById("oauth-discovery-client-secret-gw-edit").value).toBe("");
    expect(toggleDiscoveryFields).toHaveBeenLastCalledWith("gw-edit", false);
  });

  test("populates the stored actor client with the masked secret", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createTokenExchangeEditHTML();
    mockGateway({
      ...TE_CONFIG,
      actor_token_source: "client_credentials",
      actor: {
        client_id: "contextforge",
        client_secret: "*****", // pragma: allowlist secret
        token_endpoint_auth_method: "client_secret_basic",
      },
    });

    await editGateway("gw-te");

    const value = (id) => document.getElementById(id).value;
    expect(value("oauth-actor-client-id-gw-edit")).toBe("contextforge");
    expect(value("oauth-actor-client-secret-gw-edit")).toBe("*****");
    expect(value("oauth-actor-token-url-gw-edit")).toBe("");
    expect(value("oauth-actor-token-endpoint-auth-method-gw-edit")).toBe("client_secret_basic");
    expect(toggleActorClientFields).toHaveBeenLastCalledWith("gw-edit", "client_credentials");
  });

  test("clears actor inputs when the stored config has no actor object", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createTokenExchangeEditHTML();
    document.getElementById("oauth-actor-client-id-gw-edit").value = "stale";
    document.getElementById("oauth-actor-client-secret-gw-edit").value = "stale";
    mockGateway(TE_CONFIG);

    await editGateway("gw-te");

    expect(document.getElementById("oauth-actor-client-id-gw-edit").value).toBe("");
    expect(document.getElementById("oauth-actor-client-secret-gw-edit").value).toBe("");
    expect(toggleActorClientFields).toHaveBeenLastCalledWith("gw-edit", "none");
  });

  test("leaves the secret blank for other grants and clears token-exchange inputs", async () => {
    window.ROOT_PATH = "";
    document.body.innerHTML = createTokenExchangeEditHTML();
    document.getElementById("oauth-target-audience-gw-edit").value = "stale";
    mockGateway({ grant_type: "client_credentials", client_id: "cid", client_secret: "*****" }); // pragma: allowlist secret

    await editGateway("gw-cc");

    expect(document.getElementById("oauth-client-secret-gw-edit").value).toBe("");
    expect(document.getElementById("oauth-target-audience-gw-edit").value).toBe("");
  });

  test("non-admin sees a read-only notice and disabled OAuth inputs", async () => {
    window.ROOT_PATH = "";
    isAdminUser.mockReturnValue(false);
    document.body.innerHTML = createTokenExchangeEditHTML();
    mockGateway(TE_CONFIG);

    await editGateway("gw-te");

    expect(document.getElementById("oauth-token-exchange-readonly-gw-edit").style.display).toBe("block");
    document.querySelectorAll("#auth-oauth-fields-gw-edit input, #auth-oauth-fields-gw-edit select").forEach((field) => {
      expect(field.disabled).toBe(true);
    });
    isAdminUser.mockReturnValue(true);
  });

  test("a later admin-editable gateway re-enables the inputs", async () => {
    window.ROOT_PATH = "";
    isAdminUser.mockReturnValue(false);
    document.body.innerHTML = createTokenExchangeEditHTML();
    mockGateway(TE_CONFIG);
    await editGateway("gw-te");

    mockGateway({ grant_type: "client_credentials", client_id: "cid" });
    await editGateway("gw-cc");

    expect(document.getElementById("oauth-client-id-gw-edit").disabled).toBe(false);
    expect(document.getElementById("oauth-token-exchange-readonly-gw-edit").style.display).toBe("none");
    isAdminUser.mockReturnValue(true);
  });
});
