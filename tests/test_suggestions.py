"""Tests for automation building, AI review parsing and the suggestion flow."""

from __future__ import annotations

from datetime import timedelta
import json
from pathlib import Path

from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.yaml import load_yaml
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.homemind import automation_builder as ab
from custom_components.homemind.const import (
    CONF_AI_API_KEY,
    CONF_AI_MODEL,
    CONF_AI_PROVIDER,
    CONF_AI_URL,
    CONF_ANALYSIS_FREQUENCY,
    CONF_DEVICES,
    CONF_HISTORY_DAYS,
    DOMAIN,
)
from custom_components.homemind.patterns import Event
from custom_components.homemind.reviewer import ReviewError, parse_review
from custom_components.homemind.suggestions import issue_id

NAMES = {"binary_sensor.bedroom": "Bedroom motion", "light.bath": "Bathroom light"}
SEQ = {
    "key": "seq:x",
    "kind": "sequence",
    "trigger_entity": "binary_sensor.bedroom",
    "trigger_state": "on",
    "target_entity": "light.bath",
    "target_state": "on",
    "period": "night",
    "score": 2.0,
    "description": "When ...",
}


# ---------------------------------------------------------------- builder


def test_build_sequence_with_period() -> None:
    config = ab.build(SEQ, NAMES)
    assert config["id"] == ab.automation_id("seq:x")
    assert config["triggers"] == [
        {"trigger": "state", "entity_id": "binary_sensor.bedroom", "to": "on"}
    ]
    assert config["actions"] == [
        {"action": "light.turn_on", "target": {"entity_id": "light.bath"}}
    ]
    assert {"condition": "time", "after": "00:00:00", "before": "06:00:00"} in config[
        "conditions"
    ]
    assert ab.summary(SEQ, NAMES) == (
        "When Bedroom motion changes to on between midnight and 6am, "
        "turn on Bathroom light"
    )


def test_build_daily_sunset_and_clock() -> None:
    sunset = {
        "key": "daily:x",
        "kind": "daily",
        "target_entity": "light.porch",
        "target_state": "on",
        "time_of_day": "17:25",
        "extra": {"anchor": "sunset", "sun_offset_min": -75},
    }
    config = ab.build(sunset, {})
    assert config["triggers"] == [
        {"trigger": "sun", "event": "sunset", "offset": "-01:15:00"}
    ]
    assert ab.summary(sunset, {"light.porch": "Porch"}) == (
        "75 minutes before sunset, turn on Porch"
    )
    clock = {**sunset, "extra": {"anchor": "clock"}}
    assert ab.build(clock, {})["triggers"] == [{"trigger": "time", "at": "17:25:00"}]


def test_build_lock_and_unsupported() -> None:
    lock = {**SEQ, "target_entity": "lock.front", "target_state": "locked"}
    assert ab.build(lock, {})["actions"][0]["action"] == "lock.lock"
    odd = {**SEQ, "target_entity": "light.bath", "target_state": "flashing"}
    assert ab.build(odd, {}) is None


# ---------------------------------------------------------------- AI reply


def test_parse_review() -> None:
    review = parse_review(
        'Sure! {"suggest": "true", "title": "Night light", '
        '"explanation": "Because.", "concerns": ""} Hope that helps.'
    )
    assert review.suggest is True
    assert review.title == "Night light"
    with pytest.raises(ReviewError):
        parse_review("I think yes")
    with pytest.raises(ReviewError):
        parse_review('{"title": "no verdict"}')


# ---------------------------------------------------------------- end to end

URL = "http://ai.test/v1"


def _ai_reply(suggest: bool) -> dict:
    content = json.dumps(
        {
            "suggest": suggest,
            "title": "Night bathroom light",
            "explanation": "You usually turn it on after getting up at night.",
            "concerns": "Guests will trigger it too.",
        }
    )
    return {"model": "m", "choices": [{"message": {"content": content}}]}


