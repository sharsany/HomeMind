"""Tests for the pattern finder (pure Python)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import random

from custom_components.homemind.patterns import (
    Event,
    Settings,
    analyze,
    transitions,
)

TZ = UTC
START = datetime(2026, 11, 1, tzinfo=TZ)


def _ts(day: int, hh: int, mm: int, ss: int = 0) -> float:
    return (START + timedelta(days=day, hours=hh, minutes=mm, seconds=ss)).timestamp()


def _pulse(events: list, entity: str, ts: float, length: float = 30, **kw) -> None:
    """entity goes on at ts and off `length` seconds later."""
    events.append(Event(ts, entity, "on", **kw))
    events.append(Event(ts + length, entity, "off", **kw))


def _home(days: int = 20, origin: str | None = None) -> list[Event]:
    """Bedroom motion after midnight -> bathroom light 15s later (most nights),
    plus daytime motion with no light, plus random kitchen noise."""
    rng = random.Random(42)
    ev: list[Event] = [
        Event(_ts(0, 0, 0), "binary_sensor.bedroom_motion", "off"),
        Event(_ts(0, 0, 0), "light.bathroom", "off"),
        Event(_ts(0, 0, 0), "switch.kitchen", "off"),
        Event(_ts(0, 0, 0), "light.porch", "off"),
    ]
    for d in range(days):
        night = _ts(d, 1, rng.randint(0, 50))
        _pulse(ev, "binary_sensor.bedroom_motion", night)
        if d % 10 != 9:  # 90% of nights
            _pulse(ev, "light.bathroom", night + 15, 240, origin=origin)
        for hh in (9, 13, 16):  # daytime motion, no light
            _pulse(ev, "binary_sensor.bedroom_motion", _ts(d, hh, rng.randint(0, 59)))
        _pulse(ev, "switch.kitchen", _ts(d, rng.randint(7, 21), rng.randint(0, 59)))
        # Someone turns the porch light on between 17:30 and 17:58 most days.
        _pulse(ev, "light.porch", _ts(d, 17, 30 + rng.randint(0, 28)), 3600)
    return ev


def test_transitions_drop_repeats_and_unavailable() -> None:
    ev = [
        Event(1, "light.a", "off"),
        Event(2, "light.a", "on"),
        Event(3, "light.a", "on"),  # repeat
        Event(4, "light.a", "unavailable"),
        Event(5, "light.a", "on"),  # back from unavailable: not a real change
        Event(6, "light.a", "off"),
    ]
    assert [(e.ts, e.state) for e in transitions(ev)] == [(2, "on"), (6, "off")]


def test_finds_night_motion_to_bathroom_light() -> None:
    result = analyze(_home(), TZ, names={"light.bathroom": "Bathroom light"})
    seq = [
        p
        for p in result.patterns
        if p.kind == "sequence"
        and p.trigger_entity == "binary_sensor.bedroom_motion"
        and p.trigger_state == "on"
        and p.target_entity == "light.bathroom"
        and p.target_state == "on"
    ]
    assert len(seq) == 1
    p = seq[0]
    # Overall only 25% of motion is followed by the light; at night it's 90%.
    assert p.period == "night"
    assert p.occurrences == 18 and p.opportunities == 20
    assert p.median_delay_s == 15
    assert "Bathroom light" in p.description
    assert "at night" in p.description


def test_finds_daily_porch_light() -> None:
    result = analyze(_home(), TZ)
    daily = [
        p
        for p in result.patterns
        if p.kind == "daily"
        and p.target_entity == "light.porch"
        and p.target_state == "on"
    ]
    assert len(daily) == 1
    assert daily[0].occurrences >= 18
    assert daily[0].time_of_day.startswith("17:")


def test_random_noise_is_not_a_pattern() -> None:
    result = analyze(_home(), TZ)
    assert not any(
        p.target_entity == "switch.kitchen" or p.trigger_entity == "switch.kitchen"
        for p in result.patterns
    )


def test_already_automated_targets_are_skipped() -> None:
    result = analyze(_home(origin="automation"), TZ)
    assert not any(p.target_entity == "light.bathroom" for p in result.patterns)
    assert result.skipped_automated >= 1


def test_same_device_pairs_are_ignored() -> None:
    device_of = {"binary_sensor.bedroom_motion": "dev1", "light.bathroom": "dev1"}
    result = analyze(_home(), TZ, device_of=device_of)
    assert not any(
        p.kind == "sequence" and p.target_entity == "light.bathroom"
        for p in result.patterns
    )


def test_too_little_data() -> None:
    result = analyze(_home(days=3), TZ, cfg=Settings())
    assert not any(p.kind == "daily" for p in result.patterns)
    assert analyze([], TZ).patterns == []


def _scheduled_home(days: int = 20) -> list[Event]:
    """A porch light on a clock schedule (19:00, a minute or so late) and a
    coach light 25 minutes after sunset; a few manual presses mixed in."""
    rng = random.Random(7)
    ev = [Event(_ts(0, 0, 0), "light.porch", "off")]
    ev.append(Event(_ts(0, 0, 0), "light.coach", "off"))
    for d in range(days):
        _pulse(ev, "light.porch", _ts(d, 19, rng.randint(0, 1)), 3600)
        if d % 7 == 3:  # someone flips it by hand once a week
            _pulse(ev, "light.porch", _ts(d, 19, 20), 60)
        sunset = 16 * 60 + 40 + d  # sunset drifts a minute later each day
        on = sunset + 25
        _pulse(ev, "light.coach", _ts(d, on // 60, on % 60), 3600)
    return ev


def test_clock_and_sunset_schedules_are_recognised() -> None:
    sun = {
        (START + timedelta(days=d)).date(): (7 * 60, 16 * 60 + 40 + d)
        for d in range(21)
    }
    result = analyze(_scheduled_home(), TZ, sun=sun)
    assert result.patterns == []
    assert result.skipped_scheduled >= 2

    # Without sun times the coach light drifts too much to look scheduled,
    # and is reported as a routine instead.
    result = analyze(_scheduled_home(), TZ)
    assert {
        p.target_entity
        for p in result.patterns
        if p.kind == "daily" and p.target_state == "on"
    } == {"light.coach"}


def test_sunset_wording() -> None:
    # Spring: sunset moves ~2.5 minutes a day, 50 minutes over the period.
    sun = {
        (START + timedelta(days=d)).date(): (7 * 60, 18 * 60 + d * 5 // 2)
        for d in range(21)
    }
    rng = random.Random(3)
    ev = [Event(_ts(0, 0, 0), "light.hall", "off")]
    for d in range(20):
        # People turning a light on ~20 minutes after sunset, give or take.
        on = sun[(START + timedelta(days=d)).date()][1] + 20 + rng.randint(-6, 6)
        _pulse(ev, "light.hall", _ts(d, on // 60, on % 60), 600)
    result = analyze(ev, TZ, sun=sun, names={"light.hall": "Hall light"})
    daily = [p for p in result.patterns if p.kind == "daily" and p.target_state == "on"]
    assert len(daily) == 1
    assert daily[0].extra["anchor"] == "sunset"
    assert "minutes after sunset" in daily[0].description


def test_existing_automation_is_skipped() -> None:
    result = analyze(
        _home(),
        TZ,
        automations={
            "binary_sensor.bedroom_motion": {"automation.night_light"},
            "light.bathroom": {"automation.night_light"},
        },
    )
    assert not any(p.target_entity == "light.bathroom" for p in result.patterns)
