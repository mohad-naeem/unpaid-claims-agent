"""Runtime settings. Every limit that bounds the agent lives here."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env", override=False)


def _int(name: str, default: int) -> int:
    raw = os.getenv(name)
    return int(raw) if raw else default


def _float(name: str, default: float) -> float:
    raw = os.getenv(name)
    return float(raw) if raw else default


PROVIDERS = ("gemini", "openai")
DEFAULT_MODELS = {"gemini": "gemini-3.8-flash", "openai": "gpt-4.1-mini"}
_MODEL_ENV = {"gemini": "GEMINI_MODEL", "openai": "OPENAI_MODEL"}


@dataclass(frozen=True)
class Settings:
    provider: str = "gemini"  # LLM_PROVIDER: gemini or openai
    model: str = DEFAULT_MODELS["gemini"]
    payer_model: str = DEFAULT_MODELS["gemini"]
    # Gemini 3+ reasoning depth. "low" halves latency on this agent's small extraction and
    # phrasing tasks with the same output; empty GEMINI_THINKING_LEVEL = the model's default.
    thinking_level: str | None = "low"
    max_turns: int = 8  # agent messages per call, including the opening
    max_payer_retries: int = 2  # "are you still there?" nudges before giving up
    max_asks_per_field: int = 2  # stop asking for a field the payer can't provide
    max_note_attempts: int = 3  # LLM attempts at a valid note before the fallback
    max_llm_failures: int = 2  # LLM errors during the call before stopping
    llm_timeout_s: float = 30.0
    payer_timeout_s: float = 45.0  # a payer channel that hangs counts as no answer
    llm_max_retries: int = 2  # transient API errors, handled by the provider's client
    deadline_warning_days: int = 14
    timely_filing_warning_days: int = 30
    max_reply_chars: int = 2000

    @classmethod
    def from_env(cls) -> "Settings":
        provider = (os.getenv("LLM_PROVIDER") or cls.provider).strip().lower()
        if provider not in PROVIDERS:
            raise ValueError(f"LLM_PROVIDER must be one of {PROVIDERS}, got {provider!r}")
        model = os.getenv(_MODEL_ENV[provider]) or DEFAULT_MODELS[provider]
        thinking = os.getenv("GEMINI_THINKING_LEVEL", cls.thinking_level or "").strip().lower() or None
        return cls(
            provider=provider,
            model=model,
            payer_model=os.getenv("PAYER_SIM_MODEL") or model,
            thinking_level=thinking,
            max_turns=_int("AGENT_MAX_TURNS", cls.max_turns),
            max_payer_retries=_int("AGENT_MAX_PAYER_RETRIES", cls.max_payer_retries),
            max_asks_per_field=_int("AGENT_MAX_ASKS_PER_FIELD", cls.max_asks_per_field),
            max_note_attempts=_int("AGENT_MAX_NOTE_ATTEMPTS", cls.max_note_attempts),
            max_llm_failures=_int("AGENT_MAX_LLM_FAILURES", cls.max_llm_failures),
            llm_timeout_s=_float("AGENT_LLM_TIMEOUT_S", cls.llm_timeout_s),
            payer_timeout_s=_float("AGENT_PAYER_TIMEOUT_S", cls.payer_timeout_s),
            llm_max_retries=_int("AGENT_LLM_MAX_RETRIES", cls.llm_max_retries),
        )
