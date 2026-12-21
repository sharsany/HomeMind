"""Shared fixtures."""

from __future__ import annotations

import sys

import pytest

if sys.platform == "win32":
    # Home Assistant's test harness targets Linux. On Windows the asyncio event
    # loop needs a local socket pair, which the harness's socket blocker
    # refuses, so leave sockets enabled there. CI on Linux keeps the blocker.
    import pytest_socket

    pytest_socket.disable_socket = lambda *args, **kwargs: None


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations):
    """Let Home Assistant load custom_components/homemind in every test."""
    return
