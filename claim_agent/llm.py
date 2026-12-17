"""LLM port.

The graph depends on the small LLMClient protocol, not on a provider. The real
adapters wrap LangChain chat models (ChatGoogleGenerativeAI for Gemini, the
default, or ChatOpenAI) with native JSON-schema structured outputs, so
Langfuse's LangChain callback records every call (tokens, cost, latency)
without custom instrumentation. LLM_PROVIDER picks the provider. Tests swap
in a fake.
"""

from __future__ import annotations

import os
from typing import Protocol, TypeVar

from pydantic import BaseModel

from .config import DEFAULT_MODELS, PROVIDERS

Messages = list[tuple[str, str]]
M = TypeVar("M", bound=BaseModel)


class StructuredOutputError(Exception):
    """The model answered, but the answer did not parse or failed schema validation."""


class LLMUnavailableError(Exception):
    """The model could not be reached (auth, network, rate limit, timeout after retries)."""


class LLMClient(Protocol):
    model_name: str

    def structured(self, schema: type[M], messages: Messages, *, run_name: str, metadata: dict) -> M: ...

    def text(self, messages: Messages, *, run_name: str, metadata: dict) -> str: ...


def _openai_supports_temperature(model: str) -> bool:
    return not model.startswith(("o1", "o3", "o4", "gpt-5"))


def _looks_like_bad_key(exc: Exception) -> bool:
    # Gemini answers an invalid API key with HTTP 400, not 401.
    text = str(exc).lower()
    return "api key" in text or "api_key" in text


def classify_error(exc: Exception) -> Exception:
    """Map a provider error to StructuredOutputError (bad request or bad output) or
    LLMUnavailableError (auth, quota, network, server). Works for Gemini and OpenAI:
    both LangChain integrations raise langchain_core's standard model errors."""
    from langchain_core.exceptions import ModelError, ModelInvalidRequestError, ModelRefusalError

    detail = f"{type(exc).__name__}: {exc}"
    if isinstance(exc, ModelInvalidRequestError):
        if _looks_like_bad_key(exc):
            return LLMUnavailableError(detail)
        return StructuredOutputError(f"request rejected: {exc}")
    if isinstance(exc, ModelRefusalError):
        return StructuredOutputError(detail)
    if isinstance(exc, ModelError):
        return LLMUnavailableError(detail)
    try:  # raw SDK errors that a LangChain integration did not wrap
        import openai

        if isinstance(exc, openai.BadRequestError):
            return StructuredOutputError(f"request rejected: {exc}")
        if isinstance(exc, openai.APIError):
            return LLMUnavailableError(detail)
    except ImportError:
        pass
    try:
        from google.genai import errors as genai_errors

        if isinstance(exc, genai_errors.APIError):
            if exc.code == 400 and not _looks_like_bad_key(exc):
                return StructuredOutputError(f"request rejected: {exc}")
            return LLMUnavailableError(detail)
    except ImportError:
        pass
    return StructuredOutputError(detail)  # parser errors and anything else raised by LangChain


class LangChainChatLLM:
    """LLMClient over any LangChain chat model.

    Both calls run inside a LangChain chain (not a bare model call). That is what lets
    the Langfuse handler link the generation to the prompt version passed in metadata.
    """

    def __init__(self, chat, model_name: str) -> None:
        from langchain_core.runnables import RunnablePassthrough

        self._chat = chat
        self._text_chain = RunnablePassthrough() | chat
        self._structured: dict[type, object] = {}
        self.model_name = model_name

    def structured(self, schema: type[M], messages: Messages, *, run_name: str, metadata: dict) -> M:
        runnable = self._structured.get(schema)
        if runnable is None:
            # strict=True turns on OpenAI's strict mode; Gemini's json_schema is always strict and ignores it.
            runnable = self._chat.with_structured_output(schema, method="json_schema", strict=True, include_raw=True)
            self._structured[schema] = runnable
        try:
            out = runnable.invoke(messages, config={"run_name": run_name, "metadata": metadata})  # type: ignore[attr-defined]
        except Exception as exc:
            raise classify_error(exc) from exc
        parsed, error = out.get("parsed"), out.get("parsing_error")
        if error is not None or parsed is None:
            raise StructuredOutputError(str(error or "model returned no parsable output"))
        return parsed

    def text(self, messages: Messages, *, run_name: str, metadata: dict) -> str:
        try:
            msg = self._text_chain.invoke(messages, config={"run_name": run_name, "metadata": metadata})
        except Exception as exc:  # any failure here must degrade to the template, never crash the call
            raise LLMUnavailableError(f"{type(exc).__name__}: {exc}") from exc
        return msg.text  # text parts only: no thinking blocks or thought signatures


