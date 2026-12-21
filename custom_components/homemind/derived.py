"""New sensors HomeMind can create from the AI's ideas.

The AI picks one of a few fixed rule types and fills in the devices and
numbers; HomeMind never runs code the AI wrote. Every rule can be replayed
over the recorded history, so the user sees how often the new sensor would
have turned on before creating it.

Rule types:

* activity_cluster: on when at least N of the listed sensors become active
  within a few minutes of each other, optionally only between certain hours
  (e.g. "Abnormal activity": 2+ motion sensors at 2am).
* any_on: on while any of the listed entities is on, open, playing, ...
* all_off: on while none of them is (e.g. "All downstairs lights off").
* on_too_long: on when one of them has been in a state for over N minutes
  (e.g. "Garage door left open").

Pure Python, no Home Assistant imports.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, tzinfo
import re
import statistics
from typing import Any

from .patterns import IGNORED_STATES, Event

KINDS = ("activity_cluster", "any_on", "all_off", "on_too_long")
ACTIVE_STATES = frozenset(
    {"on", "open", "opening", "playing", "home", "detected", "unlocked"}
)
DEVICE_CLASSES = frozenset(
    {
        "problem",
        "safety",
        "occupancy",
        "presence",
        "motion",
        "opening",
        "door",
        "garage_door",
        "running",
        "power",
        "light",
    }
)
MAX_ENTITIES = 20
# Binary sensors report on/off; the AI often writes what they mean instead.
BINARY_WORDS = {
    **dict.fromkeys(
        ("open", "opened", "detected", "active", "occupied", "true", "wet"), "on"
    ),
    **dict.fromkeys(("closed", "clear", "inactive", "false", "dry"), "off"),
}


def in_hours(hour: int, start: int | None, end: int | None) -> bool:
    """Whether an hour falls in [start, end), wrapping past midnight."""
    if start is None or end is None or start == end:
        return True
    if start < end:
        return start <= hour < end
    return hour >= start or hour < end


@dataclass(slots=True)
class Spec:
    """A rule for a new binary sensor."""

    kind: str
    name: str
    entities: list[str]
    min_count: int = 2
    window_min: int = 10
    start_hour: int | None = None
    end_hour: int | None = None
    state: str = "on"
    minutes: int = 15
    device_class: str | None = None

    @property
    def key(self) -> str:
        """Stable id: the same rule always gets the same key."""
        parts = [self.kind, ",".join(sorted(self.entities))]
        if self.kind == "activity_cluster":
            parts.append(
                f"{self.min_count}/{self.window_min}m/{self.start_hour}-{self.end_hour}"
            )
        elif self.kind == "on_too_long":
            parts.append(f"{self.state}>{self.minutes}m")
        return "sensor:" + ":".join(parts)

    def as_dict(self) -> dict[str, Any]:
        """For storage."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Spec:
        """From storage."""
        return cls(**{k: data[k] for k in cls.__dataclass_fields__ if k in data})


