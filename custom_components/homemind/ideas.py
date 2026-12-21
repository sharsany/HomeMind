"""Ask the AI for automation ideas from a summary of how the home behaves.

The statistical finder (patterns.py) only passes on strong, unhandled
patterns. This module gives the AI the wider picture on every analysis:

* a per-device activity summary (how often each changes, at what hours,
  and whether people, the device or automations cause it);
* what is already automated or scheduled;
* weaker "A then B" links that didn't make the cut.

The AI proposes ideas in a fixed JSON shape. Each idea is checked: devices
must exist and be controllable, and HomeMind measures how often the idea
would have matched the recorded data, so the user sees real evidence next
to the AI's reasoning. Pure Python, no Home Assistant imports.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from datetime import datetime, tzinfo
import json
import re
import statistics
from typing import Any

from . import automation_builder as ab
from .ai_client import AIBadResponse, AIClient, ChatResult
from .derived import ACTIVE_STATES
from .patterns import (
    ACTION_DOMAINS,
    PERIODS,
    Event,
    Pattern,
    Settings,
    SunTimes,
    domain,
    find_sequences,
    transitions,
)

MAX_ENTITIES_IN_DIGEST = 150
# Reasoning models sometimes think until the tokens run out. Engines that can
# switch thinking off get a smaller budget and a second try without it.
# Analysis runs in the background, so long thinking is fine.
MAX_TOKENS = 32000
MAX_TOKENS_LOCAL = 64000
MAX_TOKENS_NO_THINKING = 10000
TOKENS_PER_EXTRA_IDEA = 600  # beyond the first 10
SAME_TIME_MIN = 60
CONTRADICTED_AFTER = 20
_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)

_IDEAS_PROMPT = """You are HomeMind, an assistant that studies how a \
smart home is used and proposes automations and new sensors that would help \
the homeowner.

You get a summary of the home: each device with how often it changes, at \
which hours, how often at night, how long it usually stays on or open, and \
who usually causes the change; what already runs on a schedule or \
automation; weaker links between devices; and what was already suggested.

Propose at most <COUNT> ideas in total, best first in each list:

1. Automations that are NOT already handled. Good ideas use \
devices that people switch by hand, link sensors (motion, doors, presence) \
to lights or switches in the same or a nearby area, or improve an existing \
schedule (for example following sunset instead of a fixed time).

2. New sensors that combine existing devices into \
something useful the homeowner can watch or use in their own automations \
(for example to get a phone notification). Each sensor uses one of these \
rules:
 - activity_cluster: on when at least min_count of the listed sensors \
become active within window_min minutes of each other, optionally only \
between start_hour and end_hour (e.g. "Abnormal activity": two or more \
motion or door sensors active together at night, when the data shows the \
house is normally quiet).
 - any_on: on while any listed entity is on, open or active \
(e.g. "Someone downstairs").
 - all_off: on while none of them is (e.g. "All outdoor lights off").
 - on_too_long: on when a listed entity has been in `state` for more than \
`minutes` (e.g. "Garage door left open", using how long it is usually open).

Avoid anything unsafe (unlocking doors, opening garage doors, heaters, \
sirens) and devices whose names suggest settings or diagnostics. Only use \
entity ids from the summary. Base every idea on the numbers in the summary \
and quote them. Fewer good ideas are better than many weak ones; return \
empty lists if nothing is worth suggesting.