def make_chat(
    provider: str | None = None,
    model: str | None = None,
    *,
    timeout: float,
    max_retries: int,
    temperature: float | None = 0.0,
    thinking_level: str | None = None,
):
    """A LangChain chat model for the provider. Also used by the payer simulator."""
    if provider is None:
        from .config import Settings

        provider = Settings.from_env().provider
    if provider not in PROVIDERS:
        raise ValueError(f"unknown LLM provider {provider!r}; choose from {sorted(PROVIDERS)}")
    model = model or DEFAULT_MODELS[provider]
    if provider == "gemini":
        from langchain_google_genai import ChatGoogleGenerativeAI

        kwargs: dict = {"model": model, "timeout": timeout, "max_retries": max_retries}
        # Gemini 3+ is tuned for its default temperature, so only older models get ours.
        if temperature is not None and model.startswith(("gemini-1", "gemini-2")):
            kwargs["temperature"] = temperature
        elif thinking_level:  # Gemini 3+ only
            kwargs["thinking_level"] = thinking_level
        return ChatGoogleGenerativeAI(**kwargs)
    from langchain_openai import ChatOpenAI

    kwargs = {"model": model, "timeout": timeout, "max_retries": max_retries}
    if temperature is not None and _openai_supports_temperature(model):
        kwargs["temperature"] = temperature
    return ChatOpenAI(**kwargs)


class GeminiChatLLM(LangChainChatLLM):
    def __init__(
        self,
        model: str,
        *,
        timeout: float,
        max_retries: int,
        temperature: float = 0.0,
        thinking_level: str | None = None,
    ) -> None:
        chat = make_chat(
            "gemini", model, timeout=timeout, max_retries=max_retries, temperature=temperature,
            thinking_level=thinking_level,
        )
        super().__init__(chat, model)


class OpenAIChatLLM(LangChainChatLLM):
    def __init__(self, model: str, *, timeout: float, max_retries: int, temperature: float = 0.0) -> None:
        chat = make_chat("openai", model, timeout=timeout, max_retries=max_retries, temperature=temperature)
        super().__init__(chat, model)


def make_llm(settings) -> LangChainChatLLM:
    """The agent's LLM client for settings.provider and settings.model."""
    if settings.provider == "gemini":
        return GeminiChatLLM(
            settings.model, timeout=settings.llm_timeout_s, max_retries=settings.llm_max_retries,
            thinking_level=settings.thinking_level,
        )
    return OpenAIChatLLM(settings.model, timeout=settings.llm_timeout_s, max_retries=settings.llm_max_retries)


def check_openai_key() -> tuple[bool, str]:
    """Free preflight call (lists models, no tokens). Catches a bad key before a call starts."""
    import openai

    try:
        openai.OpenAI(max_retries=0, timeout=10).models.list()
        return True, "OpenAI key accepted"
    except openai.AuthenticationError:
        return False, "OpenAI rejected the API key (401). Put a valid OPENAI_API_KEY in .env."
    except Exception as exc:
        return False, f"Could not reach OpenAI: {type(exc).__name__}: {exc}"


def check_gemini_key() -> tuple[bool, str]:
    """Free preflight call (lists one model, no tokens). Catches a bad key before a call starts."""
    if not (os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")):
        return False, "No Gemini API key. Put GOOGLE_API_KEY in .env (get one at https://aistudio.google.com/apikey)."
    from google import genai
    from google.genai import errors, types

    try:
        client = genai.Client(http_options=types.HttpOptions(timeout=10_000))
        next(iter(client.models.list(config={"page_size": 1})), None)
        return True, "Gemini key accepted"
    except errors.ClientError as exc:
        if exc.code in (400, 401, 403):
            return False, f"Gemini rejected the API key ({exc.code}). Put a valid GOOGLE_API_KEY in .env."
        return False, f"Could not reach Gemini: {type(exc).__name__}: {exc}"
    except Exception as exc:
        return False, f"Could not reach Gemini: {type(exc).__name__}: {exc}"


def check_llm_key(provider: str) -> tuple[bool, str]:
    return check_gemini_key() if provider == "gemini" else check_openai_key()
