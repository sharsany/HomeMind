"""HomeMind status sensors."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import HomeMindConfigEntry
from .const import CONF_AI_MODEL, CONF_AI_URL
from .entity import HomeMindEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HomeMindConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up HomeMind sensors."""
    manager = entry.runtime_data
    async_add_entities(
        [
            StatusSensor(manager, "status"),
            TrackedDevicesSensor(manager, "tracked_devices"),
            TrackedEntitiesSensor(manager, "tracked_entities"),
            LastAnalysisSensor(manager, "last_analysis"),
            AIEngineSensor(manager, "ai_engine"),
            PatternsSensor(manager, "patterns_found"),
            EventsRecordedSensor(manager, "events_recorded"),
            SuggestionsSensor(manager, "suggestions"),
            TokenUsageSensor(manager, "token_usage"),
        ]
    )


class StatusSensor(HomeMindEntity, SensorEntity):
    """Whether HomeMind is idle or analyzing."""

    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["idle", "analyzing", "importing"]

    @property
    def native_value(self) -> str:
        """Return the status."""
        if self.manager.analyzing:
            return "analyzing"
        if self.manager.importing:
            return "importing"
        return "idle"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Show the learning settings."""
        return {
            "past_data_considered_days": self.manager.history_days,
            "analysis_interval_hours": self.manager.analysis_interval.total_seconds()
            / 3600,
        }


class TrackedDevicesSensor(HomeMindEntity, SensorEntity):
    """How many devices HomeMind is learning from."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> int:
        """Return the device count."""
        return len(self.manager.profiles)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """List the devices by name and area."""
        return {
            "devices": [
                f"{p.name} ({p.area})" if p.area else p.name
                for p in self.manager.profiles
            ],
            "missing_devices": len(self.manager.missing_device_ids),
        }


class TrackedEntitiesSensor(HomeMindEntity, SensorEntity):
    """How many entities HomeMind is learning from."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> int:
        """Return the entity count."""
        return self.manager.entity_count


class LastAnalysisSensor(HomeMindEntity, SensorEntity):
    """When the last analysis finished."""

    _attr_device_class = SensorDeviceClass.TIMESTAMP

    @property
    def native_value(self) -> datetime | None:
        """Return the time of the last analysis."""
        return self.manager.last_analysis

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Show what started it."""
        return {"trigger": self.manager.last_trigger}


class AIEngineSensor(HomeMindEntity, SensorEntity):
    """Which AI engine and model HomeMind uses."""

    @property
    def native_value(self) -> str:
        """Return the model name, or 'Not configured'."""
        if not self.manager.ai_configured:
            return "Not configured"
        return self.manager.entry.options[CONF_AI_MODEL]

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Show the engine type and address (never the API key)."""
        return {
            "provider": self.manager.ai_provider,
            "url": self.manager.entry.options.get(CONF_AI_URL),
        }


class PatternsSensor(HomeMindEntity, SensorEntity):
    """How many candidate automations the last analysis found."""

    _attr_state_class = None

    @property
    def native_value(self) -> int:
        """Return the number of patterns."""
        return len(self.manager.patterns)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The top patterns in plain English, plus analysis statistics."""
        return {
            "patterns": [p["description"] for p in self.manager.patterns[:15]],
            **self.manager.analysis_stats,
        }


class EventsRecordedSensor(HomeMindEntity, SensorEntity):
    """How many device changes HomeMind has stored."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    @property
    def native_value(self) -> int:
        """Return the stored event count."""
        return self.manager.events_stored

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """How many entities are being recorded."""
        return {"recorded_entities": len(self.manager.recorded_entity_ids)}


class TokenUsageSensor(HomeMindEntity, SensorEntity):
    """AI tokens the last finished analysis used."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "tokens"
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def native_value(self) -> int | None:
        """Return input plus output tokens; unknown before the first run."""
        return self.manager.token_usage.get("total")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """How the total splits up."""
        return {k: v for k, v in self.manager.token_usage.items() if k != "total"}


class SuggestionsSensor(HomeMindEntity, SensorEntity):
    """Suggestions waiting for a yes or no (see Settings > Repairs)."""

    @property
    def native_value(self) -> int:
        """Return how many suggestions are waiting."""
        return len(self.manager.suggestions.pending)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Titles of waiting suggestions and decision counts."""
        items = self.manager.suggestions.items.values()
        return {
            "waiting": [
                (s.get("review") or {}).get("title") or s["summary"]
                for s in self.manager.suggestions.pending
            ],
            "last_ai_result": self.manager.analysis_stats.get("ai_result"),
            "skipped_for_now": [
                (s.get("review") or {}).get("title") or s["summary"]
                for s in self.manager.suggestions.snoozed
            ],
            "accepted": sum(1 for s in items if s["status"] == "accepted"),
            "rejected": sum(1 for s in items if s["status"] == "rejected"),
            "declined_by_ai": sum(1 for s in items if s["status"] == "declined"),
        }
