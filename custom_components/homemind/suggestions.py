"""Suggestions: AI-reviewed patterns the user can accept or reject.

Each pending suggestion is shown as a Home Assistant repair (Settings >
Repairs) with "Add this automation" and "No thanks". Decisions are
remembered so the same pattern is never suggested twice.
"""

from __future__ import annotations

from datetime import timedelta, tzinfo
import logging
import os
from typing import TYPE_CHECKING, Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from . import automation_builder as ab, derived
from .ai_client import AIError
from .const import DOMAIN
from .ideas import (
    EntityInfo,
    IdeasError,
    async_ask,
    build_digest,
    contradicted,
    find_weaker_links,
    measure,
    similar,
    to_pattern,
    usable,
)
from .patterns import Event, Pattern, SunTimes
from .reviewer import ReviewError, async_review

if TYPE_CHECKING:
    from .manager import HomeMindManager

_LOGGER = logging.getLogger(__name__)

PENDING, ACCEPTED, REJECTED, DECLINED = "pending", "accepted", "rejected", "declined"
SNOOZED = "snoozed"
SNOOZE_FOR = timedelta(days=7)
IDEAS_TIMEOUT = 3600  # seconds; reasoning about many ideas takes a while
REREVIEW_AFTER = timedelta(days=30)
AUTOMATIONS_FILE = "automations.yaml"


def issue_id(key: str) -> str:
    """Repair issue id for a suggestion."""
    return f"suggestion_{ab.automation_id(key)}"


