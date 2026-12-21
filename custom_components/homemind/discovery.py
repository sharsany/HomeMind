"""Discover the devices in Home Assistant and what data each one reports."""

from __future__ import annotations

from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import (
    area_registry as ar,
    device_registry as dr,
    entity_registry as er,
)

from .catalog import DeviceProfile, EntityProfile, classify_entity, sort_profiles
from .const import DOMAIN


@callback
def discover_devices(hass: HomeAssistant) -> list[DeviceProfile]:
    """Return every enabled device that has at least one learnable entity."""
    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    area_reg = ar.async_get(hass)

    profiles: list[DeviceProfile] = []
    for item in dev_reg.devices:
        # Newer Home Assistant yields device entries when iterating; older
        # versions yield device ids (and warn about using .values()).
        device = item if isinstance(item, dr.DeviceEntry) else dev_reg.async_get(item)
        if device is None:
            continue
        # Skip disabled devices and software services (backups, add-ons, AI).
        if device.disabled or device.entry_type is dr.DeviceEntryType.SERVICE:
            continue
        # Skip HomeMind's own device.
        if any(ident[0] == DOMAIN for ident in device.identifiers):
            continue

        entities: list[EntityProfile] = []
        for entry in er.async_entries_for_device(ent_reg, device.id):
            profile = _entity_profile(hass, entry)
            if profile is not None:
                entities.append(profile)
        if not entities:
            continue

        area = area_reg.async_get_area(device.area_id) if device.area_id else None
        profiles.append(
            DeviceProfile(
                device_id=device.id,
                name=device.name_by_user or device.name or device.id,
                area=area.name if area else None,
                manufacturer=device.manufacturer,
                model=device.model,
                entities=entities,
            )
        )
    return sort_profiles(profiles)


def _entity_profile(
    hass: HomeAssistant, entry: er.RegistryEntry
) -> EntityProfile | None:
    """Build an EntityProfile, or None if the entity is not useful to learn."""
    if entry.disabled_by is not None:
        return None
    # Diagnostic/config entities (signal strength, firmware, settings) are noise.
    if entry.entity_category in (EntityCategory.DIAGNOSTIC, EntityCategory.CONFIG):
        return None

    device_class = entry.device_class or entry.original_device_class
    state_class = (entry.capabilities or {}).get("state_class")
    kind = classify_entity(
        entry.domain, device_class, entry.unit_of_measurement, state_class
    )
    if kind is None:
        return None

    state = hass.states.get(entry.entity_id)
    name = (
        (state.name if state else None)
        or entry.name
        or entry.original_name
        or entry.entity_id
    )
    return EntityProfile(
        entity_id=entry.entity_id,
        name=name,
        domain=entry.domain,
        kind=kind,
        device_class=str(device_class) if device_class else None,
        unit=entry.unit_of_measurement,
        state_class=str(state_class) if state_class else None,
        primary=not entry.original_name,
    )
