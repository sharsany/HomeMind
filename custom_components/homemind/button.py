"""HomeMind 'Run Analysis Now' button."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HomeMindConfigEntry
from .entity import HomeMindEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HomeMindConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the HomeMind button."""
    async_add_entities([RunAnalysisButton(entry.runtime_data, "run_analysis")])


class RunAnalysisButton(HomeMindEntity, ButtonEntity):
    """Start an analysis immediately."""

    async def async_press(self) -> None:
        """Run the analysis in the background so the UI does not wait on it."""
        self.manager.entry.async_create_background_task(
            self.hass,
            self.manager.async_run_analysis("manual"),
            "homemind_manual_analysis",
        )
