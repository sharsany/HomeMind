"""Constants for HomeMind."""

from __future__ import annotations

from datetime import timedelta
from typing import Final

DOMAIN: Final = "homemind"
NAME: Final = "HomeMind"

# Option keys (stored in config entry options so they can be changed later).
CONF_DEVICES: Final = "devices"
CONF_HISTORY_DAYS: Final = "history_days"
CONF_ANALYSIS_FREQUENCY: Final = "analysis_frequency"
CONF_MAX_SUGGESTIONS: Final = "max_suggestions"
CONF_DASHBOARD: Final = "dashboard"

# AI engine (Phase 2)
CONF_AI_PROVIDER: Final = "ai_provider"
CONF_AI_URL: Final = "ai_url"
CONF_AI_API_KEY: Final = "ai_api_key"
CONF_AI_MODEL: Final = "ai_model"
AI_PROVIDER_NONE: Final = "none"

# "Past data considered"
DEFAULT_HISTORY_DAYS: Final = 14
MIN_HISTORY_DAYS: Final = 1
MAX_HISTORY_DAYS: Final = 90

DEFAULT_MAX_SUGGESTIONS: Final = 10
MOST_SUGGESTIONS: Final = 100
DEFAULT_DASHBOARD: Final = True

# "Frequency of analysis"
ANALYSIS_FREQUENCIES: Final[dict[str, timedelta]] = {
    "hourly": timedelta(hours=1),
    "every_6_hours": timedelta(hours=6),
    "every_12_hours": timedelta(hours=12),
    "daily": timedelta(days=1),
    "weekly": timedelta(weeks=1),
}
DEFAULT_ANALYSIS_FREQUENCY: Final = "daily"


def signal_updated(entry_id: str) -> str:
    """Dispatcher signal sent when HomeMind state changes."""
    return f"{DOMAIN}_{entry_id}_updated"
