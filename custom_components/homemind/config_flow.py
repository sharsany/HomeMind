"""Setup wizard and options for HomeMind."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)
import voluptuous as vol

from .ai_client import PROVIDERS, AIClient, AIError
from .catalog import DeviceProfile
from .const import (
    AI_PROVIDER_NONE,
    ANALYSIS_FREQUENCIES,
    CONF_AI_API_KEY,
    CONF_AI_MODEL,
    CONF_AI_PROVIDER,
    CONF_AI_URL,
    CONF_ANALYSIS_FREQUENCY,
    CONF_DASHBOARD,
    CONF_DEVICES,
    CONF_HISTORY_DAYS,
    CONF_MAX_SUGGESTIONS,
    DEFAULT_ANALYSIS_FREQUENCY,
    DEFAULT_DASHBOARD,
    DEFAULT_HISTORY_DAYS,
    DEFAULT_MAX_SUGGESTIONS,
    DOMAIN,
    MAX_HISTORY_DAYS,
    MIN_HISTORY_DAYS,
    MOST_SUGGESTIONS,
    NAME,
)
from .discovery import discover_devices

_LOGGER = logging.getLogger(__name__)


# ---------------------------------------------------------------- schemas


def _devices_schema(profiles: list[DeviceProfile], selected: list[str]) -> vol.Schema:
    """A checkbox for every discovered device."""
    known = {p.device_id for p in profiles}
    return vol.Schema(
        {
            vol.Required(
                CONF_DEVICES, default=[d for d in selected if d in known]
            ): SelectSelector(
                SelectSelectorConfig(
                    options=[
                        SelectOptionDict(value=p.device_id, label=p.label)
                        for p in profiles
                    ],
                    multiple=True,
                    mode=SelectSelectorMode.LIST,
                )
            ),
        }
    )


def _learning_schema(
    history_days: int, frequency: str, max_suggestions: int, dashboard: bool
) -> vol.Schema:
    """How HomeMind learns, and whether it adds a dashboard."""
    return vol.Schema(
        {
            vol.Required(CONF_HISTORY_DAYS, default=history_days): NumberSelector(
                NumberSelectorConfig(
                    min=MIN_HISTORY_DAYS,
                    max=MAX_HISTORY_DAYS,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                    unit_of_measurement="days",
                )
            ),
            vol.Required(CONF_ANALYSIS_FREQUENCY, default=frequency): SelectSelector(
                SelectSelectorConfig(
                    options=list(ANALYSIS_FREQUENCIES),
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_ANALYSIS_FREQUENCY,
                )
            ),
            vol.Required(CONF_MAX_SUGGESTIONS, default=max_suggestions): NumberSelector(
                NumberSelectorConfig(
                    min=1,
                    max=MOST_SUGGESTIONS,
                    step=1,
                    mode=NumberSelectorMode.BOX,
                )
            ),
            vol.Required(CONF_DASHBOARD, default=dashboard): BooleanSelector(),
        }
    )


def _learning_options(user_input: dict[str, Any]) -> dict[str, Any]:
    return {
        CONF_HISTORY_DAYS: int(user_input[CONF_HISTORY_DAYS]),
        CONF_ANALYSIS_FREQUENCY: user_input[CONF_ANALYSIS_FREQUENCY],
        CONF_MAX_SUGGESTIONS: int(user_input[CONF_MAX_SUGGESTIONS]),
        CONF_DASHBOARD: bool(user_input[CONF_DASHBOARD]),
    }


# ---------------------------------------------------------------- AI steps


class AIEngineSteps:
    """AI engine steps shared by the setup wizard and the options flow.

    provider -> connection (URL, key; lists models) -> model (test chat).
    """

    hass: HomeAssistant
    _ai: dict[str, Any]
    _ai_models: list[str]

    def _ai_current(self) -> dict[str, Any]:
        """Saved AI settings (empty during first setup)."""
        return {}

    async def _async_ai_done(self, ai_options: dict[str, Any]) -> ConfigFlowResult:
        raise NotImplementedError

    async def async_step_ai_provider(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pick the kind of AI engine, or set it up later."""
        current = self._ai_current()
        if user_input is not None:
            provider = user_input[CONF_AI_PROVIDER]
            if provider == AI_PROVIDER_NONE:
                return await self._async_ai_done({CONF_AI_PROVIDER: AI_PROVIDER_NONE})
            self._ai = {CONF_AI_PROVIDER: provider}
            return await self.async_step_ai_connection()

        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="ai_provider",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_AI_PROVIDER,
                        default=current.get(CONF_AI_PROVIDER, "openai_compatible"),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[*PROVIDERS, AI_PROVIDER_NONE],
                            mode=SelectSelectorMode.LIST,
                            translation_key=CONF_AI_PROVIDER,
                        )
                    )
                }
            ),
        )

    async def async_step_ai_connection(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Address and API key; fetch the model list to check them."""
        provider = self._ai[CONF_AI_PROVIDER]
        preset = PROVIDERS[provider]
        current = self._ai_current()
        same_provider = current.get(CONF_AI_PROVIDER) == provider
        errors: dict[str, str] = {}
        placeholders = {"error": ""}

        if user_input is not None:
            url = user_input[CONF_AI_URL].strip().rstrip("/")
            key = (user_input.get(CONF_AI_API_KEY) or "").strip()
            if not key and same_provider:
                key = current.get(CONF_AI_API_KEY, "")  # blank = keep saved key
            if preset["key"] and not key:
                errors[CONF_AI_API_KEY] = "api_key_required"
            else:
                client = AIClient(async_get_clientsession(self.hass), url, key)
                try:
                    self._ai_models = await client.async_list_models()
                except AIError as err:
                    _LOGGER.debug("AI engine check failed: %s", err)
                    errors["base"] = err.reason
                    placeholders["error"] = str(err)
                else:
                    self._ai.update({CONF_AI_URL: url, CONF_AI_API_KEY: key})
                    return await self.async_step_ai_model()

        default_url = (
            current.get(CONF_AI_URL, preset["url"]) if same_provider else preset["url"]
        )
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="ai_connection",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_AI_URL, default=default_url): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.URL)
                    ),
                    vol.Optional(CONF_AI_API_KEY): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    ),
                }
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    async def async_step_ai_model(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose the model and send a test message."""
        errors: dict[str, str] = {}
        placeholders = {"error": "", "model_count": str(len(self._ai_models))}

        if user_input is not None:
            model = user_input[CONF_AI_MODEL].strip()
            client = AIClient(
                async_get_clientsession(self.hass),
                self._ai[CONF_AI_URL],
                self._ai[CONF_AI_API_KEY],
                model,
                timeout=60,
            )
            try:
                result = await client.async_test()
            except AIError as err:
                _LOGGER.debug("AI engine test failed: %s", err)
                errors["base"] = err.reason
                placeholders["error"] = str(err)
            else:
                _LOGGER.info(
                    "AI engine test passed: %s replied %r", result.model, result.text
                )
                return await self._async_ai_done({**self._ai, CONF_AI_MODEL: model})

        current = self._ai_current()
        default = current.get(CONF_AI_MODEL) or (
            self._ai_models[0] if self._ai_models else ""
        )
        if self._ai_models:
            field: Any = SelectSelector(
                SelectSelectorConfig(
                    options=self._ai_models,
                    custom_value=True,
                    mode=SelectSelectorMode.DROPDOWN,
                )
            )
        else:
            field = TextSelector()
        return self.async_show_form(  # type: ignore[attr-defined]
            step_id="ai_model" if self._ai_models else "ai_model_manual",
            data_schema=vol.Schema(
                {vol.Required(CONF_AI_MODEL, default=default): field}
            ),
            errors=errors,
            description_placeholders=placeholders,
        )

    # The manual-entry form posts back to its own step id.
    async def async_step_ai_model_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Same as ai_model, for engines that don't list their models."""
        return await self.async_step_ai_model(user_input)


# ---------------------------------------------------------------- setup


class HomeMindConfigFlow(AIEngineSteps, ConfigFlow, domain=DOMAIN):
    """First-time setup: devices, learning settings, then the AI engine."""

    VERSION = 1

    def __init__(self) -> None:
        """Initialize the flow."""
        self._devices: list[str] = []
        self._learning: dict[str, Any] = {}
        self._ai: dict[str, Any] = {}
        self._ai_models: list[str] = []

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: choose which devices HomeMind learns from."""
        await self.async_set_unique_id(DOMAIN)
        self._abort_if_unique_id_configured()

        profiles = discover_devices(self.hass)
        if not profiles:
            return self.async_abort(reason="no_devices")

        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_DEVICES]:
                self._devices = user_input[CONF_DEVICES]
                return await self.async_step_learning()
            errors["base"] = "no_selection"

        suggested = [p.device_id for p in profiles if p.suggested]
        return self.async_show_form(
            step_id="user",
            data_schema=_devices_schema(profiles, self._devices or suggested),
            errors=errors,
            description_placeholders={
                "device_count": str(len(profiles)),
                "suggested_count": str(len(suggested)),
            },
        )

    async def async_step_learning(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2: how much history to use and how often to analyze."""
        if user_input is not None:
            self._learning = _learning_options(user_input)
            return await self.async_step_ai_provider()
        return self.async_show_form(
            step_id="learning",
            data_schema=_learning_schema(
                DEFAULT_HISTORY_DAYS,
                DEFAULT_ANALYSIS_FREQUENCY,
                DEFAULT_MAX_SUGGESTIONS,
                DEFAULT_DASHBOARD,
            ),
            description_placeholders={"device_count": str(len(self._devices))},
        )

    async def _async_ai_done(self, ai_options: dict[str, Any]) -> ConfigFlowResult:
        """Step 3 finished: create the entry."""
        return self.async_create_entry(
            title=NAME,
            data={},
            options={CONF_DEVICES: self._devices, **self._learning, **ai_options},
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow."""
        return HomeMindOptionsFlow()


# ---------------------------------------------------------------- options


class HomeMindOptionsFlow(AIEngineSteps, OptionsFlow):
    """Configure: change devices and learning settings, or the AI engine."""

    def __init__(self) -> None:
        """Initialize the options flow."""
        self._devices: list[str] = []
        self._ai: dict[str, Any] = {}
        self._ai_models: list[str] = []

    def _ai_current(self) -> dict[str, Any]:
        return dict(self.config_entry.options)

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose what to change."""
        return self.async_show_menu(
            step_id="init", menu_options=["devices", "ai_provider"]
        )

    async def async_step_devices(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Device checklist."""
        profiles = discover_devices(self.hass)
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input[CONF_DEVICES]:
                self._devices = user_input[CONF_DEVICES]
                return await self.async_step_learning()
            errors["base"] = "no_selection"

        current = self.config_entry.options.get(CONF_DEVICES, [])
        return self.async_show_form(
            step_id="devices",
            data_schema=_devices_schema(profiles, self._devices or current),
            errors=errors,
            description_placeholders={"device_count": str(len(profiles))},
        )

    async def async_step_learning(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Learning settings."""
        if user_input is not None:
            return self.async_create_entry(
                data={
                    **self.config_entry.options,
                    CONF_DEVICES: self._devices,
                    **_learning_options(user_input),
                }
            )
        options = self.config_entry.options
        return self.async_show_form(
            step_id="learning",
            data_schema=_learning_schema(
                int(options.get(CONF_HISTORY_DAYS, DEFAULT_HISTORY_DAYS)),
                options.get(CONF_ANALYSIS_FREQUENCY, DEFAULT_ANALYSIS_FREQUENCY),
                int(options.get(CONF_MAX_SUGGESTIONS, DEFAULT_MAX_SUGGESTIONS)),
                bool(options.get(CONF_DASHBOARD, DEFAULT_DASHBOARD)),
            ),
            description_placeholders={"device_count": str(len(self._devices))},
        )

    async def _async_ai_done(self, ai_options: dict[str, Any]) -> ConfigFlowResult:
        """Save the AI settings, replacing the old ones."""
        options = {
            k: v
            for k, v in self.config_entry.options.items()
            if k not in (CONF_AI_PROVIDER, CONF_AI_URL, CONF_AI_API_KEY, CONF_AI_MODEL)
        }
        return self.async_create_entry(data={**options, **ai_options})