Reply with JSON only:
{"automations": [
  {"kind": "sequence" or "daily",
   "trigger_entity": "entity id (sequence only)",
   "trigger_state": "state that starts it (sequence only)",
   "target_entity": "entity id to control",
   "target_state": "state to put it in, e.g. on or off",
   "period": "night, morning, afternoon, evening, or null (sequence only)",
   "time": "HH:MM for a fixed daily time, or null (daily only)",
   "sun": "sunrise, sunset, or null (daily only)",
   "sun_offset_min": minutes after (positive) or before (negative) the sun \
event, or null,
   "title": "short name, at most 60 characters",
   "explanation": "one or two plain sentences: what it would do",
   "why": "two or three sentences: why the homeowner should consider it, \
the effort, energy or worry it saves",
   "data": "the specific numbers from the summary that support it, e.g. \
changes per day, busiest hours, who causes the change, related devices",
   "concerns": "anything to know before accepting, or an empty string"}
 ],
 "sensors": [
  {"kind": "activity_cluster, any_on, all_off or on_too_long",
   "name": "entity name, e.g. Abnormal activity (at most 40 characters)",
   "entities": ["entity ids"],
   "min_count": number (activity_cluster),
   "window_min": minutes (activity_cluster),
   "start_hour": 0-23 or null (activity_cluster),
   "end_hour": 0-23 or null (activity_cluster),
   "state": "state to watch (on_too_long), e.g. on or open",
   "minutes": minutes (on_too_long),
   "device_class": "problem, safety, occupancy, presence, motion, opening, \
running, power, light, or null",
   "title": "short name, at most 60 characters",
   "explanation": "one or two plain sentences: what the sensor tells you",
   "why": "two or three sentences: why it is useful and how the homeowner \
could use it, e.g. a notification automation",
   "data": "the specific numbers from the summary that support it",
   "concerns": "false alarms or limits, or an empty string"}
 ]}"""


def ideas_prompt(count: int) -> str:
    """The instructions, asking for at most `count` ideas."""
    return _IDEAS_PROMPT.replace("<COUNT>", str(count))


@dataclass(slots=True)
class EntityInfo:
    """What the digest knows about an entity."""

    name: str
    area: str | None
    device: str
    device_class: str | None = None
    # False for lights/switches that are settings (status LEDs, "Enable"
    # toggles) rather than the device's main feature.
    primary: bool = True


def _hours_text(hours: Counter[int]) -> str:
    if not hours:
        return "-"
    top = [h for h, _ in hours.most_common(3)]
    return ", ".join(f"{h:02d}h" for h in sorted(top))


def _span(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f}s"
    if seconds < 5400:
        return f"{seconds / 60:.0f}m"
    return f"{seconds / 3600:.1f}h"


def _on_time(durations: list[float]) -> str:
    if not durations:
        return "-"
    return f"{_span(statistics.median(durations))}, {_span(max(durations))}"


def usable(entities: dict[str, EntityInfo]) -> dict[str, EntityInfo]:
    """Leave out lights/switches that are device settings, not features."""
    return {
        eid: info
        for eid, info in entities.items()
        if info.primary or domain(eid) not in ("light", "switch")
    }


def build_digest(
    events: list[Event],
    tz: tzinfo,
    entities: dict[str, EntityInfo],
    skipped: list[Pattern],
    weaker: list[Pattern],
    automations: dict[str, set[str]],
    earlier: list[str] | None = None,
) -> str:
    """A compact text summary of the home for the AI (a few KB)."""
    changes = transitions(events)
    if len(changes) < 2:
        return ""
    days = max((changes[-1].ts - changes[0].ts) / 86400, 1.0)

    count: Counter[str] = Counter()
    night: Counter[str] = Counter()
    hours: dict[str, Counter[int]] = defaultdict(Counter)
    origins: dict[str, Counter[str]] = defaultdict(Counter)
    active_since: dict[str, float] = {}
    durations: dict[str, list[float]] = defaultdict(list)
    for ev in changes:
        count[ev.entity_id] += 1
        hour = datetime.fromtimestamp(ev.ts, tz).hour
        hours[ev.entity_id][hour] += 1
        if hour < 5:
            night[ev.entity_id] += 1
        origins[ev.entity_id][ev.origin or "unknown"] += 1
        if ev.state in ACTIVE_STATES:
            active_since.setdefault(ev.entity_id, ev.ts)
        elif ev.entity_id in active_since:
            durations[ev.entity_id].append(ev.ts - active_since.pop(ev.entity_id))

    entities = usable(entities)
    lines = [f"Home data: {days:.0f} days, {len(changes)} state changes.", ""]
    lines.append(
        "Devices (entity id | name | area | changes per day | busiest hours | "
        "changes per night 00-05h | on/open time typical, longest | "
        "caused by). In 'caused by', device means the device itself or its "
        "physical button, user means someone using the Home Assistant app, "
        "automation means a Home Assistant automation, and unknown means older "
        "history where the cause wasn't recorded (it may be people, schedules "
        "or automations outside Home Assistant)."
    )
    active = sorted(entities, key=lambda e: (entities[e].area or "~", e))
    shown = 0
    for eid in active:
        if shown >= MAX_ENTITIES_IN_DIGEST:
            break
        if count[eid] == 0 and domain(eid) not in ACTION_DOMAINS:
            continue  # silent sensors add nothing
        info = entities[eid]
        cls = f" ({info.device_class})" if info.device_class else ""
        total = sum(origins[eid].values()) or 1
        cause = ", ".join(
            f"{k} {v * 100 // total}%" for k, v in origins[eid].most_common(3)
        )
        lines.append(
            f"- {eid}{cls} | {info.name} | {info.area or 'no area'} | "
            f"{count[eid] / days:.1f} | {_hours_text(hours[eid])} | "
            f"{night[eid] / days:.1f} | {_on_time(durations[eid])} | {cause or '-'}"
        )
        shown += 1

    handled = [p for p in skipped if p.description]
    if handled or automations:
        lines += ["", "Already handled (do not suggest again):"]
        for p in handled[:30]:
            reason = (
                "existing automation"
                if p.extra.get("skip_reason") == "automation"
                else "runs on a precise schedule elsewhere"
            )
            lines.append(f"- {p.description} [{reason}]")
        for eid, autos in sorted(automations.items())[:30]:
            lines.append(f"- {eid} is used by {', '.join(sorted(autos))}")

    if weaker:
        lines += ["", "Weaker links between devices (not strong enough alone):"]
        lines += [f"- {p.description}" for p in weaker[:20]]
    if earlier:
        lines += [
            "",
            "Already suggested to the homeowner. Do not repeat these, also not "
            "with a slightly different time or threshold; look at other devices "
            "or other uses instead:",
        ]
        lines += [f"- {text}" for text in earlier[-200:]]
    return "\n".join(lines)


def find_weaker_links(
    events: list[Event],
    tz: tzinfo,
    device_of: dict[str, str],
    sun: SunTimes | None,
    exclude: set[str],
    names: dict[str, str],
) -> list[Pattern]:
    """'A then B' links with relaxed thresholds, for the AI's context."""
    from .patterns import describe

    cfg = Settings(min_support=3, min_confidence=0.25, min_lift=2.0)
    found, _ = find_sequences(transitions(events), tz, cfg, device_of, {}, sun)
    weaker = [p for p in found if p.key not in exclude]
    for p in weaker:
        p.description = describe(p, names)
    return sorted(weaker, key=lambda p: p.score, reverse=True)