async def _setup(hass: HomeAssistant, tmp_path: Path) -> MockConfigEntry:
    hass.config.config_dir = str(tmp_path)
    (tmp_path / "configuration.yaml").write_text(
        "automation: !include automations.yaml\n"
    )
    (tmp_path / "automations.yaml").write_text("[]\n")
    assert await async_setup_component(hass, "automation", {"automation": []})
    assert await async_setup_component(hass, "repairs", {})

    source = MockConfigEntry(domain="test")
    source.add_to_hass(hass)
    ids = []
    for name, domain, cls in (
        ("Bedroom Motion", "binary_sensor", "motion"),
        ("Bathroom Light", "light", None),
    ):
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=source.entry_id, identifiers={("test", name)}, name=name
        )
        er.async_get(hass).async_get_or_create(
            domain,
            "test",
            name,
            device_id=device.id,
            config_entry=source,
            original_device_class=cls,
            suggested_object_id=name.lower().replace(" ", "_"),
        )
        ids.append(device.id)

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options={
            CONF_DEVICES: ids,
            CONF_HISTORY_DAYS: 30,
            CONF_ANALYSIS_FREQUENCY: "daily",
            CONF_AI_PROVIDER: "openai_compatible",
            CONF_AI_URL: URL,
            CONF_AI_API_KEY: "",
            CONF_AI_MODEL: "m",
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    # 14 nights: motion, then the bathroom light by hand ~15 s later.
    manager = entry.runtime_data
    start = dt_util.now().replace(hour=1, minute=10, second=0, microsecond=0)
    events = []
    for d in range(1, 15):
        t = (start - timedelta(days=d)).timestamp() + (d * 7) % 23 * 60
        events += [
            Event(t, "binary_sensor.bedroom_motion", "on", "device"),
            Event(t + 15, "light.bathroom_light", "on", "user"),
            Event(t + 60, "binary_sensor.bedroom_motion", "off", "device"),
            Event(t + 300, "light.bathroom_light", "off", "user"),
        ]
    await hass.async_add_executor_job(manager._events.add, events)
    return entry


def _bath_suggestion(entry: MockConfigEntry) -> dict:
    return next(
        s
        for s in entry.runtime_data.suggestions.items.values()
        if s["pattern"]["kind"] == "sequence"
        and s["pattern"]["target_entity"] == "light.bathroom_light"
        and s["pattern"]["target_state"] == "on"
    )


async def test_accept_creates_automation(
    hass: HomeAssistant, tmp_path: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(f"{URL}/chat/completions", json=_ai_reply(True))
    entry = await _setup(hass, tmp_path)
    manager = entry.runtime_data
    await manager.async_run_analysis("manual")
    await hass.async_block_till_done()

    item = _bath_suggestion(entry)
    assert item["status"] == "pending"
    assert item["review"]["title"] == "Night bathroom light"
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id(item["key"]))
    assert issue is not None and issue.is_fixable
    assert int(hass.states.get("sensor.homemind_suggestions").state) >= 1

    flows = repairs_flow_manager(hass)
    result = await flows.async_init(DOMAIN, data={"issue_id": issue.issue_id})
    assert result["type"] is FlowResultType.MENU
    assert "Night bathroom light" in result["description_placeholders"]["title"]
    result = await flows.async_configure(result["flow_id"], {"next_step_id": "accept"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()

    saved = load_yaml(str(tmp_path / "automations.yaml"))
    assert len(saved) == 1
    assert saved[0]["alias"] == "HomeMind: Night bathroom light"
    assert saved[0]["triggers"][0]["entity_id"] == "binary_sensor.bedroom_motion"
    automation = hass.states.get(result["data"]["entity_id"])
    assert automation is not None and automation.state == "on"

    assert _bath_suggestion(entry)["status"] == "accepted"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue.issue_id) is None

    # Never suggested again, even after another analysis.
    await manager.async_run_analysis("manual")
    assert _bath_suggestion(entry)["status"] == "accepted"
    assert len(load_yaml(str(tmp_path / "automations.yaml"))) == 1


async def test_reject_and_ai_decline(
    hass: HomeAssistant, tmp_path: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(f"{URL}/chat/completions", json=_ai_reply(True))
    entry = await _setup(hass, tmp_path)
    manager = entry.runtime_data
    await manager.async_run_analysis("manual")
    item = _bath_suggestion(entry)

    flows = repairs_flow_manager(hass)
    result = await flows.async_init(DOMAIN, data={"issue_id": issue_id(item["key"])})
    result = await flows.async_configure(result["flow_id"], {"next_step_id": "reject"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _bath_suggestion(entry)["status"] == "rejected"
    assert load_yaml(str(tmp_path / "automations.yaml")) in ([], None)

    # Survives a reload.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _bath_suggestion(entry)["status"] == "rejected"


async def test_ai_declines(
    hass: HomeAssistant, tmp_path: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    aioclient_mock.post(f"{URL}/chat/completions", json=_ai_reply(False))
    entry = await _setup(hass, tmp_path)
    await entry.runtime_data.async_run_analysis("manual")
    item = _bath_suggestion(entry)
    assert item["status"] == "declined"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id(item["key"])) is None
    assert hass.states.get("sensor.homemind_suggestions").state == "0"


async def test_skip_for_7_days(
    hass: HomeAssistant,
    tmp_path: Path,
    aioclient_mock: AiohttpClientMocker,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Skipping hides the repair, frees a slot, and it returns after 7 days."""
    from pytest_homeassistant_custom_component.common import async_fire_time_changed

    aioclient_mock.post(f"{URL}/chat/completions", json=_ai_reply(True))
    entry = await _setup(hass, tmp_path)
    manager = entry.runtime_data
    await manager.async_run_analysis("manual")
    item = _bath_suggestion(entry)
    issue = issue_id(item["key"])

    flows = repairs_flow_manager(hass)
    result = await flows.async_init(DOMAIN, data={"issue_id": issue})
    assert result["menu_options"] == ["accept", "snooze", "reject"]
    result = await flows.async_configure(result["flow_id"], {"next_step_id": "snooze"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert _bath_suggestion(entry)["status"] == "snoozed"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue) is None
    sensor = hass.states.get("sensor.homemind_suggestions")
    assert sensor.attributes["skipped_for_now"]
    assert item["key"] not in [s["key"] for s in manager.suggestions.pending]

    # Another analysis doesn't bring it back early, and nothing is lost on reload.
    await manager.async_run_analysis("manual")
    assert _bath_suggestion(entry)["status"] == "snoozed"
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert _bath_suggestion(entry)["status"] == "snoozed"

    # After 7 days it's back in Repairs.
    freezer.tick(timedelta(days=7, hours=1))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert _bath_suggestion(entry)["status"] == "pending"
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue) is not None
