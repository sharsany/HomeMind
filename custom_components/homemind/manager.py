"""HomeMind manager: records events, schedules analysis, keeps results."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import contextlib
from datetime import datetime, timedelta
from functools import partial
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP
from homeassistant.core import (
    Event as HAEvent,
    EventStateChangedData,
    HomeAssistant,
    callback,
)
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .ai_client import AIClient, Usage
from .catalog import DeviceProfile
from .const import (
    AI_PROVIDER_NONE,
    ANALYSIS_FREQUENCIES,
    CONF_AI_API_KEY,
    CONF_AI_MODEL,
    CONF_AI_PROVIDER,
    CONF_AI_URL,
    CONF_ANALYSIS_FREQUENCY,
    CONF_DEVICES,
    CONF_HISTORY_DAYS,
    CONF_MAX_SUGGESTIONS,
    DEFAULT_ANALYSIS_FREQUENCY,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_MAX_SUGGESTIONS,
    DOMAIN,
    MAX_HISTORY_DAYS,
    signal_updated,
)
from .discovery import discover_devices
from .event_store import EventStore
from .history import async_import_history
from .ideas import EntityInfo
from .patterns import Event, Result, analyze
from .suggestions import Suggestions

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1
FLUSH_INTERVAL = timedelta(seconds=60)
# Entity kinds the pattern finder uses (numeric sensors come later).
RECORDED_KINDS = frozenset({"binary", "enum"})


def event_db_path(hass: HomeAssistant, entry_id: str) -> str:
    """Where the event history lives."""
    return hass.config.path(f"homemind_{entry_id}.db")


def _origin(new_state: Any) -> str:
    """Who caused a state change: an automation, a person, or the device."""
    context = new_state.context
    if context.parent_id is not None:
        return "automation"
    if context.user_id is not None:
        return "user"
    return "device"


class HomeMindManager:
    """Holds HomeMind's runtime state for one config entry."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Initialize the manager."""
        self.hass = hass
        self.entry = entry
        self.profiles: list[DeviceProfile] = []
        self.missing_device_ids: set[str] = set()
        self.analyzing = False
        self.importing = False
        self.last_analysis: datetime | None = None
        self.last_trigger: str | None = None
        self.patterns: list[dict[str, Any]] = []
        self.analysis_stats: dict[str, Any] = {}
        # AI tokens: counted during an analysis, published when it ends.
        self._usage = Usage()
        self.token_usage: dict[str, Any] = {}
        self.events_stored = 0
        self._buffer: list[Event] = []
        self._live_since: datetime = dt_util.utcnow()
        self._unsubs: list[Callable[[], None]] = []
        self._events = EventStore(event_db_path(hass, entry.entry_id))
        self.suggestions = Suggestions(hass, self)
        self.stopped = False
        # Set by binary_sensor.py: adds a sensor the user accepted.
        self.add_derived_sensor: Callable[[str], Awaitable[str]] | None = None
        # Survives reloads and restarts (config/.storage/homemind.<entry_id>).
        self._store: Store[dict] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}"
        )

    # ------------------------------------------------------------ settings

    @property
    def selected_device_ids(self) -> list[str]:
        """Device ids the user ticked in the checklist."""
        return list(self.entry.options.get(CONF_DEVICES, []))

    @property
    def history_days(self) -> int:
        """'Past data considered', in days."""
        return int(self.entry.options.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS))

    @property
    def max_suggestions(self) -> int:
        """The most new suggestions one analysis may add."""
        return int(
            self.entry.options.get(CONF_MAX_SUGGESTIONS, DEFAULT_MAX_SUGGESTIONS)
        )

    @property
    def analysis_interval(self) -> timedelta:
        """'Frequency of analysis'."""
        key = self.entry.options.get(
            CONF_ANALYSIS_FREQUENCY, DEFAULT_ANALYSIS_FREQUENCY
        )
        return ANALYSIS_FREQUENCIES.get(
            key, ANALYSIS_FREQUENCIES[DEFAULT_ANALYSIS_FREQUENCY]
        )

    @property
    def ai_provider(self) -> str:
        """The AI engine type, or "none" when not set up yet."""
        return self.entry.options.get(CONF_AI_PROVIDER, AI_PROVIDER_NONE)

    @property
    def ai_configured(self) -> bool:
        """Whether an AI engine has been set up."""
        return self.ai_provider != AI_PROVIDER_NONE and bool(
            self.entry.options.get(CONF_AI_MODEL)
        )

    @property
    def can_skip_thinking(self) -> bool:
        """Local OpenAI-style servers accept a switch to turn off reasoning."""
        return self.entry.options.get(CONF_AI_PROVIDER) == "openai_compatible"

    def ai_client(self, timeout: float = 120) -> AIClient | None:
        """A client for the configured AI engine, or None."""
        if not self.ai_configured:
            return None
        options = self.entry.options
        return AIClient(
            async_get_clientsession(self.hass),
            options[CONF_AI_URL],
            options.get(CONF_AI_API_KEY),
            options[CONF_AI_MODEL],
            timeout=timeout,
            usage=self._usage,
        )

    @property
    def entity_count(self) -> int:
        """Number of entities HomeMind is learning from."""
        return sum(len(p.entities) for p in self.profiles)

    @property
    def recorded_entity_ids(self) -> list[str]:
        """Entities whose changes are recorded for pattern finding."""
        return sorted(
            e.entity_id
            for p in self.profiles
            for e in p.entities
            if e.kind in RECORDED_KINDS
        )

    def _names(self) -> dict[str, str]:
        return {e.entity_id: e.name for p in self.profiles for e in p.entities}

    def _automations(self) -> dict[str, set[str]]:
        """Entity id -> Home Assistant automations that reference it."""
        if "automation" not in self.hass.config.components:
            return {}
        from homeassistant.components.automation import automations_with_entity

        result: dict[str, set[str]] = {}
        for entity_id in self.recorded_entity_ids:
            autos = automations_with_entity(self.hass, entity_id)
            if autos:
                result[entity_id] = set(autos)
        return result

    def _sun_times(self, days: int) -> dict:
        """Local sunrise/sunset (minutes after midnight) for recent days."""
        from homeassistant.helpers.sun import get_astral_event_date

        result = {}
        today = dt_util.now().date()
        for back in range(days + 2):
            day = today - timedelta(days=back)
            rise = get_astral_event_date(self.hass, "sunrise", day)
            sset = get_astral_event_date(self.hass, "sunset", day)
            if rise is None or sset is None:
                continue  # polar day or night
            rise, sset = dt_util.as_local(rise), dt_util.as_local(sset)
            result[day] = (rise.hour * 60 + rise.minute, sset.hour * 60 + sset.minute)
        return result

    def _entity_info(self) -> dict[str, EntityInfo]:
        return {
            e.entity_id: EntityInfo(e.name, p.area, p.name, e.device_class, e.primary)
            for p in self.profiles
            for e in p.entities
            if e.kind in RECORDED_KINDS
        }

    def _areas(self) -> dict[str, str]:
        return {
            e.entity_id: p.area for p in self.profiles for e in p.entities if p.area
        }

    def _devices(self) -> dict[str, str]:
        return {e.entity_id: p.device_id for p in self.profiles for e in p.entities}

    # ------------------------------------------------------------ lifecycle

    async def async_start(self) -> None:
        """Load saved state, start recording, and schedule analysis."""
        saved = await self._store.async_load() or {}
        if saved.get("last_analysis"):
            self.last_analysis = dt_util.parse_datetime(saved["last_analysis"])
            self.last_trigger = saved.get("last_trigger")
        self.patterns = saved.get("patterns", [])
        self.analysis_stats = saved.get("analysis_stats", {})
        self.token_usage = saved.get("token_usage", {})
        self.suggestions.load(saved.get("suggestions", {}))
        self.suggestions.sync_issues()

        self.refresh_profiles()
        await self.hass.async_add_executor_job(self._events.open)
        self.events_stored = await self.hass.async_add_executor_job(self._events.count)

        self._live_since = dt_util.utcnow()
        self._unsubs.append(
            async_track_state_change_event(
                self.hass, self.recorded_entity_ids, self._async_state_changed
            )
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass, self._async_flush, FLUSH_INTERVAL, name="HomeMind flush"
            )
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass,
                self._async_scheduled_analysis,
                self.analysis_interval,
                name="HomeMind scheduled analysis",
            )
        )
        self._unsubs.append(
            async_track_time_interval(
                self.hass,
                self._async_wake_snoozed,
                timedelta(hours=1),
                name="HomeMind skipped suggestions",
            )
        )
        self._unsubs.append(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._async_flush)
        )
        # Importing history can take a while; don't hold up startup.
        self.entry.async_create_background_task(
            self.hass, self._async_import_history(), "homemind_history_import"
        )

    async def async_stop(self) -> None:
        """Stop listeners, save buffered events, close the database."""
        self.stopped = True
        while self._unsubs:
            unsub = self._unsubs.pop()
            with contextlib.suppress(ValueError):  # stop listener already fired
                unsub()
        await self._async_flush()
        await self.hass.async_add_executor_job(self._events.close)

    @callback
    def refresh_profiles(self) -> None:
        """Re-read the selected devices from the registries."""
        selected = set(self.selected_device_ids)
        found = [p for p in discover_devices(self.hass) if p.device_id in selected]
        self.profiles = found
        self.missing_device_ids = selected - {p.device_id for p in found}
        if self.missing_device_ids:
            _LOGGER.warning(
                "%d selected device(s) no longer exist or have no learnable "
                "entities; reopen HomeMind's options to update the list",
                len(self.missing_device_ids),
            )

    # ------------------------------------------------------------ recording

    @callback
    def _async_state_changed(self, event: HAEvent[EventStateChangedData]) -> None:
        new_state = event.data["new_state"]
        old_state = event.data["old_state"]
        if new_state is None:
            return
        if old_state is not None and old_state.state == new_state.state:
            return  # attribute-only change
        self._buffer.append(
            Event(
                new_state.last_changed.timestamp(),
                new_state.entity_id,
                new_state.state,
                _origin(new_state),
            )
        )

    async def _async_flush(self, *_: Any) -> None:
        if not self._buffer:
            return
        batch, self._buffer = self._buffer, []
        written = await self.hass.async_add_executor_job(self._events.add, batch)
        self.events_stored += written

    async def _async_import_history(self) -> None:
        """Import recorder history for entities not imported before."""
        done = await self.hass.async_add_executor_job(self._events.backfilled)
        todo = [e for e in self.recorded_entity_ids if e not in done]
        if not todo:
            return
        self.importing = True
        self._notify()
        try:
            start = self._live_since - timedelta(days=MAX_HISTORY_DAYS)
            events = await async_import_history(
                self.hass, todo, start, self._live_since
            )
            written = await self.hass.async_add_executor_job(self._events.add, events)
            await self.hass.async_add_executor_job(self._events.mark_backfilled, todo)
            self.events_stored += written
            _LOGGER.info(
                "Imported %d past events for %d entities from the recorder",
                written,
                len(todo),
            )
        except Exception:
            _LOGGER.exception("Couldn't import recorder history; recording live only")
        finally:
            self.importing = False
            self._notify()

    # ------------------------------------------------------------ analysis

    async def _async_wake_snoozed(self, _now: datetime) -> None:
        """Show skipped suggestions again once their 7 days are up."""
        if self.suggestions.wake_snoozed():
            self.suggestions.sync_issues()
            await self.async_save()

    async def _async_scheduled_analysis(self, _now: datetime) -> None:
        # Tied to the entry, so unloading HomeMind cancels a running analysis.
        self.entry.async_create_background_task(
            self.hass,
            self.async_run_analysis("scheduled"),
            "homemind_scheduled_analysis",
        )

    async def async_run_analysis(self, trigger: str) -> None:
        """Run one analysis pass ("scheduled" or "manual")."""
        if self.analyzing or self.stopped:
            _LOGGER.debug("Analysis running or stopped; ignoring %s request", trigger)
            return
        self.analyzing = True
        self._usage = Usage()
        self._notify()
        try:
            self.refresh_profiles()
            await self._async_flush()
            now = dt_util.utcnow()
            pruned = await self.hass.async_add_executor_job(
                self._events.prune,
                (now - timedelta(days=MAX_HISTORY_DAYS)).timestamp(),
            )
            self.events_stored = max(0, self.events_stored - pruned)

            since = (now - timedelta(days=self.history_days)).timestamp()
            events = await self.hass.async_add_executor_job(
                self._events.load, since, set(self.recorded_entity_ids)
            )
            tz = dt_util.get_default_time_zone()
            names, devices = self._names(), self._devices()
            automations = self._automations()
            sun = self._sun_times(self.history_days)
            result: Result = await self.hass.async_add_executor_job(
                partial(
                    analyze,
                    events,
                    tz,
                    names=names,
                    device_of=devices,
                    automations=automations,
                    sun=sun,
                )
            )
            self.patterns = [p.as_dict() | {"key": p.key} for p in result.patterns]
            self.analysis_stats = {
                "events_analyzed": result.events,
                "changes_analyzed": result.transitions,
                "days_of_data": result.days,
                "already_automated_skipped": result.skipped_automated,
                "already_scheduled_skipped": result.skipped_scheduled,
            }
            self.last_analysis = now
            self.last_trigger = trigger
            reviews = await self.suggestions.async_process(
                self.patterns, names, self._areas()
            )
            self.analysis_stats["ai_reviews"] = reviews
            # Then let the AI look at the whole picture for ideas of its own.
            self.analysis_stats["ai_ideas"] = await self.suggestions.async_ideas(
                events=events,
                tz=tz,
                sun=sun,
                entities=self._entity_info(),
                skipped=result.skipped,
                automations=automations,
                device_of=devices,
                names=names,
            )
            self.analysis_stats["ai_result"] = self.suggestions.last_ai_result
            self.token_usage = {
                "total": self._usage.total,
                "input": self._usage.input,
                "output": self._usage.output,
                "reasoning": self._usage.reasoning,
                "ai_calls": self._usage.calls,
                "model": self.entry.options.get(CONF_AI_MODEL),
            }
            _LOGGER.info(
                "HomeMind analysis (%s): %d events over %.1f days -> %d patterns",
                trigger,
                result.events,
                result.days,
                len(result.patterns),
            )
            await self.async_save()
        except Exception:
            _LOGGER.exception("HomeMind analysis failed")
        finally:
            self.analyzing = False
            self._notify()

    async def async_add_derived_sensor(self, key: str) -> str:
        """Create an accepted sensor now. Returns its entity id."""
        if self.add_derived_sensor is None:
            raise HomeAssistantError("HomeMind's sensors aren't loaded")
        return await self.add_derived_sensor(key)

    async def async_save(self) -> None:
        """Save analysis results and suggestions."""
        await self._store.async_save(
            {
                "last_analysis": self.last_analysis.isoformat()
                if self.last_analysis
                else None,
                "last_trigger": self.last_trigger,
                "patterns": self.patterns,
                "analysis_stats": self.analysis_stats,
                "token_usage": self.token_usage,
                "suggestions": self.suggestions.items,
            }
        )
        self._notify()

    @callback
    def _notify(self) -> None:
        async_dispatcher_send(self.hass, signal_updated(self.entry.entry_id))
