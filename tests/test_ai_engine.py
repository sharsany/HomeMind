"""Tests for the AI engine steps and client."""

from __future__ import annotations

import aiohttp
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
)

from custom_components.homemind.ai_client import (
    AIBadResponse,
    AIClient,
    AIInvalidAuth,
)
from custom_components.homemind.const import (
    CONF_AI_API_KEY,
    CONF_AI_MODEL,
    CONF_AI_PROVIDER,
    CONF_AI_URL,
    CONF_ANALYSIS_FREQUENCY,
    CONF_DEVICES,
    CONF_HISTORY_DAYS,
    DOMAIN,
)

URL = "http://ai.test:8000/v1"
MODELS = {"object": "list", "data": [{"id": "qwen-test"}, {"id": "other-model"}]}


def _reply(text: str) -> dict:
    return {
        "model": "qwen-test",
        "choices": [{"message": {"role": "assistant", "content": text}}],
        "usage": {"prompt_tokens": 10, "completion_tokens": 2},
    }


def _motion_device(hass: HomeAssistant) -> str:
    source = MockConfigEntry(domain="test")
    source.add_to_hass(hass)
    device = dr.async_get(hass).async_get_or_create(
        config_entry_id=source.entry_id, identifiers={("test", "m")}, name="Motion"
    )
    er.async_get(hass).async_get_or_create(
        "binary_sensor",
        "test",
        "m",
        device_id=device.id,
        config_entry=source,
        original_device_class="motion",
    )
    return device.id


async def _to_ai_step(hass: HomeAssistant) -> dict:
    device = _motion_device(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_DEVICES: [device]}
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HISTORY_DAYS: 14, CONF_ANALYSIS_FREQUENCY: "daily"}
    )


async def test_setup_with_local_engine(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Local server: list models, pick one, test chat, save."""
    aioclient_mock.get(f"{URL}/models", json=MODELS)
    aioclient_mock.post(f"{URL}/chat/completions", json=_reply("<think>hm</think>OK"))

    result = await _to_ai_step(hass)
    assert result["step_id"] == "ai_provider"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_PROVIDER: "openai_compatible"}
    )
    assert result["step_id"] == "ai_connection"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_URL: URL + "/"}
    )
    assert result["step_id"] == "ai_model"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_MODEL: "qwen-test"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_AI_URL] == URL  # trailing slash removed
    assert result["options"][CONF_AI_MODEL] == "qwen-test"
    assert result["options"][CONF_AI_API_KEY] == ""
    await hass.async_block_till_done(wait_background_tasks=True)

    state = hass.states.get("sensor.homemind_ai_engine")
    assert state.state == "qwen-test"
    assert state.attributes["provider"] == "openai_compatible"
    assert CONF_AI_API_KEY not in state.attributes


async def test_cannot_connect(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """An unreachable server shows an error and stays on the step."""
    aioclient_mock.get(f"{URL}/models", exc=aiohttp.ClientConnectionError("refused"))

    result = await _to_ai_step(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_PROVIDER: "openai_compatible"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_URL: URL}
    )
    assert result["step_id"] == "ai_connection"
    assert result["errors"] == {"base": "cannot_connect"}
    assert "refused" in result["description_placeholders"]["error"]


async def test_cloud_engine_needs_key_and_manual_model(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Perplexity: key required; no /models, so the model is typed."""
    base = "https://api.perplexity.ai"
    aioclient_mock.get(f"{base}/models", status=404)
    aioclient_mock.post(f"{base}/chat/completions", json=_reply("OK"))

    result = await _to_ai_step(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_PROVIDER: "perplexity"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_URL: base}
    )
    assert result["errors"] == {CONF_AI_API_KEY: "api_key_required"}

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_URL: base, CONF_AI_API_KEY: "pplx-secret"}
    )
    assert result["step_id"] == "ai_model_manual"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_MODEL: "sonar"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["options"][CONF_AI_API_KEY] == "pplx-secret"
    # The key is sent as a bearer token.
    _, _, _, headers = aioclient_mock.mock_calls[-1]
    assert headers["Authorization"] == "Bearer pplx-secret"


async def test_model_test_failure(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """A model the server rejects is reported, not saved."""
    aioclient_mock.get(f"{URL}/models", json=MODELS)
    aioclient_mock.post(
        f"{URL}/chat/completions", status=400, text='{"error":"model not found"}'
    )

    result = await _to_ai_step(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_PROVIDER: "openai_compatible"}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_URL: URL}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_AI_MODEL: "typo-model"}
    )
    assert result["step_id"] == "ai_model"
    assert result["errors"] == {"base": "model_not_found"}


async def test_options_change_model_keeps_key(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """Configure > AI engine: a blank key keeps the saved one."""
    base = "https://api.x.ai/v1"
    aioclient_mock.get(
        f"{base}/models", json={"data": [{"id": "grok-a"}, {"id": "grok-b"}]}
    )
    aioclient_mock.post(f"{base}/chat/completions", json=_reply("OK"))
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DOMAIN,
        options={
            CONF_DEVICES: [],
            CONF_HISTORY_DAYS: 14,
            CONF_ANALYSIS_FREQUENCY: "daily",
            CONF_AI_PROVIDER: "xai",
            CONF_AI_URL: base,
            CONF_AI_API_KEY: "xai-saved",
            CONF_AI_MODEL: "grok-a",
        },
    )
    entry.add_to_hass(hass)
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {"next_step_id": "ai_provider"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_AI_PROVIDER: "xai"}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_AI_URL: base}
    )
    result = await hass.config_entries.options.async_configure(
        result["flow_id"], {CONF_AI_MODEL: "grok-b"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entry.options[CONF_AI_API_KEY] == "xai-saved"
    assert entry.options[CONF_AI_MODEL] == "grok-b"
    assert entry.options[CONF_HISTORY_DAYS] == 14
    assert hass.states.get("sensor.homemind_ai_engine").state == "grok-b"


async def test_client_errors(
    hass: HomeAssistant, aioclient_mock: AiohttpClientMocker
) -> None:
    """The client maps HTTP problems to clear errors."""
    from homeassistant.helpers.aiohttp_client import async_get_clientsession

    session = async_get_clientsession(hass)
    aioclient_mock.post(f"{URL}/chat/completions", status=401)
    with pytest.raises(AIInvalidAuth):
        await AIClient(session, URL, "bad", "m").async_test()

    aioclient_mock.clear_requests()
    aioclient_mock.post(f"{URL}/chat/completions", json={"nope": 1})
    with pytest.raises(AIBadResponse):
        await AIClient(session, URL, None, "m").async_test()