class Suggestions:
    """Keeps suggestions and their status; creates automations on accept."""

    def __init__(self, hass: HomeAssistant, manager: HomeMindManager) -> None:
        """Initialize."""
        self.hass = hass
        self.manager = manager
        self.items: dict[str, dict[str, Any]] = {}
        # What came of the last request for ideas, in words for the user.
        self.last_ai_result: str | None = None
        # New suggestions from the pattern finder in this analysis.
        self.added = 0

    def load(self, saved: dict[str, Any]) -> None:
        """Restore from the manager's store."""
        self.items = saved or {}

    @property
    def accepted_sensors(self) -> list[tuple[str, derived.Spec]]:
        """(key, rule) of every sensor the user chose to create."""
        return [
            (key, derived.Spec.from_dict(item["spec"]))
            for key, item in self.items.items()
            if item.get("source") == "ai_sensor" and item["status"] == ACCEPTED
        ]

    @property
    def pending(self) -> list[dict[str, Any]]:
        """Suggestions waiting for the user, best first."""
        items = [s for s in self.items.values() if s["status"] == PENDING]
        return sorted(items, key=lambda s: s["pattern"]["score"], reverse=True)

    def by_issue(self, issue: str) -> dict[str, Any] | None:
        """Find a suggestion by its repair issue id."""
        return next((s for k, s in self.items.items() if issue_id(k) == issue), None)

    async def async_process(
        self,
        patterns: list[dict[str, Any]],
        names: dict[str, str],
        areas: dict[str, str],
    ) -> int:
        """Review new patterns and refresh suggestions. Returns AI calls made."""
        client = self.manager.ai_client()
        now = dt_util.utcnow()
        limit = self.manager.max_suggestions
        reviews = self.added = 0
        for pattern in patterns:
            key = pattern["key"]
            item = self.items.get(key)
            if item and item["status"] in (ACCEPTED, REJECTED, SNOOZED):
                continue
            if item and item["status"] == DECLINED:
                reviewed = dt_util.parse_datetime(item.get("reviewed_at") or "")
                if reviewed and now - reviewed < REREVIEW_AFTER:
                    continue
            automation = ab.build(pattern, names)
            if automation is None:
                continue  # nothing HomeMind knows how to automate
            summary = ab.summary(pattern, names)

            if item and item["status"] == PENDING and item.get("review"):
                item.update(pattern=pattern, automation=automation, summary=summary)
                continue  # already reviewed; just refresh the numbers

            is_new = item is None or item["status"] != PENDING
            if is_new and self.added >= limit:
                continue
            review: dict[str, Any] | None = None
            status = PENDING
            if client is not None:
                if reviews >= limit:
                    continue  # the rest wait for the next analysis
                reviews += 1
                try:
                    verdict = await async_review(client, pattern, summary, names, areas)
                except (AIError, ReviewError) as err:
                    _LOGGER.warning("AI review failed for %s: %s", key, err)
                    continue  # try again next analysis
                review = verdict.as_dict()
                if not verdict.suggest:
                    status = DECLINED
            self.items[key] = {
                "key": key,
                "status": status,
                "pattern": pattern,
                "automation": automation,
                "summary": summary,
                "review": review,
                "reviewed_at": now.isoformat() if review else None,
            }
            if is_new and status == PENDING:
                self.added += 1
        self.sync_issues()
        return reviews

    async def async_ideas(
        self,
        *,
        events: list[Event],
        tz: tzinfo,
        sun: SunTimes,
        entities: dict[str, EntityInfo],
        skipped: list[Pattern],
        automations: dict[str, set[str]],
        device_of: dict[str, str],
        names: dict[str, str],
    ) -> int:
        """Ask the AI for ideas from the whole picture. Returns ideas added."""
        client = self.manager.ai_client(timeout=IDEAS_TIMEOUT)
        if client is None:
            return 0
        waiting = sum(
            1
            for s in self.items.values()
            if s.get("source") in ("ai_idea", "ai_sensor") and s["status"] == PENDING
        )
        limit = self.manager.max_suggestions
        room = limit - self.added
        if room <= 0:
            self.last_ai_result = (
                f"Not asked: the pattern finder already filled all {limit} "
                "suggestions for this analysis."
            )
            return 0
        if waiting >= limit:
            # Answer the waiting ideas first; don't flood Repairs.
            self.last_ai_result = (
                f"Not asked: {waiting} AI ideas are still waiting for your answer."
            )
            return 0
        exclude = {p.key for p in skipped} | set(self.items)
        earlier = [
            f"{(s.get('review') or {}).get('title') or 'Pattern'}: "
            f"{s['summary']} [{s['status']}]"
            for s in self.items.values()
        ]

        def _prepare() -> str:
            weaker = find_weaker_links(events, tz, device_of, sun, exclude, names)
            return build_digest(
                events, tz, entities, skipped, weaker, automations, earlier
            )

        digest = await self.hass.async_add_executor_job(_prepare)
        if not digest:
            return 0
        try:
            ideas, sensor_ideas, reply = await async_ask(
                client, digest, self.manager.can_skip_thinking, room
            )
        except (AIError, IdeasError) as err:
            _LOGGER.warning("Couldn't get automation ideas from the AI: %s", err)
            self.last_ai_result = f"The AI gave no usable answer: {err}"[:250]
            return 0

        now = dt_util.utcnow().isoformat()
        added = repeats = unusable = unsupported = 0
        known = set(usable(entities))
        sensor_names = {e: info.name for e, info in entities.items()}
        for is_sensor, idea in mix(ideas, sensor_ideas):
            if added >= room:
                break
            item: dict[str, Any]
            if is_sensor:
                spec = derived.to_spec(idea, known)
                if spec is None:
                    unusable += 1
                    continue
                if any(
                    derived.similar(spec, derived.Spec.from_dict(s["spec"]))
                    for s in self.items.values()
                    if "spec" in s
                ):
                    repeats += 1
                    continue
                times_on, evidence = await self.hass.async_add_executor_job(
                    derived.evidence, spec, events, tz
                )
                item = {
                    "key": spec.key,
                    "source": "ai_sensor",
                    "spec": spec.as_dict(),
                    "pattern": {
                        "kind": "sensor",
                        "description": evidence,
                        "occurrences": times_on,
                        "score": 0.5,
                    },
                    "summary": derived.describe(spec, sensor_names),
                }
            else:
                pattern = to_pattern(idea, entities)
                automation = ab.build(pattern, names) if pattern else None
                if pattern is None or automation is None:
                    unusable += 1
                    continue
                if any(
                    similar(pattern, s["pattern"])
                    for s in self.items.values()
                    if "automation" in s
                ):
                    repeats += 1
                    continue
                matched, total, evidence = await self.hass.async_add_executor_job(
                    measure, pattern, events, tz, sun
                )
                if contradicted(pattern, matched, total):
                    unsupported += 1
                    continue
                pattern.update(
                    description=evidence,
                    occurrences=matched,
                    opportunities=total,
                    score=round(matched / total, 3) if total else 0.0,
                )
                item = {
                    "key": pattern["key"],
                    "source": "ai_idea",
                    "pattern": pattern,
                    "automation": automation,
                    "summary": ab.summary(pattern, names),
                }
            item.update(
                status=PENDING, review=_review(idea, reply.model), reviewed_at=now
            )
            self.items[item["key"]] = item
            added += 1
        self.last_ai_result = (
            f"The AI proposed {len(ideas)} automations and {len(sensor_ideas)} "
            f"sensors: {added} new, {repeats} already suggested, {unsupported} not "
            f"supported by your data, {unusable} not usable."
        )
        _LOGGER.info(self.last_ai_result)
        self.sync_issues()
        return added

    def wake_snoozed(self) -> bool:
        """Bring back suggestions whose 7 days are up. True if any did."""
        now = dt_util.utcnow()
        woke = False
        for item in self.items.values():
            if item["status"] != SNOOZED:
                continue
            until = dt_util.parse_datetime(item.get("snoozed_until") or "")
            if until is None or until <= now:
                item["status"] = PENDING
                item.pop("snoozed_until", None)
                woke = True
        return woke

    @property
    def snoozed(self) -> list[dict[str, Any]]:
        """Suggestions skipped for now."""
        return [s for s in self.items.values() if s["status"] == SNOOZED]

    def sync_issues(self) -> None:
        """One repair per pending suggestion; remove the rest."""
        self.wake_snoozed()
        for key, item in self.items.items():
            issue = issue_id(key)
            if item["status"] != PENDING:
                ir.async_delete_issue(self.hass, DOMAIN, issue)
                continue
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue,
                is_fixable=True,
                is_persistent=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=(
                    "sensor_suggestion"
                    if item.get("source") == "ai_sensor"
                    else "suggestion"
                ),
                translation_placeholders=placeholders(item),
                data={"key": key},
            )

    async def async_accept(self, key: str) -> str:
        """Create the automation or sensor. Returns its entity id."""
        item = self.items[key]
        if item.get("source") == "ai_sensor":
            entity_id = await self.manager.async_add_derived_sensor(key)
            item.update(
                status=ACCEPTED,
                decided_at=dt_util.utcnow().isoformat(),
                sensor_entity=entity_id,
            )
            await self.manager.async_save()
            self.sync_issues()
            return entity_id
        config = dict(item["automation"])
        review = item.get("review") or {}
        if review.get("title"):
            config["alias"] = f"HomeMind: {review['title']}"
        if review.get("explanation"):
            text = " ".join(
                t for t in (review.get("explanation"), review.get("why")) if t
            )
            config["description"] = f"{text} (Suggested by HomeMind.)"
        entity_id = await async_add_automation(self.hass, config)
        item.update(
            status=ACCEPTED,
            decided_at=dt_util.utcnow().isoformat(),
            automation_entity=entity_id,
        )
        await self.manager.async_save()
        self.sync_issues()
        return entity_id

    async def async_snooze(self, key: str) -> None:
        """Hide for 7 days, making room for other ideas meanwhile."""
        self.items[key].update(
            status=SNOOZED,
            snoozed_until=(dt_util.utcnow() + SNOOZE_FOR).isoformat(),
        )
        await self.manager.async_save()
        self.sync_issues()

    async def async_reject(self, key: str) -> None:
        """Never suggest this pattern again."""
        self.items[key].update(status=REJECTED, decided_at=dt_util.utcnow().isoformat())
        await self.manager.async_save()
        self.sync_issues()


