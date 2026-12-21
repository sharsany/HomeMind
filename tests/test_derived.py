"""Tests for AI-proposed sensors: rules, replay over history, creation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path

from homeassistant.components.repairs import repairs_flow_manager
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.homemind import derived
from custom_components.homemind.const import DOMAIN
from custom_components.homemind.derived import Spec, simulate, to_spec
from custom_components.homemind.patterns import Event
from custom_components.homemind.suggestions import issue_id

from .test_suggestions import URL, _setup

TZ = UTC
START = datetime(2026, 11, 1, tzinfo=TZ)
MOTION = ["binary_sensor.m1", "binary_sensor.m2", "binary_sensor.m3"]


def _ts(day: int, hh: int, mm: int, ss: int = 0) -> float:
    return (START + timedelta(days=day, hours=hh, minutes=mm, seconds=ss)).timestamp()


def _blip(day: int, hh: int, mm: int, entity: str) -> list[Event]:
    """One minute of motion."""
    return [
        Event(_ts(day, hh, mm), entity, "on"),
        Event(_ts(day, hh, mm + 1), entity, "off"),
    ]


def _night_events() -> list[Event]:
    ev = [Event(_ts(0, 0, 0), e, "off") for e in MOTION]
    for d in range(10):  # daytime: lots of motion, together
        for i, e in enumerate(MOTION):
            ev += [Event(_ts(d, 14, i), e, "on"), Event(_ts(d, 14, i, 30), e, "off")]
        # most nights: one sensor alone
        ev += [
            Event(_ts(d, 2, 0), MOTION[0], "on"),
            Event(_ts(d, 2, 1), MOTION[0], "off"),
        ]
    # two odd nights: two sensors at once
    for d in (3, 7):
        ev += [
            Event(_ts(d, 3, 0), MOTION[1], "on"),
            Event(_ts(d, 3, 1), MOTION[1], "off"),
        ]
        ev += [
            Event(_ts(d, 3, 2), MOTION[2], "on"),
            Event(_ts(d, 3, 3), MOTION[2], "off"),
        ]
    return sorted(ev, key=lambda e: e.ts)


def test_activity_cluster_at_night() -> None:
    spec = Spec("activity_cluster", "Abnormal activity", MOTION, 2, 5, 0, 5)
    on = simulate(spec, _night_events(), TZ)
    assert [datetime.fromtimestamp(s, TZ).day for s, _ in on] == [4, 8]
    # On for 5 minutes after the first of the two, then off again.
    assert on[0][1] - on[0][0] == 5 * 60 - 2 * 60
    times, text = derived.evidence(spec, _night_events(), TZ)
    assert times == 2
    assert "2 times, on 2 different days" in text
    # Without the night limit, every afternoon counts too.
    anytime = Spec("activity_cluster", "Busy", MOTION, 2, 5)
    assert len(simulate(anytime, _night_events(), TZ)) == 12


def test_on_too_long_and_any_all() -> None:
    door = "binary_sensor.garage"
    events = [
        Event(_ts(0, 8, 0), door, "off"),
        Event(_ts(0, 9, 0), door, "on"),
        Event(_ts(0, 9, 3), door, "off"),  # 3 minutes: fine
        Event(_ts(0, 18, 0), door, "on"),
        Event(_ts(0, 19, 0), door, "off"),  # an hour: left open
    ]
    spec = Spec("on_too_long", "Garage left open", [door], state="on", minutes=15)
    on = simulate(spec, events, TZ)
    assert on == [(_ts(0, 18, 15), _ts(0, 19, 0))]
    assert len(simulate(Spec("any_on", "x", [door]), events, TZ)) == 2
    assert len(simulate(Spec("all_off", "x", [door]), events, TZ)) == 3


def test_to_spec_validation() -> None:
    known = set(MOTION) | {"light.a"}
    spec = to_spec(
        {
            "kind": "activity_cluster",
            "name": "Abnormal_Activity!",
            "entities": MOTION,
            "min_count": 9,
            "window_min": "5",
            "start_hour": 0,
            "end_hour": 5,
            "device_class": "PROBLEM",
        },
        known,
    )
    assert spec.name == "Abnormal Activity"
    assert spec.min_count == 3  # capped at the number of sensors
    assert spec.device_class == "problem"
    assert (
        to_spec(
            {"kind": "activity_cluster", "name": "x y", "entities": MOTION[:1]}, known
        )
        is None
    )
    assert (
        to_spec({"kind": "any_on", "name": "Bad", "entities": ["light.zz"]}, known)
        is None
    )
    assert (
        to_spec({"kind": "template", "name": "Bad", "entities": MOTION}, known) is None
    )
    assert "only between 00:00 and 05:00" in derived.describe(spec, {})


async def test_sensor_idea_created_and_live(
    hass: HomeAssistant, tmp_path: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    """The AI proposes a sensor; accepting it creates a working binary sensor."""
    content = {
        "automations": [],
        "sensors": [
            {
                "kind": "on_too_long",
                "name": "Bathroom light left on",
                "entities": ["light.bathroom_light"],
                "state": "on",
                "minutes": 30,
                "device_class": "problem",
                "title": "Bathroom light left on",
                "explanation": "Turns on when the light has been on 30 minutes.",
                "why": "So you notice it and save energy.",
                "data": "It is usually on for 5 minutes.",
                "concerns": "Long baths.",
            }
        ],
    }
    reply = {"model": "m", "choices": [{"message": {"content": json.dumps(content)}}]}
    aioclient_mock.post(f"{URL}/chat/completions", json=reply)
    entry = await _setup(hass, tmp_path)
    manager = entry.runtime_data
    await manager.async_run_analysis("manual")

    item = next(
        s for s in manager.suggestions.items.values() if s.get("source") == "ai_sensor"
    )
    assert "never have turned on" in item["pattern"]["description"]
    issue = ir.async_get(hass).async_get_issue(DOMAIN, issue_id(item["key"]))
    assert issue.translation_key == "sensor_suggestion"

    flows = repairs_flow_manager(hass)
    result = await flows.async_init(DOMAIN, data={"issue_id": issue.issue_id})
    assert (
        result["description_placeholders"]["why"] == "So you notice it and save energy."
    )
    result = await flows.async_configure(result["flow_id"], {"next_step_id": "accept"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    entity_id = result["data"]["entity_id"]
    assert entity_id == "binary_sensor.homemind_bathroom_light_left_on"
    assert hass.states.get(entity_id).state == "off"

    # Live: the light stays on for 31 minutes -> the sensor turns on.
    hass.states.async_set("light.bathroom_light", "on")
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "off"
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=31))
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state.state == "on"
    assert state.attributes["device_class"] == "problem"
    hass.states.async_set("light.bathroom_light", "off")
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "off"

    # Still there after a reload.
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert er.async_get(hass).async_get(entity_id) is not None
    assert hass.states.get(entity_id).state == "off"
