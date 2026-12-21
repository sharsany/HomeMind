"""Sensors HomeMind created from the AI's ideas, after the user accepted them.

Each one follows a fixed rule (see derived.py) over existing entities, for
example "Abnormal activity": two or more motion sensors active within five
minutes of each other at night. Use them in your own automations, e.g. to
send a phone notification.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_track_point_in_utc_time,
    async_track_state_change_event,
)
from homeassistant.util import dt as dt_util

from . import HomeMindConfigEntry
from .derived import Evaluator, Spec, describe
from .entity import HomeMindEntity
from .manager import HomeMindManager

IGNORED = (STATE_UNAVAILABLE, STATE_UNKNOWN)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: HomeMindConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the sensors the user created, and allow adding more."""
    manager = entry.runtime_data
    platform = entity_platform.async_get_current_platform()
    async_add_entities(
        DerivedSensor(manager, key, spec)
        for key, spec in manager.suggestions.accepted_sensors
    )

    async def add(key: str) -> str:
        spec = Spec.from_dict(manager.suggestions.items[key]["spec"])
        sensor = DerivedSensor(manager, key, spec)
        await platform.async_add_entities([sensor])
        return sensor.entity_id

    manager.add_derived_sensor = add


class DerivedSensor(HomeMindEntity, BinarySensorEntity):
    """On or off according to a rule over other entities."""

    def __init__(self, manager: HomeMindManager, key: str, spec: Spec) -> None:
        """Initialize."""
        super().__init__(manager, "derived")
        from .automation_builder import automation_id

        self._spec = spec
        self._attr_translation_key = None
        self._attr_name = spec.name
        self._attr_unique_id = (
            f"{manager.entry.entry_id}_{automation_id(key).removeprefix('homemind_')}"
        )
        self._attr_device_class = spec.device_class
        self._evaluator = Evaluator(spec, dt_util.get_default_time_zone())
        self._cancel_timer: Any = None
        self._last_on: datetime | None = None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """The rule, so it's clear why the sensor is on."""
        return {
            "rule": describe(self._spec, self.manager._names()),
            "entities": self._spec.entities,
            "last_turned_on": self._last_on.isoformat() if self._last_on else None,
            "created_by": "HomeMind",
        }

    async def async_added_to_hass(self) -> None:
        """Start following the entities in the rule."""
        await super().async_added_to_hass()
        for entity_id in self._spec.entities:
            if (state := self.hass.states.get(entity_id)) and (
                state.state not in IGNORED
            ):
                self._evaluator.seed(
                    entity_id, state.state, state.last_changed.timestamp()
                )
        self.async_on_remove(
            async_track_state_change_event(
                self.hass, self._spec.entities, self._handle_change
            )
        )
        self.async_on_remove(self._cancel)
        self._refresh(dt_util.utcnow().timestamp())

    @callback
    def _handle_change(self, event: Event[EventStateChangedData]) -> None:
        new = event.data["new_state"]
        if new is None or new.state in IGNORED:
            return
        self._evaluator.update(
            event.data["entity_id"], new.state, new.last_changed.timestamp()
        )
        self._refresh(new.last_changed.timestamp())
        self.async_write_ha_state()

    @callback
    def _cancel(self) -> None:
        if self._cancel_timer:
            self._cancel_timer()
            self._cancel_timer = None

    @callback
    def _refresh(self, ts: float) -> None:
        value = self._evaluator.value(ts)
        if value and not self._attr_is_on:
            self._last_on = dt_util.utc_from_timestamp(ts)
        self._attr_is_on = value
        self._cancel()
        if (when := self._evaluator.next_check(ts)) is not None:
            self._cancel_timer = async_track_point_in_utc_time(
                self.hass, self._handle_timer, dt_util.utc_from_timestamp(when)
            )

    @callback
    def _handle_timer(self, now: datetime) -> None:
        self._cancel_timer = None
        self._refresh(now.timestamp())
        self.async_write_ha_state()

    @callback
    def _handle_update(self) -> None:
        """Ignore HomeMind's own status updates."""
