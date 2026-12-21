"""Ask the AI engine whether a pattern is worth suggesting as an automation.

The AI sees only a short summary of the pattern (device names, areas, how
often it happened) and the automation HomeMind would create; never raw
history. It answers in JSON. No Home Assistant imports.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
import json
import re
from typing import Any

from .ai_client import AIClient, AIError

SYSTEM_PROMPT = """You are HomeMind, an assistant that reviews patterns found \
in a smart home's history and decides whether each should be offered to the \
homeowner as an automation.

Suggest it only when an automation would clearly save the homeowner effort and \
is unlikely to surprise or annoy them. Decline when the pattern is probably a \
coincidence, when two devices simply share a schedule, when acting \
automatically could be unsafe (for example unlocking doors, opening garage \
doors, turning on heaters or sirens), or when the device names suggest it is \
not something people control.

Reply with JSON only, no other text:
{"suggest": true or false,
 "title": "short name for the automation, at most 60 characters",
 "explanation": "one or two plain sentences for the homeowner: what you noticed \
and what the automation would do",
 "concerns": "anything they should know before accepting, or an empty string"}"""

_JSON_RE = re.compile(r"\{.*\}", re.DOTALL)


@dataclass(slots=True)
class Review:
    """The AI's verdict on one pattern."""

    suggest: bool
    title: str
    explanation: str
    concerns: str = ""
    model: str = ""

    def as_dict(self) -> dict[str, Any]:
        """JSON-friendly form."""
        return asdict(self)


class ReviewError(Exception):
    """The AI didn't give a usable answer."""


def build_prompt(
    pattern: dict[str, Any],
    summary: str,
    names: dict[str, str],
    areas: dict[str, str],
) -> str:
    """The user message describing one pattern."""

    def who(entity_id: str | None) -> str:
        if not entity_id:
            return ""
        area = areas.get(entity_id)
        place = f", in the {area}" if area else ", area unknown"
        return f"{names.get(entity_id, entity_id)} ({entity_id}{place})"

    lines = [f"Pattern: {pattern['description']}"]
    if pattern["kind"] == "sequence":
        lines.append(f"Trigger device: {who(pattern['trigger_entity'])}")
        lines.append(f"Target device: {who(pattern['target_entity'])}")
        lines.append(
            f"Typical delay: {pattern.get('median_delay_s')} seconds; "
            f"{pattern.get('lift')} times likelier than chance."
        )
    else:
        lines.append(f"Device: {who(pattern['target_entity'])}")
    lines.append(f"Proposed automation: {summary}.")
    lines.append(
        "The automation would only act when the target isn't already in that state."
    )
    return "\n".join(lines)


def parse_review(text: str, model: str = "") -> Review:
    """Pull the JSON verdict out of the reply."""
    match = _JSON_RE.search(text)
    if not match:
        raise ReviewError(f"no JSON in reply: {text[:200]}")
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError as err:
        raise ReviewError(f"invalid JSON: {err}") from err
    if not isinstance(data, dict) or "suggest" not in data:
        raise ReviewError("reply has no 'suggest' field")
    suggest = data["suggest"]
    if isinstance(suggest, str):
        suggest = suggest.strip().casefold() in ("true", "yes")
    return Review(
        suggest=bool(suggest),
        title=str(data.get("title") or "").strip()[:60],
        explanation=str(data.get("explanation") or "").strip()[:600],
        concerns=str(data.get("concerns") or "").strip()[:400],
        model=model,
    )


async def async_review(
    client: AIClient,
    pattern: dict[str, Any],
    summary: str,
    names: dict[str, str],
    areas: dict[str, str],
) -> Review:
    """Ask the AI about one pattern. Raises AIError or ReviewError."""
    result = await client.async_chat(
        [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_prompt(pattern, summary, names, areas)},
        ],
        max_tokens=2000,
        temperature=0.2,
    )
    return parse_review(result.text, result.model)


__all__ = ["AIError", "Review", "ReviewError", "async_review", "build_prompt"]