# ---------------------------------------------------------------- replies


class IdeasError(Exception):
    """The AI's reply couldn't be used."""


def parse_ideas(text: str) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The automation ideas and sensor ideas from the AI's reply."""
    match = _JSON_RE.search(text)
    if not match:
        raise IdeasError(f"no JSON in reply: {text[:200]}")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as err:
        raise IdeasError(f"invalid JSON: {err}") from err
    if not isinstance(data, dict):
        raise IdeasError("reply isn't a JSON object")
    automations = data.get("automations", data.get("ideas"))
    sensors = data.get("sensors")
    if not isinstance(automations, list) and not isinstance(sensors, list):
        raise IdeasError("reply has no 'automations' or 'sensors' list")
    if not isinstance(automations, list):
        automations = []
    if not isinstance(sensors, list):
        sensors = []
    return (
        [i for i in automations if isinstance(i, dict)],
        [i for i in sensors if isinstance(i, dict)],
    )


async def async_ask(
    client: AIClient, digest: str, can_skip_thinking: bool, count: int = 10
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], ChatResult]:
    """Ask for ideas. Returns (automation ideas, sensor ideas, reply)."""
    messages = [
        {"role": "system", "content": ideas_prompt(count)},
        {"role": "user", "content": digest},
    ]
    extra = TOKENS_PER_EXTRA_IDEA * max(0, count - 10)
    try:
        reply = await client.async_chat(
            messages,
            max_tokens=extra + (MAX_TOKENS_LOCAL if can_skip_thinking else MAX_TOKENS),
            temperature=0.3,
        )
        return (*parse_ideas(reply.text), reply)
    except (AIBadResponse, IdeasError):
        if not can_skip_thinking:
            raise
    reply = await client.async_chat(
        messages,
        max_tokens=MAX_TOKENS_NO_THINKING + extra,
        temperature=0.3,
        thinking=False,
    )
    return (*parse_ideas(reply.text), reply)


def _minutes(time_of_day: str) -> int:
    hours, minutes = time_of_day.split(":")[:2]
    return int(hours) * 60 + int(minutes)


