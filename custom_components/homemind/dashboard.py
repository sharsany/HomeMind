"""The HomeMind dashboard in the sidebar.

Home Assistant builds it from HomeMind's entities each time it's opened, so
sensors and automations created from suggestions show up by themselves.

There is no public API for an integration to add a dashboard. The few
internals used here are kept in this file, and if a Home Assistant version
changes them, HomeMind logs a warning and works on without the dashboard.
"""

from __future__ import annotations

from collections.abc import Callable
import logging
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.json import json_bytes, json_fragment

from .const import DOMAIN, NAME, signal_updated

if TYPE_CHECKING:
    from .manager import HomeMindManager

_LOGGER = logging.getLogger(__name__)

URL_PATH = DOMAIN
ICON = "mdi:home-analytics"
REPAIRS = "/config/repairs"
SETTINGS = f"/config/integrations/integration/{DOMAIN}"

STATUS_KEYS = ("status", "last_analysis", "ai_engine", "token_usage")
SUGGESTION_KEYS = ("suggestions", "patterns_found")

SUGGESTIONS_TEXT = """\
{%% set s = '%s' %%}
{%% set waiting = state_attr(s, 'waiting') or [] %%}
{%% set skipped = state_attr(s, 'skipped_for_now') or [] %%}
{%% if waiting %%}
**Waiting for your answer** ([open Repairs](%s))
{%% for title in waiting %%}
- {{ title }}
{%%- endfor %%}
{%% else %%}
Nothing is waiting for your answer.
{%% endif %%}
{%% if skipped %%}

**Skipped for 7 days**
{%% for title in skipped %%}
- {{ title }}
{%%- endfor %%}
{%% endif %%}
{%% if state_attr(s, 'last_ai_result') %%}

**Last analysis:** {{ state_attr(s, 'last_ai_result') }}
{%% endif %%}
"""


def _section(title: str, icon: str, cards: list[dict[str, Any]]) -> dict[str, Any]:
    heading = {"type": "heading", "heading": title, "icon": icon}
    return {"type": "grid", "cards": [heading, *cards]}


def _tile(entity_id: str, names: dict[str, str], **extra: Any) -> dict[str, Any]:
    card = {"type": "tile", "entity": entity_id, "grid_options": {"columns": "full"}}
    if name := names.get(entity_id):
        card["name"] = name
    return card | extra


def _text(content: str) -> dict[str, Any]:
    return {
        "type": "markdown",
        "content": content,
        "grid_options": {"columns": "full"},
    }