@dataclass(slots=True)
class Evaluator:
    """Tracks the listed entities and says whether the sensor is on."""

    spec: Spec
    tz: tzinfo
    states: dict[str, str] = field(default_factory=dict)
    since: dict[str, float] = field(default_factory=dict)
    activity: dict[str, float] = field(default_factory=dict)

    def seed(self, entity: str, state: str, since: float) -> None:
        """Current state at startup (not counted as new activity)."""
        if entity in self.spec.entities:
            self.states[entity] = state
            self.since[entity] = since

    def update(self, entity: str, state: str, ts: float) -> None:
        """A state change."""
        if entity not in self.spec.entities:
            return
        prev = self.states.get(entity)
        if state == prev:
            return
        self.states[entity] = state
        self.since[entity] = ts
        if prev is not None and state in ACTIVE_STATES and prev not in ACTIVE_STATES:
            self.activity[entity] = ts

    def value(self, ts: float) -> bool:
        """Whether the sensor is on at `ts`."""
        spec = self.spec
        if spec.kind == "any_on":
            return any(s in ACTIVE_STATES for s in self.states.values())
        if spec.kind == "all_off":
            return bool(self.states) and not any(
                s in ACTIVE_STATES for s in self.states.values()
            )
        if spec.kind == "on_too_long":
            return any(
                state == spec.state and ts - self.since[e] >= spec.minutes * 60
                for e, state in self.states.items()
            )
        hour = datetime.fromtimestamp(ts, self.tz).hour
        if not in_hours(hour, spec.start_hour, spec.end_hour):
            return False
        window = spec.window_min * 60
        recent = sum(1 for t in self.activity.values() if 0 <= ts - t < window)
        return recent >= spec.min_count

    def next_check(self, ts: float) -> float | None:
        """When the value may change without a new state change, if ever."""
        spec = self.spec
        times: list[float] = []
        if spec.kind == "on_too_long":
            times = [
                self.since[e] + spec.minutes * 60
                for e, state in self.states.items()
                if state == spec.state
            ]
        elif spec.kind == "activity_cluster":
            times = [t + spec.window_min * 60 for t in self.activity.values()]
            if spec.start_hour is not None and self.value(ts):
                local = datetime.fromtimestamp(ts, self.tz)
                top = local.replace(minute=0, second=0, microsecond=0)
                times.append((top + timedelta(hours=1)).timestamp())
        later = [t for t in times if t > ts + 1e-6]
        return min(later) if later else None


def simulate(spec: Spec, events: list[Event], tz: tzinfo) -> list[tuple[float, float]]:
    """Replay the history: the (start, end) times the sensor would be on."""
    wanted = set(spec.entities)
    ev = Evaluator(spec, tz)
    last: dict[str, str] = {}
    changes: list[Event] = []
    for e in sorted(events, key=lambda e: e.ts):
        if e.entity_id not in wanted or e.state.casefold() in IGNORED_STATES:
            continue
        if last.get(e.entity_id) != e.state:
            last[e.entity_id] = e.state
            changes.append(e)  # the first one per entity only seeds the state
    out: list[tuple[float, float]] = []
    on_since: float | None = None
    now: float | None = None

    def step(t: float) -> None:
        nonlocal on_since
        value = ev.value(t)
        if value and on_since is None:
            on_since = t
        elif not value and on_since is not None:
            out.append((on_since, t))
            on_since = None

    for e in changes:
        if now is not None:
            while (n := ev.next_check(now)) is not None and n < e.ts:
                step(n)
                now = n
        if e.entity_id in ev.states:
            ev.update(e.entity_id, e.state, e.ts)
        else:
            ev.seed(e.entity_id, e.state, e.ts)
        now = e.ts
        step(now)
    if now is not None:
        end = now + 86400
        while (n := ev.next_check(now)) is not None and n < end:
            step(n)
            now = n
        if on_since is not None:
            out.append((on_since, now))
    return out


def _duration(seconds: float) -> str:
    minutes = round(seconds / 60)
    if minutes < 2:
        return "about a minute"
    if minutes < 120:
        return f"about {minutes} minutes"
    return f"about {minutes / 60:.1f} hours"


def evidence(spec: Spec, events: list[Event], tz: tzinfo) -> tuple[int, str]:
    """How the sensor would have behaved: (times on, plain-English text)."""
    if not events:
        return 0, "There is no recorded data yet."
    span = max(e.ts for e in events) - min(e.ts for e in events)
    days = max(round(span / 86400), 1)
    intervals = simulate(spec, events, tz)
    if not intervals:
        return 0, (
            f"Replayed over the last {days} days of your data, this sensor would "
            "never have turned on. It would only react to something new."
        )
    starts = [datetime.fromtimestamp(s, tz) for s, _ in intervals]
    on_days = len({s.date() for s in starts})
    typical = statistics.median(e - s for s, e in intervals)
    share = sum(e - s for s, e in intervals) / max(span, 1)
    recent = ", ".join(f"{s:%b %d at %H:%M}" for s in starts[-3:][::-1])
    text = (
        f"Replayed over the last {days} days of your data, this sensor would "
        f"have turned on {len(intervals)} times, on {on_days} different days "
        f"(most recently {recent}). It would usually stay on for "
        f"{_duration(typical)}"
    )
    if share >= 0.05:
        text += f", and be on {share:.0%} of the time"
    return len(intervals), text + "."


