"""Tests for live recording and the analysis pipeline inside Home Assistant."""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import Context, HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.homemind.const import (
    CONF_ANALYSIS_FREQUENCY,
    CONF_DEVICES,
    CONF_HISTORY_DAYS,
    DOMAIN,
)
from custom_components.homemind.patterns import Event


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    source = MockConfigEntry(domain="test")
    source.add_to_hass(hass)
    dev_reg, ent_reg = dr.async_get(hass), er.async_get(hass)
    ids = []
    for name, domain, cls in (
        ("Bedroom Motion", "binary_sensor", "motion"),
        ("Bathroom Light", "light", None),
    ):
        device = dev_reg.async_get_or_create(
            config_entry_id=source.entry_id, identifiers={("test", name)}, name=name
        )
        ent_reg.async_get_or_create(
            domain,
            "test",
            name,
            device_id=device.id,
            config_entry=source,
            original_device_class=cls,
            suggested_object_id=name.lower().replace(" ", "_"),
        )
        ids.append(device.id)
    hass.states.async_set("binary_sensor.bedroom_motion", "off")
    hass.states.async_set("light.bathroom_light", "off")

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options={
            CONF_DEVICES: ids,
            CONF_HISTORY_DAYS: 30,
            CONF_ANALYSIS_FREQUENCY: "daily",
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def test_records_changes_with_origin(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    manager = entry.runtime_data
    assert manager.recorded_entity_ids == [
        "binary_sensor.bedroom_motion",
        "light.bathroom_light",
    ]

    hass.states.async_set("binary_sensor.bedroom_motion", "on")
    hass.states.async_set(
        "light.bathroom_light", "on", context=Context(user_id="someone")
    )
    hass.states.async_set(
        "light.bathroom_light", "off", context=Context(parent_id="automation-run")
    )
    hass.states.async_set(  # attribute-only change: not recorded
        "light.bathroom_light", "off", {"brightness": 10}
    )
    await hass.async_block_till_done()

    await manager.async_run_analysis("manual")
    events = await hass.async_add_executor_job(manager._events.load, 0.0, None)
    assert [(e.entity_id, e.state, e.origin) for e in events] == [
        ("binary_sensor.bedroom_motion", "on", "device"),
        ("light.bathroom_light", "on", "user"),
        ("light.bathroom_light", "off", "automation"),
    ]
    assert hass.states.get("sensor.homemind_events_recorded").state == "3"


async def test_analysis_finds_pattern_and_survives_reload(hass: HomeAssistant) -> None:
    entry = await _setup(hass)
    manager = entry.runtime_data

    # 14 nights of: motion at 01:10, bathroom light 15 seconds later.
    start = dt_util.now().replace(hour=1, minute=10, second=0, microsecond=0)
    events = []
    for d in range(1, 15):
        jitter = (d * 7) % 23 * 60  # people aren't punctual
        t = (start - timedelta(days=d)).timestamp() + jitter
        events += [
            Event(t, "binary_sensor.bedroom_motion", "on", "device"),
            Event(t + 15, "light.bathroom_light", "on", "user"),
            Event(t + 60, "binary_sensor.bedroom_motion", "off", "device"),
            Event(t + 300, "light.bathroom_light", "off", "user"),
        ]
    await hass.async_add_executor_job(manager._events.add, events)

    await manager.async_run_analysis("manual")
    await hass.async_block_till_done()
    state = hass.states.get("sensor.homemind_patterns_found")
    assert int(state.state) >= 1
    assert any(
        text.startswith("When bedroom motion changes to on")
        and "bathroom light changes to on about 15 seconds later" in text
        for text in state.attributes["patterns"]
    )
    assert state.attributes["events_analyzed"] == 56

    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.homemind_patterns_found").state == state.state
