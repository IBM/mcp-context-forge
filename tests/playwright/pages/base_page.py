# -*- coding: utf-8 -*-
"""Location: ./tests/playwright/pages/base_page.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Base page object for common functionality.
"""

# Third-Party
from playwright.sync_api import expect, Locator, Page
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

# Local
from .components import SidebarComponent


class BasePage:
    """Base page with Locator properties and improved waiting strategies."""

    def __init__(self, page: Page):
        self.page = page
        self.timeout = 30000  # 30 seconds default timeout
        self.sidebar = SidebarComponent(page)  # Sidebar component available to all pages

    # ==================== Navigation ====================

    def navigate_to(self, url: str) -> None:
        """Navigate to specified URL."""
        # networkidle can hang on pages with long-polling/SSE
        # domcontentloaded is more reliable for admin UI
        self.page.goto(url, wait_until="domcontentloaded")

    # ==================== Locator Utilities ====================

    def get_locator(self, selector: str) -> Locator:
        """Return a Locator for the given selector.

        Use this when you need to create dynamic locators.
        For static elements, prefer @property methods.
        """
        return self.page.locator(selector)

    # ==================== Waiting Strategies ====================

    def wait_for_visible(self, locator: Locator, timeout: int | None = None) -> None:
        """Wait for locator to be visible."""
        expect(locator).to_be_visible(timeout=timeout or self.timeout)

    def wait_for_hidden(self, locator: Locator, timeout: int | None = None) -> None:
        """Wait for locator to be hidden."""
        expect(locator).to_be_hidden(timeout=timeout or self.timeout)

    def wait_for_element(self, selector: str) -> None:
        """Wait for element to be visible (legacy method for backward compatibility)."""
        self.page.wait_for_selector(selector, state="visible", timeout=self.timeout)

    def wait_for_attached(self, locator: Locator, timeout: int | None = None) -> None:
        """Wait for locator to be attached to DOM."""
        expect(locator).to_be_attached(timeout=timeout or self.timeout)

    # ==================== Interaction Methods ====================

    def click_element(self, selector: str) -> None:
        """Click an element (legacy method for backward compatibility)."""
        self.page.click(selector)

    def click_locator(self, locator: Locator) -> None:
        """Click a locator."""
        locator.click()

    def open_action_dropdown(self, row: Locator) -> None:
        """Click the three-dot trigger on a table row and wait for its ``[role=menu]`` dropdown to become visible."""
        row.scroll_into_view_if_needed()
        row.locator("button[aria-expanded]").click()
        row.locator('[role="menu"]').wait_for(state="visible", timeout=5000)

    # Backwards-compatible alias for existing in-tree callers.
    _open_action_dropdown = open_action_dropdown

    def fill_input(self, selector: str, value: str) -> None:
        """Fill input field (legacy method for backward compatibility)."""
        self.page.fill(selector, value)

    def fill_locator(self, locator: Locator, value: str) -> None:
        """Fill a locator input field."""
        locator.fill(value)

    def search_panel(self, search_input: Locator, partial_path: str, indicator: str, query: str) -> None:
        """Type a query into a panel search box and wait until the server-side results are swapped in.

        Args:
            search_input: The panel search input.
            partial_path: Partial route under ``/admin/``, for example ``gateways``.
            indicator: CSS selector of the panel HTMX loading indicator.
            query: Search text.
        """
        pattern = f"**/admin/{partial_path}/partial?*q=*"
        try:
            with self.page.expect_response(pattern, timeout=5000):
                search_input.fill(query)
        except PlaywrightTimeoutError:
            # The admin UI re-clones search inputs after a tab switch, which can drop the first input event.
            with self.page.expect_response(pattern):
                search_input.dispatch_event("input")
        expect(self.page.locator(f"{indicator}.htmx-request")).to_have_count(0)

    def clear_panel_search(self, clear_btn: Locator, partial_path: str, indicator: str) -> None:
        """Click a panel Clear button and wait until the unfiltered results are swapped in.

        Args:
            clear_btn: The panel Clear button.
            partial_path: Partial route under ``/admin/``, for example ``gateways``.
            indicator: CSS selector of the panel HTMX loading indicator.
        """
        with self.page.expect_response(f"**/admin/{partial_path}/partial?*"):
            clear_btn.click()
        expect(self.page.locator(f"{indicator}.htmx-request")).to_have_count(0)

    def get_text(self, selector: str) -> str:
        """Get text content of element."""
        return self.page.text_content(selector)

    def get_locator_text(self, locator: Locator) -> str:
        """Get text content of locator."""
        return locator.text_content()

    def element_exists(self, selector: str) -> bool:
        """Check if element exists (legacy method)."""
        return self.page.is_visible(selector)

    def locator_is_visible(self, locator: Locator) -> bool:
        """Check if locator is visible."""
        return locator.is_visible()

    # ==================== API Utilities ====================

    def wait_for_response(self, url_pattern: str):
        """Wait for API response."""
        return self.page.wait_for_response(url_pattern)

    # ==================== Search/Filter Utilities ====================

    def wait_for_count_change(self, locator: Locator, previous_count: int, timeout: int | None = None) -> int:
        """Wait for a locator's element count to differ from a previous value.

        Useful after search/filter operations where the row count should change.
        Falls back to a short delay if the count doesn't change (e.g., empty results).

        Returns:
            The new count.
        """
        deadline = (timeout or self.timeout) // 100
        for _ in range(deadline):
            current = locator.count()
            if current != previous_count:
                return current
            self.page.wait_for_timeout(100)
        return locator.count()

    # ==================== Screenshot ====================

    def take_screenshot(self, name: str) -> None:
        """Take a screenshot."""
        self.page.screenshot(path=f"tests/playwright/screenshots/{name}.png")
