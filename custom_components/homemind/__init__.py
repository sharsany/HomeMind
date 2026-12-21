"""HomeMind: learns how your home is used and suggests automations."""

from __future__ import annotations

import os

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import CONF_DASHBOARD, DEFAULT_DASHBOARD, DOMAIN
from .dashboard import async_add as async_add_dashboard
from .manager import STORAGE_VERSION, HomeMindManager, event_db_path

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.BUTTON, Platform.SENSOR]

type HomeMindConfigEntry = ConfigEntry[HomeMindManager]


async def async_setup_entry(hass: HomeAssistant, entry: HomeMindConfigEntry) -> bool:
    """Set up HomeMind from a config entry."""
    manager = HomeMindManager(hass, entry)
    await manager.async_start()
    entry.runtime_data = manager
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if entry.options.get(CONF_DASHBOARD, DEFAULT_DASHBOARD):
        entry.async_on_unload(async_add_dashboard(hass, manager))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: HomeMindConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        await entry.runtime_data.async_stop()
    return unloaded


async def _async_options_updated(
    hass: HomeAssistant, entry: HomeMindConfigEntry
) -> None:
    """Reload when the user changes devices or learning settings."""
    await hass.config_entries.async_reload(entry.entry_id)


async def async_remove_entry(hass: HomeAssistant, entry: HomeMindConfigEntry) -> None:
    """Delete HomeMind's saved state and event history when it is removed."""
    await Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}").async_remove()
    path = event_db_path(hass, entry.entry_id)
    if await hass.async_add_executor_job(os.path.exists, path):
        await hass.async_add_executor_job(os.remove, path)
