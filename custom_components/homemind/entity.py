"""Base entity for HomeMind."""

from __future__ import annotations

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity import Entity

from .const import DOMAIN, NAME, signal_updated
from .manager import HomeMindManager


class HomeMindEntity(Entity):
    """An entity on the HomeMind service device."""

    _attr_has_entity_name = True
    _attr_should_poll = False

    def __init__(self, manager: HomeMindManager, key: str) -> None:
        """Initialize the entity."""
        self.manager = manager
        entry_id = manager.entry.entry_id
        self._attr_translation_key = key
        self._attr_unique_id = f"{entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry_id)},
            name=NAME,
            manufacturer=NAME,
            entry_type=DeviceEntryType.SERVICE,
        )

    async def async_added_to_hass(self) -> None:
        """Refresh whenever the manager reports a change."""
        self.async_on_remove(
            async_dispatcher_connect(
                self.hass,
                signal_updated(self.manager.entry.entry_id),
                self._handle_update,
            )
        )

    @callback
    def _handle_update(self) -> None:
        self.async_write_ha_state()
