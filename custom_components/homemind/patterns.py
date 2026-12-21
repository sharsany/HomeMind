"""Find automation-worthy patterns in a home's event history.

Pure Python (no Home Assistant imports) so it can run in an executor, in
unit tests, and in the dev preview script.

Two kinds of pattern:

* sequence - "when A happens, B follows within N seconds", e.g. bedroom
  motion at night -> bathroom light on. B must be something an automation
  can control (light, switch, lock, ...).
* daily - "B happens around the same time most days", e.g. porch light on
  around 17:45.

Statistics, not AI: the AI engine reviews these candidates in Phase 4.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, tzinfo
import math
from statistics import median

# States that mean "no data", not behaviour.
IGNORED_STATES = frozenset({"unavailable", "unknown", "", "none"})

# Domains an automation can act on.
ACTION_DOMAINS = frozenset(
    {
        "climate",
        "cover",
        "fan",
        "humidifier",
        "input_boolean",
        "light",
        "lock",
        "media_player",
        "siren",
        "switch",
        "vacuum",
        "valve",
        "water_heater",
    }
)

# Parts of the day, by local hour.
PERIODS: dict[str, range] = {
    "night": range(0, 6),
    "morning": range(6, 12),
    "afternoon": range(12, 18),
    "evening": range(18, 24),
}
PERIOD_TEXT = {
    "night": "at night (midnight to 6am)",
    "morning": "in the morning (6am to noon)",
    "afternoon": "in the afternoon (noon to 6pm)",
    "evening": "in the evening (6pm to midnight)",
}


@dataclass(slots=True, frozen=True)
class Event:
    """One state change."""

    ts: float  # unix time
    entity_id: str
    state: str
    origin: str | None = None  # "device", "user", "automation" or None (unknown)


@dataclass(slots=True)
class Settings:
    """Thresholds; defaults suit a typical home."""

    window_s: float = 120.0  # how soon B must follow A
    min_support: int = 5  # times the pattern must have happened
    min_confidence: float = 0.6  # share of A's that are followed by B
    min_lift: float = 3.0  # how much likelier B is after A than at random
    period_gain: float = 0.15  # a part of day must beat the overall rate by this
    daily_window_min: int = 30  # width of the "same time of day" window
    min_days: int = 5  # days of data needed for daily patterns
    daily_confidence: float = 0.7  # share of days the routine must happen
    automated_share: float = 0.8  # skip targets mostly driven by automations
    # A daily routine this regular (robust spread in minutes, measured against
    # the clock, sunrise or sunset) is a schedule somewhere (Node-RED, the
    # device's own app), not people.
    scheduled_spread_min: float = 1.5
    max_patterns: int = 50


# Local sunrise and sunset, as minutes after midnight, for each day.
SunTimes = dict[date, tuple[int, int]]


def _spread(values: list[float]) -> float:
    """Robust spread: median absolute deviation, scaled to match a std. dev.

    A few manual changes inside the window don't hide a schedule.
    """
    if len(values) < 2:
        return 0.0
    mid = median(values)
    return 1.4826 * median(abs(v - mid) for v in values)


def _anchor(hits: list[tuple[date, int]], sun: SunTimes, min_days: int) -> dict:
    """How tightly times-of-day cluster on the clock, sunrise or sunset.

    `hits` are (local day, minute after midnight). Returns spread_min (clock),
    anchor ("clock", "sunrise" or "sunset"), anchor_spread_min, and for sun
    anchors sun_offset_min.
    """
    minutes = [m for _, m in hits]
    extra: dict = {"spread_min": round(_spread(minutes), 1), "anchor": "clock"}
    best = extra["spread_min"]
    for index, anchor in ((0, "sunrise"), (1, "sunset")):
        offsets = [m - sun[d][index] for d, m in hits if d in sun]
        if len(offsets) < min_days:
            continue
        spread = _spread(offsets)
        if spread < 0.7 * extra["spread_min"] and spread < best:
            best = spread
            extra.update(anchor=anchor, sun_offset_min=round(median(offsets)))
    extra["anchor_spread_min"] = round(best, 1)
    return extra


@dataclass(slots=True)
class Pattern:
    """A candidate automation."""

    kind: str  # "sequence" or "daily"
    target_entity: str
    target_state: str
    occurrences: int  # times it happened (sequence) or days it happened (daily)
    opportunities: int  # times A happened (sequence) or days observed (daily)
    confidence: float
    score: float
    trigger_entity: str | None = None
    trigger_state: str | None = None
    lift: float | None = None
    median_delay_s: float | None = None
    period: str | None = None  # sequence: part of day, if it only holds then
    time_of_day: str | None = None  # daily: "HH:MM"
    description: str = ""
    extra: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        """JSON-friendly form."""
        return asdict(self)

    @property
    def key(self) -> str:
        """Stable id, used later to remember accepted/rejected suggestions."""
        if self.kind == "sequence":
            return (
                f"seq:{self.trigger_entity}={self.trigger_state}->"
                f"{self.target_entity}={self.target_state}:{self.period or 'any'}"
            )
        return f"daily:{self.target_entity}={self.target_state}@{self.time_of_day}"


@dataclass(slots=True)
class Result:
    """Everything one analysis found."""

    patterns: list[Pattern]
    events: int
    transitions: int
    days: float
    skipped_automated: int
    skipped_scheduled: int = 0
    # Patterns left out, with extra["skip_reason"]: "automation" or "schedule".
    skipped: list[Pattern] = field(default_factory=list)


def domain(entity_id: str) -> str:
    """'light.kitchen' -> 'light'."""
    return entity_id.split(".", 1)[0]


def transitions(events: Iterable[Event]) -> list[Event]:
    """Keep real changes only: drop repeats and anything to or from 'no data'."""
    previous: dict[str, str] = {}
    out: list[Event] = []
    for ev in sorted(events, key=lambda e: e.ts):
        prev = previous.get(ev.entity_id)
        previous[ev.entity_id] = ev.state
        if ev.state.casefold() in IGNORED_STATES:
            continue
        if prev is None or prev.casefold() in IGNORED_STATES or prev == ev.state:
            continue
        out.append(ev)
    return out


def _period(ts: float, tz: tzinfo) -> str:
    hour = datetime.fromtimestamp(ts, tz).hour
    return next(name for name, hours in PERIODS.items() if hour in hours)


def _automation_shares(changes: list[Event]) -> dict[tuple[str, str], float]:
    """Share of each (entity, state) change that automations caused."""
    known: Counter[tuple[str, str]] = Counter()
    automated: Counter[tuple[str, str]] = Counter()
    for ev in changes:
        if ev.origin is not None:
            key = (ev.entity_id, ev.state)
            known[key] += 1
            if ev.origin == "automation":
                automated[key] += 1
    return {k: automated[k] / n for k, n in known.items() if n}


def find_sequences(
    changes: list[Event],
    tz: tzinfo,
    cfg: Settings,
    device_of: dict[str, str],
    automated: dict[tuple[str, str], float],
    sun: SunTimes | None = None,
) -> tuple[list[Pattern], int]:
    """'A then B within window' patterns. Returns (patterns, skipped_automated)."""
    sun = sun or {}
    if len(changes) < 2:
        return [], 0
    span = max(changes[-1].ts - changes[0].ts, 1.0)

    key_count: Counter[tuple[str, str]] = Counter()
    a_by_period: Counter[tuple[tuple[str, str], str]] = Counter()
    pair_count: Counter[tuple[tuple[str, str], tuple[str, str]]] = Counter()
    pair_by_period: Counter[tuple[tuple[str, str], tuple[str, str], str]] = Counter()
    pair_delays: dict[tuple[tuple[str, str], tuple[str, str]], list[float]] = (
        defaultdict(list)
    )
    pair_when: dict[tuple[tuple[str, str], tuple[str, str]], list] = defaultdict(list)

    n = len(changes)
    for i, a in enumerate(changes):
        a_key = (a.entity_id, a.state)
        key_count[a_key] += 1
        local = datetime.fromtimestamp(a.ts, tz)
        period = _period(a.ts, tz)
        a_by_period[(a_key, period)] += 1
        seen: set[tuple[str, str]] = set()
        j = i + 1
        while j < n and changes[j].ts - a.ts <= cfg.window_s:
            b = changes[j]
            j += 1
            if b.entity_id == a.entity_id or domain(b.entity_id) not in ACTION_DOMAINS:
                continue
            b_key = (b.entity_id, b.state)
            if b_key in seen:
                continue
            seen.add(b_key)
            pair_count[(a_key, b_key)] += 1
            pair_by_period[(a_key, b_key, period)] += 1
            pair_delays[(a_key, b_key)].append(b.ts - a.ts)
            pair_when[(a_key, b_key)].append(
                (local.date(), local.hour * 60 + local.minute)
            )

    patterns: list[Pattern] = []
    skipped = 0
    for (a_key, b_key), support in pair_count.items():
        if support < cfg.min_support:
            continue
        a_dev = device_of.get(a_key[0])
        if a_dev is not None and a_dev == device_of.get(b_key[0]):
            continue  # same device, e.g. a plug's switch and its power reading
        confidence = support / key_count[a_key]
        baseline = min(1.0, key_count[b_key] * cfg.window_s / span)
        lift = confidence / baseline if baseline else math.inf
        if lift < cfg.min_lift:
            continue

        # Does it hold much more strongly at one time of day?
        best: tuple[float, str, int, int] | None = None
        for name in PERIODS:
            p_support = pair_by_period[(a_key, b_key, name)]
            p_total = a_by_period[(a_key, name)]
            if p_support >= cfg.min_support and p_total:
                p_conf = p_support / p_total
                if best is None or p_conf > best[0]:
                    best = (p_conf, name, p_support, p_total)
        period = None
        occ, opp = support, key_count[a_key]
        if best and best[0] >= max(cfg.min_confidence, confidence + cfg.period_gain):
            confidence, period, occ, opp = best
        if confidence < cfg.min_confidence:
            continue
        if automated.get(b_key, 0.0) >= cfg.automated_share:
            skipped += 1
            continue

        patterns.append(
            Pattern(
                kind="sequence",
                trigger_entity=a_key[0],
                trigger_state=a_key[1],
                target_entity=b_key[0],
                target_state=b_key[1],
                occurrences=occ,
                opportunities=opp,
                confidence=round(confidence, 3),
                lift=round(min(lift, 999.0), 1),
                median_delay_s=round(median(pair_delays[(a_key, b_key)]), 1),
                period=period,
                score=round(confidence * math.log1p(occ), 3),
                extra=_anchor(pair_when[(a_key, b_key)], sun, cfg.min_support),
            )
        )
    return patterns, skipped


def find_daily(
    changes: list[Event],
    tz: tzinfo,
    cfg: Settings,
    automated: dict[tuple[str, str], float],
    sun: SunTimes | None = None,
) -> tuple[list[Pattern], int]:
    """'B around the same time most days' patterns."""
    sun = sun or {}
    if not changes:
        return [], 0
    first = datetime.fromtimestamp(changes[0].ts, tz).date()
    last = datetime.fromtimestamp(changes[-1].ts, tz).date()
    days_observed = (last - first).days + 1
    if days_observed < cfg.min_days:
        return [], 0

    # (entity, state) -> day -> minutes of day it happened
    times: dict[tuple[str, str], dict[object, list[int]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for ev in changes:
        if domain(ev.entity_id) not in ACTION_DOMAINS:
            continue
        local = datetime.fromtimestamp(ev.ts, tz)
        times[(ev.entity_id, ev.state)][local.date()].append(
            local.hour * 60 + local.minute
        )

    patterns: list[Pattern] = []
    skipped = 0
    width = cfg.daily_window_min
    for key, by_day in times.items():
        if len(by_day) < cfg.min_days:
            continue
        # Look for the busiest window on the clock, and relative to sunrise
        # and sunset (a habit like "lights on as it gets dark" drifts on the
        # clock as the seasons change). Ties go to the clock.
        best_days, best_hits = 0, []
        for index in (None, 0, 1):
            shifted = {
                day: [m - (sun[day][index] if index is not None else 0) for m in mins]
                for day, mins in by_day.items()
                if index is None or day in sun
            }
            for start in sorted({v for vals in shifted.values() for v in vals}):
                end = start + width
                days = [
                    day
                    for day, vals in shifted.items()
                    if any(start <= v < end for v in vals)
                ]
                if len(days) > best_days:
                    best_days = len(days)
                    best_hits = [
                        (day, m)
                        for day, mins in by_day.items()
                        if day in shifted
                        for m, v in zip(mins, shifted[day], strict=True)
                        if start <= v < end
                    ]
        confidence = best_days / days_observed
        if best_days < cfg.min_days or confidence < cfg.daily_confidence:
            continue
        if automated.get(key, 0.0) >= cfg.automated_share:
            skipped += 1
            continue
        hits = best_hits
        typical = int(median(m for _, m in hits))
        extra = _anchor(hits, sun, cfg.min_days)
        patterns.append(
            Pattern(
                kind="daily",
                target_entity=key[0],
                target_state=key[1],
                occurrences=best_days,
                opportunities=days_observed,
                confidence=round(confidence, 3),
                time_of_day=f"{typical // 60:02d}:{typical % 60:02d}",
                score=round(confidence * math.log1p(best_days), 3),
                extra=extra,
            )
        )
    return patterns, skipped


def describe(p: Pattern, names: dict[str, str]) -> str:
    """Plain-English summary, e.g. for the sensor and the AI prompt."""
    target = names.get(p.target_entity, p.target_entity)
    pct = f"{p.confidence:.0%}"
    if p.kind == "sequence":
        trigger = names.get(p.trigger_entity or "", p.trigger_entity)
        when = f" {PERIOD_TEXT[p.period]}" if p.period else ""
        delay = p.median_delay_s or 0
        if delay < 90:
            delay_text = f"{delay:.0f} seconds"
        else:
            delay_text = f"{delay / 60:.1f} minutes"
        return (
            f"When {trigger} changes to {p.trigger_state}{when}, {target} changes to "
            f"{p.target_state} about {delay_text} later "
            f"({p.occurrences} of {p.opportunities} times, {pct})."
        )
    anchor = p.extra.get("anchor")
    if anchor in ("sunrise", "sunset"):
        offset = p.extra.get("sun_offset_min", 0)
        if abs(offset) < 5:
            when = f"at {anchor}"
        else:
            side = "after" if offset > 0 else "before"
            when = f"about {abs(offset)} minutes {side} {anchor}"
        when += f" (around {p.time_of_day} lately)"
    else:
        when = f"around {p.time_of_day}"
    return (
        f"{target} changes to {p.target_state} {when} "
        f"({p.occurrences} of {p.opportunities} days, {pct})."
    )


def analyze(
    events: Iterable[Event],
    tz: tzinfo,
    names: dict[str, str] | None = None,
    device_of: dict[str, str] | None = None,
    cfg: Settings | None = None,
    automations: dict[str, set[str]] | None = None,
    sun: SunTimes | None = None,
) -> Result:
    """Run every pattern finder and return the best candidates.

    `automations` maps entity ids to the Home Assistant automations that use
    them; patterns those automations already cover are left out.
    """
    cfg = cfg or Settings()
    names = names or {}
    automations = automations or {}
    events = list(events)
    changes = transitions(events)
    automated = _automation_shares(changes)

    seq, skipped_auto = find_sequences(
        changes, tz, cfg, device_of or {}, automated, sun
    )
    daily, skipped_daily = find_daily(changes, tz, cfg, automated, sun)
    skipped_auto += skipped_daily
    skipped_sched = 0

    # Changes that run like clockwork are already scheduled by something.
    scheduled = {
        (p.target_entity, p.target_state)
        for p in daily
        if p.extra.get("anchor_spread_min", math.inf) <= cfg.scheduled_spread_min
    }
    kept: list[Pattern] = []
    skipped: list[Pattern] = []

    def skip(p: Pattern, reason: str) -> None:
        p.extra["skip_reason"] = reason
        skipped.append(p)

    for p in daily:
        if automations.get(p.target_entity):
            skipped_auto += 1
            skip(p, "automation")
        elif (p.target_entity, p.target_state) in scheduled:
            skipped_sched += 1
            skip(p, "schedule")
        else:
            kept.append(p)
    for p in seq:
        trigger = (p.trigger_entity or "", p.trigger_state or "")
        shared = automations.get(trigger[0], set()) & automations.get(
            p.target_entity, set()
        )
        if shared:
            skipped_auto += 1
            skip(p, "automation")
        elif (
            trigger in scheduled and (p.target_entity, p.target_state) in scheduled
        ) or p.extra.get("anchor_spread_min", math.inf) <= cfg.scheduled_spread_min:
            skipped_sched += 1  # schedules that happen to fire together
            skip(p, "schedule")
        else:
            kept.append(p)

    patterns = sorted(kept, key=lambda p: p.score, reverse=True)
    patterns = patterns[: cfg.max_patterns]
    for p in patterns + skipped:
        p.description = describe(p, names)

    days = (changes[-1].ts - changes[0].ts) / 86400 if len(changes) > 1 else 0.0
    return Result(
        patterns=patterns,
        events=len(events),
        transitions=len(changes),
        days=round(days, 1),
        skipped_automated=skipped_auto,
        skipped_scheduled=skipped_sched,
        skipped=skipped,
    )