def _hour(value: Any) -> int | None:
    try:
        hour = int(value)
    except (TypeError, ValueError):
        return None
    return hour if 0 <= hour <= 23 else None


def _int(value: Any, default: int, low: int, high: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(low, min(high, number))


def to_spec(idea: dict[str, Any], known: set[str]) -> Spec | None:
    """Check a sensor idea from the AI and turn it into a Spec, or None."""
    kind = str(idea.get("kind") or "").strip()
    if kind not in KINDS:
        return None
    raw = idea.get("entities") or []
    if isinstance(raw, str):
        raw = [raw]
    entities = list(dict.fromkeys(str(e).strip() for e in raw if str(e).strip()))
    if not entities or len(entities) > MAX_ENTITIES:
        return None
    if any(e not in known for e in entities):
        return None
    name = re.sub(r"[^\w\s\-]", "", str(idea.get("name") or "")).replace("_", " ")
    name = " ".join(name.split())[:40]
    if len(name) < 3:
        return None
    device_class = str(idea.get("device_class") or "").strip().lower()
    spec = Spec(
        kind=kind,
        name=name[0].upper() + name[1:],
        entities=entities,
        device_class=device_class if device_class in DEVICE_CLASSES else None,
    )
    if kind == "activity_cluster":
        if len(entities) < 2:
            return None
        spec.min_count = _int(idea.get("min_count"), 2, 2, len(entities))
        spec.window_min = _int(idea.get("window_min"), 10, 1, 120)
        spec.start_hour = _hour(idea.get("start_hour"))
        spec.end_hour = _hour(idea.get("end_hour"))
        if spec.start_hour is None or spec.end_hour is None:
            spec.start_hour = spec.end_hour = None
    elif kind == "on_too_long":
        state = str(idea.get("state") or "on").strip()
        if not state or state.casefold() in ("null", "none"):
            return None
        if all(e.startswith("binary_sensor.") for e in entities):
            state = BINARY_WORDS.get(state.casefold(), state)
        spec.state = state
        spec.minutes = _int(idea.get("minutes"), 15, 1, 1440)
    return spec


def similar(a: Spec, b: Spec) -> bool:
    """Same rule type over the same entities; only the numbers may differ."""
    return (
        a.kind == b.kind
        and set(a.entities) == set(b.entities)
        and (a.kind != "on_too_long" or a.state == b.state)
    )


def describe(spec: Spec, names: dict[str, str]) -> str:
    """The rule in plain English."""
    labels = [names.get(e, e) for e in spec.entities]
    listed = (
        ", ".join(labels[:-1]) + f" or {labels[-1]}" if len(labels) > 1 else labels[0]
    )
    if spec.kind == "any_on":
        return f"On while {listed} is on, open or active"
    if spec.kind == "all_off":
        everything = ", ".join(labels)
        return f"On while all of these are off or closed: {everything}"
    if spec.kind == "on_too_long":
        return (
            f"On when {listed} has been {spec.state} for more than "
            f"{spec.minutes} minutes"
        )
    text = (
        f"On when at least {spec.min_count} of these detect activity within "
        f"{spec.window_min} minutes of each other: {', '.join(labels)}"
    )
    if spec.start_hour is not None:
        text += f" (only between {spec.start_hour:02d}:00 and {spec.end_hour:02d}:00)"
    return text
