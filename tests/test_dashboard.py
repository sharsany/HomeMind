"""Tests for the HomeMind dashboard."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

from homeassistant.components.frontend import DATA_PANELS
from homeassistant.components.lovelace.const import LOVELACE_DATA
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.template import Template
from homeassistant.setup import async_setup_component
from pytest_homeassistant_custom_component.common import async_capture_events
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.homemind.const import CONF_DASHBOARD
from custom_components.homemind.dashboard import SUGGESTIONS_TEXT

from .test_suggestions import URL, _ai_reply, _bath_suggestion, _setup


async def test_dashboard_shows_everything(
    hass: HomeAssistant, tmp_path: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    """Every HomeMind entity is on it, and accepted automations appear."""
    assert await async_setup_component(hass, "lovelace", {})
    aioclient_mock.post(f"{URL}/chat/completions", json=_ai_reply(True))
    entry = await _setup(hass, tmp_path)

    panel = hass.data[DATA_PANELS]["homemind"]
    assert (panel.sidebar_title, panel.component_name) == ("HomeMind", "lovelace")
    dashboard = hass.data[LOVELACE_DATA].dashboards["homemind"]
    config = await dashboard.async_load(False)
    text = json.dumps(config)
    registry = er.async_get(hass)
    ours = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert len(ours) >= 10
    assert [e.entity_id for e in ours if f'"{e.entity_id}"' not in text] == []
    assert (await dashboard.async_json(False)) is not None
    tiles = {
        c["entity"]: c.get("name")
        for s in config["views"][0]["sections"]
        for c in s["cards"]
        if c["type"] == "tile"
    }
    assert tiles["sensor.homemind_status"] == "Status"

    updates = async_capture_events(hass, "lovelace_updated")
    manager = entry.runtime_data
    await manager.async_run_analysis("manual")
    await hass.async_block_till_done()
    assert updates == []  # new numbers don't change the layout

    # The suggestions text renders, with the waiting title in it.
    sensor = "sensor.homemind_suggestions"
    content = SUGGESTIONS_TEXT % (sensor, "/config/repairs")
    shown = Template(content, hass).async_render(parse_result=False)
    assert "- Night bathroom light" in shown

    automation = await manager.suggestions.async_accept(_bath_suggestion(entry)["key"])
    await hass.async_block_till_done()
    assert updates
    assert automation in json.dumps(await dashboard.async_load(False))

    # A reload doesn't leave a second one, and switching it off removes it.
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.data[LOVELACE_DATA].dashboards["homemind"] is not dashboard
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_DASHBOARD: False}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert "homemind" not in hass.data[DATA_PANELS]
    assert "homemind" not in hass.data[LOVELACE_DATA].dashboards


async def test_works_without_dashboard(hass: HomeAssistant, tmp_path: Path) -> None:
    """If Home Assistant's internals change, HomeMind still loads."""
    assert await async_setup_component(hass, "lovelace", {})
    with patch(
        "homeassistant.components.frontend.async_register_built_in_panel",
        side_effect=TypeError("changed"),
    ):
        entry = await _setup(hass, tmp_path)
    assert entry.state is ConfigEntryState.LOADED
    assert "homemind" not in hass.data[LOVELACE_DATA].dashboards


async def test_leaves_an_existing_dashboard_alone(
    hass: HomeAssistant, tmp_path: Path
) -> None:
    """A dashboard the user already has at /homemind is kept."""
    assert await async_setup_component(hass, "lovelace", {})
    mine = object()
    hass.data[LOVELACE_DATA].dashboards["homemind"] = mine
    entry = await _setup(hass, tmp_path)
    await hass.config_entries.async_unload(entry.entry_id)
    assert hass.data[LOVELACE_DATA].dashboards["homemind"] is mine