def mix(automations: list[Any], sensors: list[Any]) -> list[tuple[bool, Any]]:
    """One list of (is_sensor, idea), two automations for each sensor.

    So a low limit still leaves room for sensors.
    """
    out: list[tuple[bool, Any]] = []
    autos, sens = list(automations), list(sensors)
    while autos or sens:
        out += [(False, i) for i in autos[:2]] + [(True, i) for i in sens[:1]]
        autos, sens = autos[2:], sens[1:]
    return out


def _review(idea: dict[str, Any], model: str | None) -> dict[str, Any]:
    """The AI's own words about an idea, trimmed for storage and display."""
    return {
        "suggest": True,
        "title": str(idea.get("title") or "")[:60],
        "explanation": str(idea.get("explanation") or "")[:600],
        "why": str(idea.get("why") or "")[:800],
        "data": str(idea.get("data") or "")[:800],
        "concerns": str(idea.get("concerns") or "")[:400],
        "model": model,
    }


def placeholders(item: dict[str, Any]) -> dict[str, str]:
    """Text for the repair and its dialog."""
    review = item.get("review") or {}
    from_finder = item.get("source") is None
    return {
        "title": review.get("title") or item["summary"][:60],
        "explanation": review.get("explanation")
        or "HomeMind noticed this pattern. No AI engine reviewed it.",
        "why": review.get("why")
        or (
            "It's something you already do by hand, regularly enough to pass "
            "HomeMind's pattern check."
            if from_finder
            else "The AI didn't say."
        ),
        "data": review.get("data")
        or (
            "Found by HomeMind's own pattern finder (see below)."
            if from_finder
            else "The AI didn't say."
        ),
        "evidence": item["pattern"]["description"],
        "summary": item["summary"],
        "concerns": review.get("concerns") or "None noted.",
    }


async def async_add_automation(hass: HomeAssistant, config: dict[str, Any]) -> str:
    """Append an automation to automations.yaml, reload, return its entity id.

    Writes the same file the automation editor uses, so the new automation
    can be viewed, edited or deleted under Settings > Automations.
    """
    path = hass.config.path(AUTOMATIONS_FILE)

    def _write() -> None:
        from homeassistant.util.file import write_utf8_file_atomic
        from homeassistant.util.yaml import dump, load_yaml

        current: Any = load_yaml(path) if os.path.exists(path) else []
        if current is None:
            current = []
        if not isinstance(current, list):
            raise HomeAssistantError(f"{AUTOMATIONS_FILE} isn't a list of automations")
        if any(isinstance(a, dict) and a.get("id") == config["id"] for a in current):
            return  # already added
        current.append(config)
        write_utf8_file_atomic(path, dump(current))

    await hass.async_add_executor_job(_write)
    await hass.services.async_call("automation", "reload", blocking=True)

    for state in hass.states.async_all("automation"):
        if state.attributes.get("id") == config["id"]:
            return state.entity_id
    raise HomeAssistantError(
        f"The automation was saved to {AUTOMATIONS_FILE}, but Home Assistant "
        "didn't load it. Check that configuration.yaml contains "
        "'automation: !include automations.yaml'."
    )
