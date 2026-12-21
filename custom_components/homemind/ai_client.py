"""Client for AI engines that speak the OpenAI chat-completions API.

That covers SGLang, vLLM, LM Studio, LocalAI, Ollama (at /v1), OpenAI,
xAI Grok and Perplexity. No Home Assistant imports, so dev scripts can use
it too; the integration passes in Home Assistant's shared aiohttp session.
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any

import aiohttp

# Provider presets: default base URL and whether an API key is required.
PROVIDERS: dict[str, dict[str, Any]] = {
    "openai_compatible": {"url": "http://192.168.1.100:8000/v1", "key": False},
    "ollama": {"url": "http://localhost:11434/v1", "key": False},
    "xai": {"url": "https://api.x.ai/v1", "key": True},
    "perplexity": {"url": "https://api.perplexity.ai", "key": True},
    "openai": {"url": "https://api.openai.com/v1", "key": True},
}

TEST_PROMPT = "Reply with just the word OK."
_THINK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


class AIError(Exception):
    """Base error; `reason` matches a translation key in the config flow."""

    reason = "unknown"


class AICannotConnect(AIError):
    """Server unreachable."""

    reason = "cannot_connect"


class AITimeout(AIError):
    """Server took too long."""

    reason = "timeout"


class AIInvalidAuth(AIError):
    """API key missing or rejected."""

    reason = "invalid_auth"


class AIModelNotFound(AIError):
    """The model name isn't served there."""

    reason = "model_not_found"


class AIBadResponse(AIError):
    """The server answered, but not in the expected format."""

    reason = "bad_response"


@dataclass(slots=True)
class Usage:
    """Tokens used, as reported by the AI engine, over one or more calls."""

    calls: int = 0
    input: int = 0
    output: int = 0
    reasoning: int = 0  # part of output; not every engine reports it

    def add(self, usage: dict[str, Any]) -> None:
        """Count one reply's `usage` block."""

        def number(source: Any, key: str) -> int:
            value = source.get(key) if isinstance(source, dict) else None
            return value if isinstance(value, int) else 0

        self.calls += 1
        self.input += number(usage, "prompt_tokens")
        self.output += number(usage, "completion_tokens")
        self.reasoning += number(
            usage.get("completion_tokens_details"), "reasoning_tokens"
        ) or number(usage, "reasoning_tokens")

    @property
    def total(self) -> int:
        """Input and output together."""
        return self.input + self.output


@dataclass(slots=True)
class ChatResult:
    """One chat reply."""

    text: str
    model: str
    prompt_tokens: int | None
    completion_tokens: int | None


class AIClient:
    """Talks to one AI engine."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        base_url: str,
        api_key: str | None = None,
        model: str | None = None,
        timeout: float = 120,
        usage: Usage | None = None,
    ) -> None:
        """Initialize the client."""
        self._session = session
        self.base_url = base_url.rstrip("/")
        self._api_key = api_key or None
        self.model = model
        self.usage = usage if usage is not None else Usage()
        self._timeout = aiohttp.ClientTimeout(total=timeout)

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def _request(
        self, method: str, path: str, payload: dict[str, Any] | None = None
    ) -> dict[str, Any]:
        url = f"{self.base_url}{path}"
        try:
            async with self._session.request(
                method,
                url,
                json=payload,
                headers=self._headers(),
                timeout=self._timeout,
            ) as resp:
                if resp.status in (401, 403):
                    raise AIInvalidAuth(f"{resp.status} from {url}")
                if resp.status == 404:
                    raise AIModelNotFound(f"404 from {url}")
                body = await resp.text()
                if resp.status >= 400:
                    # Many servers return 400 for an unknown model name.
                    if "model" in body.casefold() and resp.status in (400, 422):
                        raise AIModelNotFound(body[:300])
                    raise AIBadResponse(f"HTTP {resp.status}: {body[:300]}")
                try:
                    data = await resp.json(content_type=None)
                except ValueError as err:
                    raise AIBadResponse(f"not JSON: {body[:200]}") from err
        except TimeoutError as err:
            raise AITimeout(f"no reply from {url}") from err
        except aiohttp.ClientError as err:
            raise AICannotConnect(f"{url}: {err}") from err
        if not isinstance(data, dict):
            raise AIBadResponse("unexpected JSON shape")
        return data

    async def async_list_models(self) -> list[str]:
        """Model ids the server offers; empty if it has no /models endpoint."""
        try:
            data = await self._request("GET", "/models")
        except (AIModelNotFound, AIBadResponse):
            return []
        return sorted(
            str(m["id"])
            for m in data.get("data", [])
            if isinstance(m, dict) and "id" in m
        )

    async def async_chat(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int = 1024,
        temperature: float = 0.2,
        thinking: bool = True,
    ) -> ChatResult:
        """Send a chat and return the answer text (reasoning removed).

        `thinking=False` asks SGLang and vLLM to skip a model's reasoning.
        Cloud services may refuse the extra field, so only use it locally.
        """
        if not self.model:
            raise AIModelNotFound("no model set")
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": temperature,
        }
        if not thinking:
            payload["chat_template_kwargs"] = {"enable_thinking": False}
        data = await self._request("POST", "/chat/completions", payload)
        usage = data.get("usage") or {}
        self.usage.add(usage)  # also when the answer turns out unusable
        try:
            message = data["choices"][0]["message"]
        except (KeyError, IndexError, TypeError) as err:
            raise AIBadResponse("reply has no choices") from err
        text = _THINK_RE.sub("", message.get("content") or "").strip()
        finish = data["choices"][0].get("finish_reason")
        if not text and finish == "length":
            raise AIBadResponse(
                f"the model used all {max_tokens} tokens thinking and gave no "
                "answer; try a smaller or non-reasoning model"
            )
        return ChatResult(
            text=text,
            model=str(data.get("model") or self.model),
            prompt_tokens=usage.get("prompt_tokens"),
            completion_tokens=usage.get("completion_tokens"),
        )

    async def async_test(self) -> ChatResult:
        """Check the engine answers a tiny prompt.

        Reasoning models may spend tokens thinking, so allow a few hundred.
        """
        result = await self.async_chat(
            [{"role": "user", "content": TEST_PROMPT}], max_tokens=400, temperature=0
        )
        if not result.text:
            raise AIBadResponse("empty reply")
        return result
