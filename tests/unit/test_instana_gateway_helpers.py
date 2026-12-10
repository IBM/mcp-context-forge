# -*- coding: utf-8 -*-
"""Location: ./tests/unit/test_instana_gateway_helpers.py
Copyright contributors to the MCP-CONTEXT-FORGE project
SPDX-License-Identifier: Apache-2.0

Unit tests for the opt-in handling of the Instana live-gateway helpers.
"""

# Standard
from importlib.metadata import PackageNotFoundError

# Third-Party
import pytest

# First-Party
from tests.live_gateway.helpers import instana_gateway


@pytest.fixture
def instana_missing(monkeypatch):
    """Make ``importlib.metadata.version("instana")`` report the package as absent."""

    def _raise(_name):
        raise PackageNotFoundError

    monkeypatch.setattr(instana_gateway, "version", _raise)


def test_missing_instana_fails_when_opted_in(instana_missing):
    """With the opt-in variable set, a missing Instana fails instead of skipping."""
    with pytest.raises(pytest.fail.Exception, match="instana is not installed"):
        instana_gateway.installed_instana_version(True)


def test_missing_instana_skips_without_opt_in(instana_missing):
    """Without the opt-in variable, a missing Instana skips."""
    with pytest.raises(pytest.skip.Exception, match="instana is not installed"):
        instana_gateway.installed_instana_version(False)


@pytest.mark.parametrize(("value", "expected"), [("1", True), ("true", True), ("YES", True), ("", False), ("0", False)])
def test_opt_in_enabled(monkeypatch, value, expected):
    """Only ``1``, ``true`` and ``yes`` enable the opt-in."""
    monkeypatch.setenv("INSTANA_TEST_OPT_IN", value)
    assert instana_gateway.opt_in_enabled("INSTANA_TEST_OPT_IN") is expected
