"""Tests for AI automation ideas: digest, validation, evidence, end to end."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import json
from pathlib import Path

from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir
import pytest
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from custom_components.homemind import derived
from custom_components.homemind.const import DOMAIN
from custom_components.homemind.derived import Spec
from custom_components.homemind.ideas import (
    EntityInfo,
    IdeasError,
    build_digest,
    ideas_prompt,
    measure,
    parse_ideas,
    similar,
    to_pattern,
)
from custom_components.homemind.patterns import Event
from custom_components.homemind.suggestions import issue_id

from .test_suggestions import URL, _setup

TZ = UTC
START = datetime(2026, 11, 1, tzinfo=TZ)

ENTITIES = {
    "binary_sensor.hall_motion": EntityInfo(
        "Hall motion", "Hall", "Hall sensor", "motion"
    ),
    "light.hall": EntityInfo("Hall light", "Hall", "Hall light"),
    "switch.hall_led": EntityInfo("Status LED", "Hall", "Hall light", primary=False),
    "lock.front": EntityInfo("Front lock", "Entry", "Lock"),
}


def _ts(day: int, hh: int, mm: int) -> float:
    return (START + timedelta(days=day, hours=hh, minutes=mm)).timestamp()


def _events() -> list[Event]:
    ev = [
        Event(_ts(0, 0, 0), "binary_sensor.hall_motion", "off"),
        Event(_ts(0, 0, 0), "light.hall", "off"),
    ]
    for d in range(10):
        ev += [
            Event(_ts(d, 22, 0), "binary_sensor.hall_motion", "on", "device"),
            Event(_ts(d, 22, 1), "binary_sensor.hall_motion", "off", "device"),
        ]
        if d < 4:  # light followed on 4 of 10 evenings
            ev += [
                Event(_ts(d, 22, 0) + 20, "light.hall", "on", "user"),
                Event(_ts(d, 23, 0), "light.hall", "off", "user"),
            ]
    return ev


def test_digest_lists_devices_and_hides_settings() -> None:
    digest = build_digest(
        _events(), TZ, ENTITIES, [], [], {}, earlier=["Porch light at dusk [rejected]"]
    )
    assert "binary_sensor.hall_motion (motion) | Hall motion | Hall" in digest
    assert "switch.hall_led" not in digest  # a setting, not a feature
    assert "unknown means older history" in digest
    assert "Porch light at dusk [rejected]" in digest


def test_parse_and_validate_ideas() -> None:
    reply = json.dumps(
        {
            "ideas": [
                {  # good
                    "kind": "sequence",
                    "trigger_entity": "binary_sensor.hall_motion",
                    "trigger_state": "on",
                    "target_entity": "light.hall",
                    "target_state": "on",
                    "period": "evening",
                    "title": "Hall light on motion",
                },
                {  # made-up entity
                    "kind": "sequence",
                    "trigger_entity": "binary_sensor.nope",
                    "trigger_state": "on",
                    "target_entity": "light.hall",
                    "target_state": "on",
                },
                {  # setting toggle
                    "kind": "daily",
                    "target_entity": "switch.hall_led",
                    "target_state": "off",
                    "time": "23:00",
                },
                {  # daily at sunset
                    "kind": "daily",
                    "target_entity": "light.hall",
                    "target_state": "on",
                    "sun": "sunset",
                    "sun_offset_min": "15",
                },
                {"kind": "daily", "target_entity": "light.hall", "target_state": "on"},
            ]
        }
    )
    ideas, sensors = parse_ideas("Here you go:\n" + reply)
    assert sensors == []
    patterns = [to_pattern(i, ENTITIES) for i in ideas]
    assert patterns[0]["key"] == (
        "idea:binary_sensor.hall_motion=on->light.hall=on:evening"
    )
    assert patterns[1] is None and patterns[2] is None and patterns[4] is None
    assert patterns[3]["extra"] == {
        "source": "ai",
        "anchor": "sunset",
        "sun_offset_min": 15,
    }
    with pytest.raises(IdeasError):
        parse_ideas('{"suggest": true}')


def test_measure_evidence() -> None:
    seq = to_pattern(
        {
            "kind": "sequence",
            "trigger_entity": "binary_sensor.hall_motion",
            "trigger_state": "on",
            "target_entity": "light.hall",
            "target_state": "on",
        },
        ENTITIES,
    )
    matched, total, text = measure(seq, _events(), TZ, None)
    assert (matched, total) == (4, 10)
    assert "10 times" in text and "4 of those" in text

    daily = to_pattern(
        {
            "kind": "daily",
            "target_entity": "light.hall",
            "target_state": "on",
            "time": "22:05",
        },
        ENTITIES,
    )
    matched, total, _ = measure(daily, _events(), TZ, None)
    assert matched == 4


async def test_ai_idea_becomes_suggestion(
    hass: HomeAssistant, tmp_path: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    """The ideas call proposes a sunset automation; it shows up in Repairs."""
    idea_reply = {
        "ideas": [
            {
                "kind": "daily",
                "target_entity": "light.bathroom_light",
                "target_state": "on",
                "sun": "sunset",
                "sun_offset_min": 10,
                "title": "Bathroom light at dusk",
                "explanation": "A guess for testing.",
                "concerns": "",
            }
        ]
    }
    review_reply = {"suggest": False, "title": "", "explanation": "", "concerns": ""}
    prompts: list[str] = []

    async def reply(method, url, data):  # noqa: ARG001
        system = data["messages"][0]["content"]
        prompts.append(system)
        content = idea_reply if system == ideas_prompt(10) else review_reply
        return AiohttpClientMockResponse(
            method,
            url,
            json={
                "model": "m",
                "choices": [{"message": {"content": json.dumps(content)}}],
            },
        )

    aioclient_mock.post(f"{URL}/chat/completions", side_effect=reply)
    entry = await _setup(hass, tmp_path)
    manager = entry.runtime_data
    await manager.async_run_analysis("manual")

    assert ideas_prompt(10) in prompts  # the AI was asked for ideas
    ideas = [
        s for s in manager.suggestions.items.values() if s.get("source") == "ai_idea"
    ]
    assert len(ideas) == 1
    item = ideas[0]
    assert item["status"] == "pending"
    assert item["automation"]["triggers"] == [
        {"trigger": "sun", "event": "sunset", "offset": "00:10:00"}
    ]
    assert "In the recorded data" in item["pattern"]["description"]
    assert ir.async_get(hass).async_get_issue(DOMAIN, issue_id(item["key"]))
    assert manager.analysis_stats["ai_ideas"] == 1

    # The same idea isn't added twice, and the AI is told about it.
    await manager.async_run_analysis("manual")
    assert manager.analysis_stats["ai_ideas"] == 0


def test_similar_ideas() -> None:
    """A slightly different time is the same idea; another device is not."""

    def daily(**kw) -> dict:
        idea = {"kind": "daily", "target_entity": "light.hall", "target_state": "off"}
        return to_pattern(idea | kw, ENTITIES)

    assert similar(daily(time="23:30"), daily(time="23:45"))
    assert similar(daily(time="23:50"), daily(time="00:10"))
    assert not similar(daily(time="23:30"), daily(time="07:00"))
    assert not similar(daily(time="23:30"), daily(time="23:30", target_state="on"))
    assert similar(daily(sun="sunset"), daily(sun="sunset", sun_offset_min=10))
    assert not similar(daily(sun="sunset"), daily(sun="sunrise"))
    one = Spec("on_too_long", "A", ["light.hall"], minutes=30)
    assert derived.similar(one, Spec("on_too_long", "B", ["light.hall"], minutes=60))
    assert not derived.similar(one, Spec("any_on", "C", ["light.hall"]))


@pytest.mark.parametrize("second_works", [True, False])
async def test_retry_without_thinking_after_skips(
    hass: HomeAssistant,
    tmp_path: Path,
    aioclient_mock: AiohttpClientMocker,
    second_works: bool,
) -> None:
    """The model thinks until it runs out; HomeMind retries without thinking."""

    def idea(time: str) -> dict:
        return {
            "kind": "daily",
            "target_entity": "light.bathroom_light",
            "target_state": "off",
            "time": time,
            "title": f"Off at {time}",
        }

    answers = {"ideas": [idea("23:30")]}
    thinks_forever = False
    tries: list[bool] = []

    async def reply(method, url, data):
        content, finish = json.dumps({"suggest": False}), "stop"
        if data["messages"][0]["content"] == ideas_prompt(10):
            thinking = "chat_template_kwargs" not in data
            tries.append(thinking)
            content = json.dumps(answers)
            if thinks_forever and (thinking or not second_works):
                content, finish = "", "length"
        choice = {"message": {"content": content}, "finish_reason": finish}
        return AiohttpClientMockResponse(
            method, url, json={"model": "m", "choices": [choice]}
        )

    aioclient_mock.post(f"{URL}/chat/completions", side_effect=reply)
    entry = await _setup(hass, tmp_path)
    manager = entry.runtime_data
    await manager.async_run_analysis("manual")
    assert tries == [True]
    for item in list(manager.suggestions.pending):
        await manager.suggestions.async_snooze(item["key"])

    thinks_forever = True
    answers = {"ideas": [idea("23:40"), idea("07:00")]}
    await manager.async_run_analysis("manual")
    assert tries == [True, True, False]
    result = hass.states.get("sensor.homemind_suggestions").attributes["last_ai_result"]
    pending = [s["review"]["title"] for s in manager.suggestions.pending]
    if second_works:  # 23:40 repeats the skipped 23:30 idea; 07:00 is new
        assert pending == ["Off at 07:00"]
        assert "1 new, 1 already suggested" in result
    else:
        assert pending == []
        assert "no usable answer" in result


async def test_suggestion_limit_and_token_usage(
    hass: HomeAssistant, tmp_path: Path, aioclient_mock: AiohttpClientMocker
) -> None:
    """The setting caps new suggestions; the sensor adds up every AI call."""

    async def reply(method, url, data):
        content = {"suggest": False}
        if data["messages"][0]["content"] == ideas_prompt(3):
            content = {
                "automations": [
                    {
                        "kind": "daily",
                        "target_entity": "light.bathroom_light",
                        "target_state": "off",
                        "time": f"{hour:02d}:00",
                        "title": f"Off at {hour}",
                    }
                    for hour in range(0, 24, 2)
                ],
                "sensors": [
                    {
                        "kind": "any_on",
                        "name": "Bathroom in use",
                        "entities": ["light.bathroom_light"],
                        "title": "Bathroom in use",
                    }
                ],
            }
        usage = {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "completion_tokens_details": {"reasoning_tokens": 15},
        }
        choice = {"message": {"content": json.dumps(content)}}
        return AiohttpClientMockResponse(
            method, url, json={"model": "m", "choices": [choice], "usage": usage}
        )

    aioclient_mock.post(f"{URL}/chat/completions", side_effect=reply)
    entry = await _setup(hass, tmp_path)
    assert hass.states.get("sensor.homemind_token_usage").state == "unknown"
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "max_suggestions": 3}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    manager = entry.runtime_data
    await manager.async_run_analysis("manual")

    sources = [s.get("source") for s in manager.suggestions.pending]
    assert sorted(sources) == ["ai_idea", "ai_idea", "ai_sensor"]
    calls = len(aioclient_mock.mock_calls)
    state = hass.states.get("sensor.homemind_token_usage")
    assert int(state.state) == calls * 120
    assert state.attributes["reasoning"] == calls * 15
    assert state.attributes["ai_calls"] == calls

    # Three are waiting: the AI isn't asked again until some are answered.
    await manager.async_run_analysis("manual")
    assert "Not asked" in manager.suggestions.last_ai_result
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get("sensor.homemind_token_usage").state != "unknown"
