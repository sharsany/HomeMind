"""Turn a pattern into a Home Assistant automation config.

The automation is built by fixed rules, not by the AI, so it is always
valid and predictable. The AI only judges whether it is worth suggesting and
writes the title and explanation. Pure Python, no Home Assistant imports.
"""

from __future__ import annotations

import hashlib
from typing import Any

from .patterns import PERIODS

# (domain, target state) -> service that produces that state.
SERVICES: dict[tuple[str, str], str] = {
    ("light", "on"): "light.turn_on",
    ("light", "off"): "light.turn_off",
    ("switch", "on"): "switch.turn_on",
    ("switch", "off"): "switch.turn_off",
    ("fan", "on"): "fan.turn_on",
    ("fan", "off"): "fan.turn_off",
    ("input_boolean", "on"): "input_boolean.turn_on",
    ("input_boolean", "off"): "input_boolean.turn_off",
    ("siren", "on"): "siren.turn_on",
    ("siren", "off"): "siren.turn_off",
    ("humidifier", "on"): "humidifier.turn_on",
    ("humidifier", "off"): "humidifier.turn_off",
    ("lock", "locked"): "lock.lock",
    ("lock", "unlocked"): "lock.unlock",
    ("cover", "open"): "cover.open_cover",
    ("cover", "closed"): "cover.close_cover",
    ("valve", "open"): "valve.open_valve",
    ("valve", "closed"): "valve.close_valve",
    ("media_player", "on"): "media_player.turn_on",
    ("media_player", "off"): "media_player.turn_off",
    ("media_player", "playing"): "media_player.media_play",
    ("media_player", "paused"): "media_player.media_pause",
    ("vacuum", "cleaning"): "vacuum.start",
    ("vacuum", "docked"): "vacuum.return_to_base",
}

# What the action does, in words.
VERBS: dict[str, str] = {
    "turn_on": "turn on",
    "turn_off": "turn off",
    "lock": "lock",
    "unlock": "unlock",
    "open_cover": "open",
    "close_cover": "close",
    "open_valve": "open",
    "close_valve": "close",
    "media_play": "play",
    "media_pause": "pause",
    "start": "start",
    "return_to_base": "send home",
}

PERIOD_BOUNDS = {
    name: (hours.start, hours.stop % 24) for name, hours in PERIODS.items()
}
PERIOD_WORDS = {
    "night": "between midnight and 6am",
    "morning": "between 6am and noon",
    "afternoon": "between noon and 6pm",
    "evening": "between 6pm and midnight",
}


def automation_id(pattern_key: str) -> str:
    """Stable automation id for a pattern."""
    return "homemind_" + hashlib.sha1(pattern_key.encode()).hexdigest()[:12]


def service_for(entity_id: str, state: str) -> str | None:
    """The service that puts `entity_id` into `state`, if HomeMind knows one."""
    domain = entity_id.split(".", 1)[0]
    if domain == "climate":
        return "climate.set_hvac_mode"
    return SERVICES.get((domain, state))


def _action(entity_id: str, state: str) -> dict[str, Any] | None:
    service = service_for(entity_id, state)
    if service is None:
        return None
    action: dict[str, Any] = {"action": service, "target": {"entity_id": entity_id}}
    if service == "climate.set_hvac_mode":
        action["data"] = {"hvac_mode": state}
    return action


def build(pattern: dict[str, Any], names: dict[str, str]) -> dict[str, Any] | None:
    """Automation config (new-style keys) for a pattern dict, or None."""
    target, state = pattern["target_entity"], pattern["target_state"]
    action = _action(target, state)
    if action is None:
        return None
    config: dict[str, Any] = {
        "id": automation_id(pattern["key"]),
        "alias": f"HomeMind: {summary(pattern, names)}"[:100],
        "description": "Suggested by HomeMind from patterns in your home.",
        "triggers": [],
        "conditions": [],
        "actions": [action],
        "mode": "single",
    }
    if pattern["kind"] == "sequence":
        config["triggers"].append(
            {
                "trigger": "state",
                "entity_id": pattern["trigger_entity"],
                "to": pattern["trigger_state"],
            }
        )
        # Don't fight the user: only act if B isn't already in that state.
        config["conditions"].append(
            {"condition": "not", "conditions": [_state_is(target, state)]}
        )
        if pattern.get("period"):
            start, end = PERIOD_BOUNDS[pattern["period"]]
            config["conditions"].append(
                {
                    "condition": "time",
                    "after": f"{start:02d}:00:00",
                    "before": f"{end:02d}:00:00",
                }
            )
    else:
        extra = pattern.get("extra") or {}
        anchor = extra.get("anchor")
        if anchor in ("sunrise", "sunset"):
            offset = int(extra.get("sun_offset_min", 0))
            sign = "-" if offset < 0 else ""
            hours, minutes = divmod(abs(offset), 60)
            config["triggers"].append(
                {
                    "trigger": "sun",
                    "event": anchor,
                    "offset": f"{sign}{hours:02d}:{minutes:02d}:00",
                }
            )
        else:
            config["triggers"].append(
                {"trigger": "time", "at": f"{pattern['time_of_day']}:00"}
            )
    return config


def _state_is(entity_id: str, state: str) -> dict[str, Any]:
    return {"condition": "state", "entity_id": entity_id, "state": state}


def summary(pattern: dict[str, Any], names: dict[str, str]) -> str:
    """One line saying what the automation will do."""
    target = names.get(pattern["target_entity"], pattern["target_entity"])
    service = service_for(pattern["target_entity"], pattern["target_state"]) or ""
    verb = VERBS.get(service.split(".")[-1], f"set to {pattern['target_state']}")
    if service == "climate.set_hvac_mode":
        verb = f"set to {pattern['target_state']}"
    if pattern["kind"] == "sequence":
        trigger = names.get(pattern["trigger_entity"], pattern["trigger_entity"])
        when = f" {PERIOD_WORDS[pattern['period']]}" if pattern.get("period") else ""
        return (
            f"When {trigger} changes to {pattern['trigger_state']}{when}, "
            f"{verb} {target}"
        )
    extra = pattern.get("extra") or {}
    anchor = extra.get("anchor")
    if anchor in ("sunrise", "sunset"):
        offset = int(extra.get("sun_offset_min", 0))
        if abs(offset) < 5:
            when = f"At {anchor}"
        else:
            side = "after" if offset > 0 else "before"
            when = f"{abs(offset)} minutes {side} {anchor}"
    else:
        when = f"Every day at {pattern['time_of_day']}"
    return f"{when}, {verb} {target}"
