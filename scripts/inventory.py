"""Preview HomeMind's device checklist against a real Home Assistant.

READ-ONLY: this only lists registries and states over the WebSocket API.
It never calls services or changes anything.

Usage (from the repo root):
    .venv/Scripts/python scripts/inventory.py           # checklist preview
    .venv/Scripts/python scripts/inventory.py --json    # full detail as JSON

Reads HA_URL and HA_TOKEN from the .env file in the repo root.
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict
import json
from pathlib import Path
import sys

import aiohttp

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "custom_components" / "homemind"))

from catalog import (  # noqa: E402
    DeviceProfile,
    EntityProfile,
    classify_entity,
    sort_profiles,
)


def load_env() -> dict[str, str]:
    env_file = ROOT / ".env"
    if not env_file.exists():
        sys.exit("No .env file found. Copy .env.example to .env and fill it in.")
    values: dict[str, str] = {}
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip().strip('"').strip("'")
    for key in ("HA_URL", "HA_TOKEN"):
        if not values.get(key) or "paste-your" in values[key]:
            sys.exit(f"{key} is missing from .env")
    return values


class HAClient:
    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.msg_id = 0

    async def call(self, msg_type: str) -> object:
        self.msg_id += 1
        await self.ws.send_json({"id": self.msg_id, "type": msg_type})
        while True:
            msg = await self.ws.receive_json()
            if msg.get("id") == self.msg_id:
                if not msg.get("success"):
                    raise RuntimeError(f"{msg_type} failed: {msg.get('error')}")
                return msg["result"]


async def fetch(url: str, token: str) -> dict[str, object]:
    ws_url = url.rstrip("/").replace("http", "ws", 1) + "/api/websocket"
    async with aiohttp.ClientSession() as session, session.ws_connect(ws_url) as ws:
        hello = await ws.receive_json()
        await ws.send_json({"type": "auth", "access_token": token})
        auth = await ws.receive_json()
        if auth.get("type") != "auth_ok":
            sys.exit("Home Assistant rejected the token (auth_invalid).")
        client = HAClient(ws)
        return {
            "ha_version": hello.get("ha_version"),
            "devices": await client.call("config/device_registry/list"),
            "entities": await client.call("config/entity_registry/list"),
            "areas": await client.call("config/area_registry/list"),
            "states": await client.call("get_states"),
        }


def build_profiles(data: dict) -> list[DeviceProfile]:
    areas = {a["area_id"]: a["name"] for a in data["areas"]}
    states = {s["entity_id"]: s for s in data["states"]}
    by_device: dict[str, list[dict]] = {}
    for ent in data["entities"]:
        if ent.get("device_id"):
            by_device.setdefault(ent["device_id"], []).append(ent)

    profiles: list[DeviceProfile] = []
    for dev in data["devices"]:
        if dev.get("disabled_by") or dev.get("entry_type") == "service":
            continue
        if any(ident[0] == "homemind" for ident in dev.get("identifiers", [])):
            continue
        entities: list[EntityProfile] = []
        for ent in by_device.get(dev["id"], []):
            if ent.get("disabled_by") or ent.get("entity_category") in (
                "diagnostic",
                "config",
            ):
                continue
            attrs = states.get(ent["entity_id"], {}).get("attributes", {})
            domain = ent["entity_id"].split(".", 1)[0]
            device_class = attrs.get("device_class")
            unit = attrs.get("unit_of_measurement")
            state_class = attrs.get("state_class")
            kind = classify_entity(domain, device_class, unit, state_class)
            if kind is None:
                continue
            entities.append(
                EntityProfile(
                    entity_id=ent["entity_id"],
                    name=attrs.get("friendly_name") or ent["entity_id"],
                    domain=domain,
                    kind=kind,
                    device_class=device_class,
                    unit=unit,
                    state_class=state_class,
                    primary=not ent.get("original_name"),
                )
            )
        if not entities:
            continue
        profiles.append(
            DeviceProfile(
                device_id=dev["id"],
                name=dev.get("name_by_user") or dev.get("name") or dev["id"],
                area=areas.get(dev.get("area_id")),
                manufacturer=dev.get("manufacturer"),
                model=dev.get("model"),
                entities=entities,
            )
        )
    return sort_profiles(profiles)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print full JSON")
    args = parser.parse_args()

    env = load_env()
    data = asyncio.run(fetch(env["HA_URL"], env["HA_TOKEN"]))
    profiles = build_profiles(data)

    if args.json:
        print(json.dumps([asdict(p) for p in profiles], indent=2))
        return

    suggested = sum(p.suggested for p in profiles)
    entities = sum(len(p.entities) for p in profiles)
    print(f"Home Assistant {data['ha_version']}")
    print(
        f"{len(data['devices'])} devices in registry -> {len(profiles)} learnable, "
        f"{entities} learnable entities, {suggested} pre-ticked\n"
    )
    for p in profiles:
        print(f"[{'x' if p.suggested else ' '}] {p.label}")


if __name__ == "__main__":
    main()
