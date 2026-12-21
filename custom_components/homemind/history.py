"""Import existing state history from Home Assistant's recorder."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from functools import partial
import logging
from typing import Any

from homeassistant.core import HomeAssistant, State
from homeassistant.util import dt as dt_util

from .patterns import Event

_LOGGER = logging.getLogger(__name__)


def _to_events(entity_id: str, items: Iterable[Any]) -> list[Event]:
    events: list[Event] = []
    for item in items:
        if isinstance(item, State):
            ts, state = item.last_changed.timestamp(), item.state
        elif isinstance(item, dict):
            state = item.get("state")
            changed = item.get("last_changed") or item.get("lu")
            if isinstance(changed, (int, float)):
                ts = float(changed)
            elif isinstance(changed, str):
                parsed = dt_util.parse_datetime(changed)
                if parsed is None:
                    continue
                ts = parsed.timestamp()
            else:
                continue
        else:
            continue
        if state is not None:
            events.append(Event(ts, entity_id, str(state), None))
    return events


async def async_import_history(
    hass: HomeAssistant,
    entity_ids: list[str],
    start: datetime,
    end: datetime,
) -> list[Event]:
    """State changes for `entity_ids` between start and end (oldest first)."""
    if not entity_ids or "recorder" not in hass.config.components:
        return []

    from homeassistant.components.recorder import get_instance, history

    states = await get_instance(hass).async_add_executor_job(
        partial(
            history.get_significant_states,
            hass,
            start,
            end,
            entity_ids,
            None,
            include_start_time_state=True,
            significant_changes_only=False,
            minimal_response=True,
            no_attributes=True,
        )
    )
    events: list[Event] = []
    for entity_id, items in states.items():
        events.extend(_to_events(entity_id, items))
    events.sort(key=lambda e: e.ts)
    _LOGGER.debug(
        "Imported %d history events for %d entities", len(events), len(states)
    )
    return events
