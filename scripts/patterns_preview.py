"""Preview HomeMind's pattern finder on a real Home Assistant's history.

READ-ONLY: reads registries, the HomeMind device list and recorder history
over the API. Uses the devices selected in HomeMind if it is installed,
otherwise the pre-ticked ones.

Usage (from the repo root):
    .venv/Scripts/python scripts/patterns_preview.py [--days 10]
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
import sys
import time
from urllib.parse import quote
from zoneinfo import ZoneInfo

import aiohttp
from astral import Observer
from astral.sun import sun as astral_sun

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components" / "homemind"))
sys.path.insert(0, str(ROOT / "scripts"))

from inventory import HAClient, build_profiles, load_env  # noqa: E402
from patterns import Event, analyze  # noqa: E402

RECORDED_KINDS = {"binary", "enum"}


async def load_house(days: int) -> dict:
    """Read registries, automations, history and sun times (read-only)."""
    env = load_env()
    base = env["HA_URL"].rstrip("/")
    headers = {"Authorization": f"Bearer {env['HA_TOKEN']}"}

    async with aiohttp.ClientSession(headers=headers) as session:
        async with session.ws_connect(
            base.replace("http", "ws", 1) + "/api/websocket"
        ) as ws:
            await ws.receive_json()
            await ws.send_json({"type": "auth", "access_token": env["HA_TOKEN"]})
            await ws.receive_json()
            client = HAClient(ws)
            data = {
                "devices": await client.call("config/device_registry/list"),
                "entities": await client.call("config/entity_registry/list"),
                "areas": await client.call("config/area_registry/list"),
                "states": await client.call("get_states"),
            }
            config = await client.call("get_config")
            automations: dict[str, set[str]] = {}
            recorded = [
                e.entity_id
                for p in build_profiles(data)
                for e in p.entities
                if e.kind in RECORDED_KINDS
            ]
            for eid in recorded:
                client.msg_id += 1
                await ws.send_json(
                    {
                        "id": client.msg_id,
                        "type": "search/related",
                        "item_type": "entity",
                        "item_id": eid,
                    }
                )
                while (msg := await ws.receive_json()).get("id") != client.msg_id:
                    pass
                autos = (msg.get("result") or {}).get("automation") or []
                if autos:
                    automations[eid] = set(autos)

        profiles = build_profiles(data)
        selected_labels = next(
            (
                s["attributes"].get("devices")
                for s in data["states"]
                if s["entity_id"].endswith("homemind_devices_learned_from")
            ),
            None,
        )
        if selected_labels:
            wanted = set(selected_labels)
            profiles = [
                p
                for p in profiles
                if (f"{p.name} ({p.area})" if p.area else p.name) in wanted
            ]
            print(f"Using the {len(profiles)} devices selected in HomeMind")
        else:
            profiles = [p for p in profiles if p.suggested]
            print(f"HomeMind not found; using {len(profiles)} pre-ticked devices")

        names = {e.entity_id: e.name for p in profiles for e in p.entities}
        device_of = {e.entity_id: p.device_id for p in profiles for e in p.entities}
        entity_ids = sorted(
            e.entity_id
            for p in profiles
            for e in p.entities
            if e.kind in RECORDED_KINDS
        )
        print(f"{len(entity_ids)} entities recorded (on/off and named states)")

        start = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        events: list[Event] = []
        for i in range(0, len(entity_ids), 40):
            chunk = entity_ids[i : i + 40]
            async with session.get(
                f"{base}/api/history/period/{quote(start)}",
                params={
                    "filter_entity_id": ",".join(chunk),
                    # Without end_time, Home Assistant returns only one day.
                    "end_time": datetime.now(UTC).isoformat(),
                    "minimal_response": "",
                    "no_attributes": "",
                    "significant_changes_only": "0",
                },
            ) as resp:
                resp.raise_for_status()
                for series in await resp.json():
                    eid = series[0]["entity_id"] if series else None
                    for item in series:
                        changed = datetime.fromisoformat(item["last_changed"])
                        events.append(
                            Event(changed.timestamp(), eid, str(item["state"]))
                        )

    tz = ZoneInfo(config["time_zone"])
    observer = Observer(config["latitude"], config["longitude"], config["elevation"])
    sun_times = {}
    today = datetime.now(tz).date()
    for back in range(days + 2):
        day = today - timedelta(days=back)
        times = astral_sun(observer, date=day, tzinfo=tz)
        sun_times[day] = tuple(
            times[k].hour * 60 + times[k].minute for k in ("sunrise", "sunset")
        )
    return {
        "events": events,
        "tz": tz,
        "profiles": profiles,
        "names": names,
        "device_of": device_of,
        "automations": automations,
        "sun": sun_times,
    }


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, default=10)
    args = parser.parse_args()
    house = await load_house(args.days)
    t0 = time.monotonic()
    result = analyze(
        house["events"],
        house["tz"],
        names=house["names"],
        device_of=house["device_of"],
        automations=house["automations"],
        sun=house["sun"],
    )
    print(
        f"{result.events} events -> {result.transitions} changes over "
        f"{result.days} days; analysis took {time.monotonic() - t0:.2f}s; "
        f"{len(result.patterns)} patterns; skipped {result.skipped_automated} "
        f"already automated, {result.skipped_scheduled} already scheduled\n"
    )
    for p in result.patterns:
        lift = f", lift {p.lift}" if p.lift else ""
        if p.extra.get("spread_min") is not None:
            lift += (
                f", clock spread {p.extra['spread_min']} min, best fit "
                f"{p.extra['anchor']} ({p.extra['anchor_spread_min']} min)"
            )
        print(f"[{p.kind:8}] score {p.score:5.2f}{lift}\n    {p.description}")


if __name__ == "__main__":
    asyncio.run(main())
