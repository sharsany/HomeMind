"""Accept or reject HomeMind suggestions from Settings > Repairs."""

from __future__ import annotations

from typing import Any

from homeassistant.components.repairs import RepairsFlow
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError

from .const import DOMAIN
from .suggestions import Suggestions, placeholders


class SuggestionFlow(RepairsFlow):
    """Show one suggestion; add the automation or dismiss it."""

    def __init__(self, suggestions: Suggestions, key: str) -> None:
        """Initialize."""
        self._suggestions = suggestions
        self._key = key

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Show the suggestion with two choices."""
        item = self._suggestions.items.get(self._key)
        if item is None or item["status"] != "pending":
            return self.async_abort(reason="already_decided")
        return self.async_show_menu(
            step_id="init",
            menu_options=["accept", "snooze", "reject"],
            description_placeholders=placeholders(item),
        )

    async def async_step_accept(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Create the automation."""
        try:
            entity_id = await self._suggestions.async_accept(self._key)
        except HomeAssistantError as err:
            return self.async_abort(
                reason="create_failed", description_placeholders={"error": str(err)}
            )
        return self.async_create_entry(data={"entity_id": entity_id})

    async def async_step_snooze(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Ask again in 7 days."""
        await self._suggestions.async_snooze(self._key)
        return self.async_create_entry(data={})

    async def async_step_reject(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Remember the user's no."""
        await self._suggestions.async_reject(self._key)
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Called by Home Assistant when the user opens a HomeMind repair."""
    entries = [
        e
        for e in hass.config_entries.async_entries(DOMAIN)
        if e.state is ConfigEntryState.LOADED
    ]
    if not entries or not data:
        raise HomeAssistantError("HomeMind isn't loaded")
    return SuggestionFlow(entries[0].runtime_data.suggestions, data["key"])