def build(
    entities: dict[str, str],
    created: list[str],
    automations: list[str],
    names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """The dashboard for these entities.

    `entities` maps HomeMind's own keys ("status", "suggestions", ...) to
    entity ids; `created` and `automations` came from accepted suggestions.
    `names` shortens what the tiles show, e.g. "Status" for "HomeMind Status".
    """
    names = names or {}
    rest = dict(entities)
    status = [_tile(rest.pop(k), names) for k in STATUS_KEYS if k in rest]
    if run := rest.pop("run_analysis", None):
        press = {
            "action": "perform-action",
            "perform_action": "button.press",
            "target": {"entity_id": run},
        }
        status.append(
            _tile(
                run, names, name="Run analysis now", tap_action=press, hide_state=True
            )
        )

    suggestions: list[dict[str, Any]] = []
    waiting = entities.get("suggestions")
    for key in SUGGESTION_KEYS:
        if key in rest:
            go = {"action": "navigate", "navigation_path": REPAIRS}
            extra = {"tap_action": go} if key == "suggestions" else {}
            suggestions.append(_tile(rest.pop(key), names, **extra))
    if waiting:
        suggestions.append(_text(SUGGESTIONS_TEXT % (waiting, REPAIRS)))

    made = [_tile(e, names) for e in created] or [
        _text("Sensors you create from HomeMind's suggestions appear here.")
    ]
    autos = [_tile(e, names) for e in automations] or [
        _text("Automations you add from HomeMind's suggestions appear here.")
    ]
    learning = [_tile(e, names) for _, e in sorted(rest.items())]
    learning.append(_text(f"[Change devices, settings or AI engine]({SETTINGS})"))
    return {
        "title": NAME,
        "views": [
            {
                "title": NAME,
                "path": "overview",
                "type": "sections",
                "max_columns": 3,
                "sections": [
                    _section("Analysis", "mdi:brain", status),
                    _section("Suggestions", "mdi:lightbulb-on-outline", suggestions),
                    _section("Sensors HomeMind created", "mdi:eye-outline", made),
                    _section("Automations from HomeMind", "mdi:robot-outline", autos),
                    _section("Learning", "mdi:school-outline", learning),
                ],
            }
        ],
    }


def current(hass: HomeAssistant, manager: HomeMindManager) -> dict[str, Any]:
    """The dashboard for what exists right now."""
    registry = er.async_get(hass)
    prefix = f"{manager.entry.entry_id}_"
    entities: dict[str, str] = {}
    created: list[str] = []
    for entry in er.async_entries_for_config_entry(registry, manager.entry.entry_id):
        if entry.disabled_by or entry.hidden_by:
            continue
        if entry.domain == "binary_sensor":
            created.append(entry.entity_id)
        else:
            entities[entry.unique_id.removeprefix(prefix)] = entry.entity_id

    # By unique id, so renamed automations are found and deleted ones aren't.
    automations = [
        entity_id
        for item in manager.suggestions.items.values()
        if item["status"] == "accepted" and "automation" in item
        if (
            entity_id := registry.async_get_entity_id(
                "automation", "automation", item["automation"]["id"]
            )
        )
    ]
    names: dict[str, str] = {}
    for entity_id in [*entities.values(), *created, *automations]:
        if state := hass.states.get(entity_id):
            short = state.name.removeprefix(f"{NAME} ").removeprefix(f"{NAME}: ")
            if short and short != state.name:
                names[entity_id] = short[0].upper() + short[1:]
    return build(entities, sorted(created), sorted(automations), names)


@callback
def async_add(hass: HomeAssistant, manager: HomeMindManager) -> Callable[[], None]:
    """Add the dashboard to the sidebar. Returns a function that removes it."""
    try:
        return _async_add(hass, manager)
    except Exception as err:  # noqa: BLE001 - internals may change; carry on
        _LOGGER.warning("Couldn't add the HomeMind dashboard: %s", err)
        return lambda: None


@callback
def _async_add(hass: HomeAssistant, manager: HomeMindManager) -> Callable[[], None]:
    from homeassistant.components import frontend
    from homeassistant.components.lovelace.const import LOVELACE_DATA, MODE_YAML
    from homeassistant.components.lovelace.dashboard import LovelaceConfig

    class HomeMindDashboard(LovelaceConfig):
        """A read-only dashboard, generated on demand."""

        shown: dict[str, Any] | None = None

        @property
        def mode(self) -> str:
            """Read-only, like a YAML dashboard."""
            return MODE_YAML

        async def async_get_info(self) -> dict[str, Any]:
            """Summary for Home Assistant's own overview."""
            return {"mode": self.mode, "views": 1}

        async def async_load(self, force: bool) -> dict[str, Any]:
            """The dashboard's content."""
            self.shown = current(self.hass, manager)
            return self.shown

        async def async_json(self, force: bool) -> json_fragment:
            """The content as JSON."""
            return json_fragment(json_bytes(await self.async_load(force)))

        @callback
        def refresh(self) -> None:
            """Tell open browsers when cards were added or removed."""
            if self.shown is None:
                return
            if (new := current(self.hass, manager)) != self.shown:
                self.shown = new
                self._config_updated()

    data = hass.data.get(LOVELACE_DATA)
    if data is None:
        _LOGGER.debug("Dashboards aren't loaded; skipping the HomeMind dashboard")
        return lambda: None
    if URL_PATH in data.dashboards:
        _LOGGER.warning("A dashboard at /%s already exists; leaving it", URL_PATH)
        return lambda: None

    dashboard = HomeMindDashboard(hass, URL_PATH, {"title": NAME, "icon": ICON})
    frontend.async_register_built_in_panel(
        hass,
        "lovelace",
        sidebar_title=NAME,
        sidebar_icon=ICON,
        frontend_url_path=URL_PATH,
        config={"mode": MODE_YAML},
    )
    data.dashboards[URL_PATH] = dashboard
    unsub = async_dispatcher_connect(
        hass, signal_updated(manager.entry.entry_id), dashboard.refresh
    )

    @callback
    def remove() -> None:
        unsub()
        if data.dashboards.get(URL_PATH) is dashboard:
            del data.dashboards[URL_PATH]
            frontend.async_remove_panel(hass, URL_PATH)

    return remove