def similar(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """Whether two automation patterns are the same idea, give or take."""
    same = ("kind", "target_entity", "target_state", "trigger_entity", "trigger_state")
    if any(a.get(k) != b.get(k) for k in same):
        return False
    if a["kind"] == "sequence":
        periods = (a.get("period"), b.get("period"))
        return None in periods or periods[0] == periods[1]
    extra_a, extra_b = a.get("extra") or {}, b.get("extra") or {}
    anchor = extra_a.get("anchor") or "clock"
    if anchor != (extra_b.get("anchor") or "clock"):
        return False
    if anchor != "clock":
        gap = abs(
            int(extra_a.get("sun_offset_min") or 0)
            - int(extra_b.get("sun_offset_min") or 0)
        )
    elif a.get("time_of_day") and b.get("time_of_day"):
        gap = abs(_minutes(a["time_of_day"]) - _minutes(b["time_of_day"]))
        gap = min(gap, 1440 - gap)  # 23:50 and 00:10 are close
    else:
        return False
    return gap <= SAME_TIME_MIN


def contradicted(pattern: dict[str, Any], matched: int, total: int) -> bool:
    """The trigger happened often and the target never followed."""
    return (
        pattern["kind"] == "sequence" and matched == 0 and total >= CONTRADICTED_AFTER
    )


def _text(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text and text.casefold() not in ("null", "none") else None


def to_pattern(
    idea: dict[str, Any], entities: dict[str, EntityInfo]
) -> dict[str, Any] | None:
    """Check an idea and turn it into a pattern dict, or None if unusable."""
    known = set(usable(entities))
    kind = _text(idea.get("kind"))
    target = _text(idea.get("target_entity"))
    state = _text(idea.get("target_state"))
    if kind not in ("sequence", "daily") or not target or not state:
        return None
    if target not in known or ab.service_for(target, state) is None:
        return None
    pattern: dict[str, Any] = {
        "kind": kind,
        "target_entity": target,
        "target_state": state,
        "trigger_entity": None,
        "trigger_state": None,
        "period": None,
        "time_of_day": None,
        "extra": {"source": "ai"},
    }
    if kind == "sequence":
        trigger = _text(idea.get("trigger_entity"))
        trigger_state = _text(idea.get("trigger_state"))
        if not trigger or trigger not in known or not trigger_state:
            return None
        if trigger == target:
            return None
        period = _text(idea.get("period"))
        pattern.update(
            trigger_entity=trigger,
            trigger_state=trigger_state,
            period=period if period in PERIODS else None,
        )
        key = f"idea:{trigger}={trigger_state}->{target}={state}:{pattern['period']}"
    else:
        sun = _text(idea.get("sun"))
        if sun in ("sunrise", "sunset"):
            try:
                offset = int(idea.get("sun_offset_min") or 0)
            except (TypeError, ValueError):
                offset = 0
            pattern["extra"].update(anchor=sun, sun_offset_min=offset)
            key = f"idea:daily:{target}={state}@{sun}{offset:+d}"
        else:
            time = _text(idea.get("time"))
            if not time or not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", time):
                return None
            pattern["time_of_day"] = time
            pattern["extra"]["anchor"] = "clock"
            key = f"idea:daily:{target}={state}@{time}"
    pattern["key"] = key
    return pattern


def measure(
    pattern: dict[str, Any],
    events: list[Event],
    tz: tzinfo,
    sun: SunTimes | None,
    window_s: float = 120,
    tolerance_min: int = 20,
) -> tuple[int, int, str]:
    """How often the recorded data matches an idea.

    Returns (matches, opportunities, plain-English evidence).
    """
    changes = transitions(events)
    sun = sun or {}
    target = (pattern["target_entity"], pattern["target_state"])
    if pattern["kind"] == "sequence":
        trigger = (pattern["trigger_entity"], pattern["trigger_state"])
        hours = PERIODS.get(pattern.get("period") or "", range(24))
        starts = [
            e
            for e in changes
            if (e.entity_id, e.state) == trigger
            and datetime.fromtimestamp(e.ts, tz).hour in hours
        ]
        target_times = [e.ts for e in changes if (e.entity_id, e.state) == target]
        matched = sum(
            1 for a in starts if any(0 < t - a.ts <= window_s for t in target_times)
        )
        return (
            matched,
            len(starts),
            f"In the recorded data, this happened {len(starts)} times, and the "
            f"target followed within 2 minutes {matched} of those times.",
        )

    days: dict[Any, list[int]] = defaultdict(list)
    for e in changes:
        if (e.entity_id, e.state) == target:
            local = datetime.fromtimestamp(e.ts, tz)
            days[local.date()].append(local.hour * 60 + local.minute)
    if not changes:
        return 0, 0, "There is no recorded data yet."
    first = datetime.fromtimestamp(changes[0].ts, tz).date()
    last = datetime.fromtimestamp(changes[-1].ts, tz).date()
    total = (last - first).days + 1
    extra = pattern.get("extra") or {}
    matched = 0
    for day, minutes in days.items():
        if extra.get("anchor") in ("sunrise", "sunset"):
            if day not in sun:
                continue
            ref = sun[day][0 if extra["anchor"] == "sunrise" else 1]
            ref += int(extra.get("sun_offset_min") or 0)
        else:
            hh, mm = pattern["time_of_day"].split(":")
            ref = int(hh) * 60 + int(mm)
        if any(abs(m - ref) <= tolerance_min for m in minutes):
            matched += 1
    return (
        matched,
        total,
        f"In the recorded data, the target already changed to "
        f"{pattern['target_state']} within {tolerance_min} minutes of that time "
        f"on {matched} of {total} days.",
    )
