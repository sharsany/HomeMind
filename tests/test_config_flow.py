"""Tests for HomeMind discovery, setup wizard, options and button."""

from __future__ import annotations

from homeassistant import config_entries
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.homemind.const import (
    CONF_AI_PROVIDER,
    CONF_ANALYSIS_FREQUENCY,
    CONF_DEVICES,
    CONF_HISTORY_DAYS,
    DOMAIN,
)
from custom_components.homemind.discovery import discover_devices


def _add_device(
    hass: HomeAssistant,
    name: str,
    entities: list[tuple[str, str | None, EntityCategory | None]],
    area: str | None = None,
) -> str:
    """Register a fake device with (domain, device_class, category) entities."""
    source = MockConfigEntry(domain="test")
    source.add_to_hass(hass)
    area_id = ar.async_get(hass).async_get_or_create(area).id if area else None
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=source.entry_id, identifiers={("test", name)}, name=name
    )
    dr.async_get(hass).async_update_device(device.id, area_id=area_id)
    for i, (domain, device_class, category) in enumerate(entities):
        er.async_get(hass).async_get_or_create(
            domain,
            "test",
            f"{name}_{i}",
            device_id=device.id,
            config_entry=source,
            original_device_class=device_class,
            entity_category=category,
        )
    return device.id


async def test_discovery_and_suggestions(hass: HomeAssistant) -> None:
    """Motion sensors are pre-ticked, diagnostic-only devices are hidden."""
    motion = _add_device(
        hass,
        "Bedroom Motion",
        [
            ("binary_sensor", "motion", None),
            ("sensor", "battery", EntityCategory.DIAGNOSTIC),
        ],
        area="Bedroom",
    )
    plug = _add_device(hass, "Power Meter", [("sensor", "power", None)])
    zwave = _add_device(hass, "Hall Motion Sensor", [("binary_sensor", "safety", None)])
    _add_device(hass, "Router", [("sensor", None, EntityCategory.DIAGNOSTIC)])

    profiles = {p.device_id: p for p in discover_devices(hass)}

    assert set(profiles) == {motion, plug, zwave}
    assert profiles[zwave].suggested  # matched by name: "motion"
    assert profiles[motion].suggested
    assert profiles[motion].area == "Bedroom"
    assert len(profiles[motion].entities) == 1  # battery is diagnostic
    assert not profiles[plug].suggested


async def test_settings_toggles_and_services_ignored(hass: HomeAssistant) -> None:
    """Named 'enable' switches don't pre-tick; service devices are hidden."""
    source = MockConfigEntry(domain="test")
    source.add_to_hass(hass)
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)

    tracker = dev_reg.async_get_or_create(
        config_entry_id=source.entry_id, identifiers={("test", "t")}, name="Tracker"
    )
    ent_reg.async_get_or_create(
        "switch",
        "test",
        "gps",
        device_id=tracker.id,
        config_entry=source,
        original_name="GPS Enable",
    )
    service = dev_reg.async_get_or_create(
        config_entry_id=source.entry_id,
        identifiers={("test", "s")},
        name="Backup",
        entry_type=dr.DeviceEntryType.SERVICE,
    )
    ent_reg.async_get_or_create(
        "sensor", "test", "b", device_id=service.id, config_entry=source
    )
    plug = _add_device(hass, "Smart Plug", [("switch", None, None)])

    profiles = {p.device_id: p for p in discover_devices(hass)}

    assert service.id not in profiles
    assert not profiles[tracker.id].suggested
    assert profiles[plug].suggested


async def test_full_setup_flow(hass: HomeAssistant) -> None:
    """Pick devices, set learning options, and get working entities."""
    motion = _add_device(hass, "Bedroom Motion", [("binary_sensor", "motion", None)])
    light = _add_device(hass, "Bathroom Light", [("light", None, None)])

    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICES: []}
    )
    assert result["errors"] == {"base": "no_selection"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICES: [motion, light]}
    )
    assert result["step_id"] == "learning"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_HISTORY_DAYS: 90, CONF_ANALYSIS_FREQUENCY: "daily"},
    )
    assert result["step_id"] == "ai_provider"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_PROVIDER: "none"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"] == {
        CONF_DEVICES: [motion, light],
        CONF_HISTORY_DAYS: 90,
        CONF_ANALYSIS_FREQUENCY: "daily",
        "max_suggestions": 10,
        "dashboard": True,
        CONF_AI_PROVIDER: "none",
    }
    await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.states.get("sensor.homemind_devices_learned_from").state == "2"
    assert hass.states.get("sensor.homemind_status").state == "idle"
    assert hass.states.get("sensor.homemind_last_analysis").state == "unknown"
    assert hass.states.get("sensor.homemind_ai_engine").state == "Not configured"

    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": "button.homemind_run_analysis_now"},
        blocking=True,
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    last = hass.states.get("sensor.homemind_last_analysis")
    assert last.state != "unknown"
    assert last.attributes["trigger"] == "manual"

    # The last analysis survives a reload (e.g. after saving settings).
    entry = hass.config_entries.async_entries(DOMAIN)[0]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    reloaded = hass.states.get("sensor.homemind_last_analysis")
    assert reloaded.state == last.state
    assert reloaded.attributes["trigger"] == "manual"


async def test_options_flow(hass: HomeAssistant) -> None:
    """Changing options reloads with the new device list."""
    motion = _add_device(hass, "Bedroom Motion", [("binary_sensor", "motion", None)])
    light = _add_device(hass, "Bathroom Light", [("light", None, None)])
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options={
            CONF_DEVICES: [motion],
            CONF_HISTORY_DAYS: 14,
            CONF_ANALYSIS_FREQUENCY: "daily",
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.MENU
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "devices"}
    )
    assert result["step_id"] == "devices"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_DEVICES: [motion, light]}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {CONF_HISTORY_DAYS: 30, CONF_ANALYSIS_FREQUENCY: "weekly"},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)

    assert entry.options[CONF_HISTORY_DAYS] == 30
    assert hass.states.get("sensor.homemind_devices_learned_from").state == "2"


async def test_single_instance(hass: HomeAssistant) -> None:
    """A second setup is refused."""
    MockConfigEntry(domain=DOMAIN, unique_id=DOMAIN).add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
