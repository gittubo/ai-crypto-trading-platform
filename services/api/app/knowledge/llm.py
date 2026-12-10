"""LLM access for knowledge extraction, behind a provider interface (ADR 0003 D5).

The model only ever returns data validated against a schema; it has no tools and no
access to anything but the prompt. Callers must treat every output as an untrusted
proposal (claims are verified against the source text before they are stored).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final, Literal, Protocol

from pydantic import BaseModel

from app.core.config import Settings

PROVIDER_ANTHROPIC: Final = "anthropic"
FALLBACK_BETA: Final = "server-side-fallback-2026-07-01"
MAX_OUTPUT_TOKENS: Final = 16_000

Effort = Literal["low", "medium", "high"]


class LLMTransientError(Exception):
    """Rate limit, overload, timeout or network failure: retry later."""


class LLMPermanentError(Exception):
    """Bad request, authentication or permission failure: retrying will not help."""


@dataclass(frozen=True, slots=True)
class LLMResult[T: BaseModel]:
    parsed: T | None  # None when the model refused or was cut off
    served_model: str  # the model that actually answered (may be a fallback)
    stop_reason: str | None
    input_tokens: int
    output_tokens: int
    request_id: str | None


class StructuredLLM(Protocol):
    @property
    def provider(self) -> str: ...

    @property
    def model(self) -> str:
        """The configured (requested) model identifier."""
        ...

    async def parse[T: BaseModel](
        self, *, system: str, user: str, schema: type[T]
    ) -> LLMResult[T]: ...


class AnthropicLLM:
    """Claude via the official SDK with structured outputs (schema-constrained JSON).

    Server-side refusal fallback is on: if the configured model declines, the API retries
    on a fallback model inside the same call, and ``served_model`` records which one
    answered. The SDK retries transient failures itself (max_retries).
    """

    def __init__(self, *, api_key: str, model: str, effort: Effort, timeout: float = 300.0) -> None:
        from anthropic import AsyncAnthropic

        self._client = AsyncAnthropic(api_key=api_key, timeout=timeout, max_retries=3)
        self._model = model
        self._effort = effort

    @property
    def provider(self) -> str:
        return PROVIDER_ANTHROPIC

    @property
    def model(self) -> str:
        return self._model

    async def parse[T: BaseModel](self, *, system: str, user: str, schema: type[T]) -> LLMResult[T]:
        import anthropic

        try:
            response = await self._client.beta.messages.parse(
                model=self._model,
                max_tokens=MAX_OUTPUT_TOKENS,
                system=system,
                messages=[{"role": "user", "content": user}],
                output_format=schema,
                output_config={"effort": self._effort},
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except (
            anthropic.RateLimitError,
            anthropic.InternalServerError,
            anthropic.APIConnectionError,  # includes timeouts
        ) as exc:
            raise LLMTransientError(type(exc).__name__) from exc
        except anthropic.APIStatusError as exc:
            if exc.status_code in (408, 409, 429) or exc.status_code >= 500:
                raise LLMTransientError(f"HTTP {exc.status_code}") from exc
            raise LLMPermanentError(f"HTTP {exc.status_code}: {exc.message}") from exc

        complete = response.stop_reason not in ("refusal", "max_tokens")
        return LLMResult(
            parsed=response.parsed_output if complete else None,
            served_model=response.model,
            stop_reason=response.stop_reason,
            input_tokens=response.usage.input_tokens,
            output_tokens=response.usage.output_tokens,
            request_id=response._request_id,
        )


def build_llm(
    provider: str, *, model: str | None, api_key: str | None, effort: Effort
) -> StructuredLLM | None:
    if provider == "none":
        return None
    if provider == PROVIDER_ANTHROPIC:
        if not model or not api_key:
            raise ValueError("anthropic provider needs a model and an API key")
        return AnthropicLLM(api_key=api_key, model=model, effort=effort)
    raise ValueError(f"unknown LLM provider {provider!r}")


def llm_from_settings(settings: Settings) -> StructuredLLM | None:
    key = settings.anthropic_api_key
    return build_llm(
        settings.llm_provider.value,
        model=settings.anthropic_model,
        api_key=key.get_secret_value() if key is not None else None,
        effort=settings.llm_effort.value,
    )
