"""Preview the AI's automation ideas for a real Home Assistant (read-only).

Loads the house like patterns_preview.py, builds the activity summary the
integration sends, asks the AI engine for ideas, and checks each idea
against the recorded data. Nothing is changed in Home Assistant.

Usage (from the repo root):
    .venv/Scripts/python scripts/ideas_preview.py --days 30 \\
        --url http://192.168.1.100:8000/v1 --model MODEL [--show-digest]
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
import sys
import time

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components"))
sys.path.insert(0, str(ROOT / "scripts"))

from homemind import automation_builder as ab, derived  # noqa: E402
from homemind.ai_client import AIClient  # noqa: E402
from homemind.ideas import (  # noqa: E402
    EntityInfo,
    async_ask,
    build_digest,
    find_weaker_links,
    measure,
    to_pattern,
    usable,
)
from homemind.patterns import analyze  # noqa: E402
from patterns_preview import RECORDED_KINDS, load_house  # noqa: E402


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--url", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--show-digest", action="store_true")
    args = parser.parse_args()

    house = await load_house(args.days)
    events, tz, sun = house["events"], house["tz"], house["sun"]
    entities = {
        e.entity_id: EntityInfo(e.name, p.area, p.name, e.device_class, e.primary)
        for p in house["profiles"]
        for e in p.entities
        if e.kind in RECORDED_KINDS
    }
    result = analyze(
        events,
        tz,
        names=house["names"],
        device_of=house["device_of"],
        automations=house["automations"],
        sun=sun,
    )
    exclude = {p.key for p in result.patterns + result.skipped}
    weaker = find_weaker_links(
        events, tz, house["device_of"], sun, exclude, house["names"]
    )
    digest = build_digest(
        events, tz, entities, result.skipped, weaker, house["automations"]
    )
    print(f"Digest: {len(digest)} characters, {len(weaker)} weaker links")
    if args.show_digest:
        print(digest)

    async with aiohttp.ClientSession() as session:
        client = AIClient(session, args.url, None, args.model, timeout=900)
        t0 = time.monotonic()
        autos, sensors, reply = await async_ask(client, digest, True)
    print(
        f"AI replied in {time.monotonic() - t0:.1f}s, "
        f"{reply.completion_tokens} tokens\n"
    )

    print(f"{len(autos)} automation ideas, {len(sensors)} sensor ideas\n")
    for idea in autos:
        pattern = to_pattern(idea, entities)
        title = idea.get("title")
        if pattern is None:
            print(f"REJECTED (invalid): {title} {idea}\n")
            continue
        _, _, evidence = measure(pattern, events, tz, sun)
        print(f"AUTOMATION: {title}")
        print(f"  does: {ab.summary(pattern, house['names'])}")
        for field in ("explanation", "why", "data", "concerns"):
            print(f"  {field}: {idea.get(field)}")
        print(f"  measured: {evidence}\n")
    names = {e: info.name for e, info in entities.items()}
    for idea in sensors:
        spec = derived.to_spec(idea, set(usable(entities)))
        title = idea.get("title")
        if spec is None:
            print(f"REJECTED SENSOR (invalid): {title} {idea}\n")
            continue
        _, evidence = derived.evidence(spec, events, tz)
        print(f"SENSOR: {spec.name} ({title})")
        print(f"  rule: {derived.describe(spec, names)}")
        for field in ("explanation", "why", "data", "concerns"):
            print(f"  {field}: {idea.get(field)}")
        print(f"  replayed: {evidence}\n")


if __name__ == "__main__":
    asyncio.run(main())
