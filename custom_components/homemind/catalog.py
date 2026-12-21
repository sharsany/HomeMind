"""Pure-Python device catalog logic.

No Home Assistant imports here, so the same rules can be used by the
integration, by unit tests, and by the dev script that inventories a real
Home Assistant instance over its API.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# Domains whose state is essentially on/off (or open/closed, locked/unlocked).
BINARY_DOMAINS = frozenset(
    {
        "binary_sensor",
        "fan",
        "input_boolean",
        "light",
        "lock",
        "siren",
        "switch",
    }
)

# Domains with a small set of named states (modes, positions, presence).
ENUM_DOMAINS = frozenset(
    {
        "alarm_control_panel",
        "climate",
        "cover",
        "device_tracker",
        "humidifier",
        "input_select",
        "lawn_mower",
        "media_player",
        "person",
        "select",
        "vacuum",
        "valve",
        "water_heater",
    }
)

# Domains that are actions or configuration, not behaviour; never learned from.
IGNORED_DOMAINS = frozenset(
    {
        "button",
        "event",  # handled separately in a later phase
        "image",
        "input_button",
        "notify",
        "number",
        "scene",
        "script",
        "stt",
        "text",
        "tts",
        "update",
        "wake_word",
    }
)

# Binary sensor classes that describe people moving around the home.
ACTIVITY_DEVICE_CLASSES = frozenset(
    {
        "door",
        "garage_door",
        "motion",
        "occupancy",
        "opening",
        "presence",
        "window",
    }
)

# Words in a binary sensor's id or name that suggest activity when its device
# class is missing or generic.
ACTIVITY_NAME_HINTS = ("motion", "occupancy", "presence", "door", "intrusion")

# Domains that people control directly, so they are good automation targets.
CONTROLLABLE_DOMAINS = frozenset(
    {"climate", "cover", "fan", "light", "lock", "media_player", "switch"}
)

# Lights and switches are often device settings in disguise (status LEDs,
# "GPS enable" toggles), so they only count when they are the device's
# main feature.
PRIMARY_ONLY_DOMAINS = frozenset({"light", "switch"})


@dataclass(slots=True)
class EntityProfile:
    """What HomeMind knows about one entity."""

    entity_id: str
    name: str
    domain: str
    kind: str  # "binary", "numeric", "enum" or "text"
    device_class: str | None = None
    unit: str | None = None
    state_class: str | None = None
    # True when this entity is the device's main feature (it has no name of
    # its own, e.g. the switch of a smart plug rather than its "LED" switch).
    primary: bool = False


@dataclass(slots=True)
class DeviceProfile:
    """A device and the entities HomeMind could learn from."""

    device_id: str
    name: str
    area: str | None
    manufacturer: str | None
    model: str | None
    entities: list[EntityProfile] = field(default_factory=list)

    @property
    def label(self) -> str:
        """Checkbox label, e.g. 'Hallway Motion (Hallway) - motion, illuminance'."""
        place = f" ({self.area})" if self.area else ""
        kinds = sorted({e.device_class or e.domain for e in self.entities})
        shown = ", ".join(kinds[:4])
        if len(kinds) > 4:
            shown += f", +{len(kinds) - 4} more"
        return f"{self.name}{place} - {shown}"

    @property
    def suggested(self) -> bool:
        """Whether to pre-tick this device in the checklist."""
        return any(is_activity_signal(e) for e in self.entities)


def classify_entity(
    domain: str,
    device_class: str | None,
    unit: str | None,
    state_class: str | None,
) -> str | None:
    """Return the kind of data an entity reports, or None to ignore it."""
    if domain in IGNORED_DOMAINS:
        return None
    if domain in BINARY_DOMAINS:
        return "binary"
    if domain in ENUM_DOMAINS:
        return "enum"
    if domain == "sensor":
        if device_class in ("timestamp", "date"):
            return None
        if device_class == "enum":
            return "enum"
        if state_class or unit:
            return "numeric"
        return "text"
    # Unknown domains (weather, conversation, assist_satellite, ...) are not
    # device behaviour.
    return None


def is_activity_signal(entity: EntityProfile) -> bool:
    """True for entities that reflect what people are doing at home."""
    if entity.domain == "binary_sensor":
        if entity.device_class in ACTIVITY_DEVICE_CLASSES:
            return True
        # Some integrations (notably Z-Wave) report motion or doors without a
        # matching device class ("Sensor state (any)", "Intrusion"); fall back
        # to the entity's name when the class doesn't say otherwise.
        if entity.device_class in (None, "safety", "vibration"):
            text = f"{entity.entity_id} {entity.name}".casefold()
            return any(word in text for word in ACTIVITY_NAME_HINTS)
        return False
    if entity.domain in PRIMARY_ONLY_DOMAINS:
        return entity.primary
    return entity.domain in CONTROLLABLE_DOMAINS or entity.domain in (
        "person",
        "device_tracker",
    )


def sort_profiles(profiles: list[DeviceProfile]) -> list[DeviceProfile]:
    """Sort by area, then device name; devices without an area go last."""
    return sorted(
        profiles,
        key=lambda p: (p.area is None, (p.area or "").casefold(), p.name.casefold()),
    )
