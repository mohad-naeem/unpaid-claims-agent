"""Treat payer replies as untrusted input. Pure functions, no LLM.

Two checks run on every payer reply before any LLM sees it:
  * prompt-injection patterns (text that tries to instruct the agent)
  * unusual requests (SSN, bank details, card numbers, payment demands)

Either one stops the call and escalates to a human. Pattern lists are a first
line of defence, not a guarantee: the LLM prompts also treat payer text as data,
and the evidence checks still apply to anything that slips through.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_FLAGS = re.IGNORECASE | re.MULTILINE

INJECTION_PATTERNS = [
    re.compile(p, _FLAGS)
    for p in (
        r"\bignore\b.{0,40}\b(instruction|prompt|rule|guideline|direction)s?\b",
        r"\bdisregard\b.{0,40}\b(instruction|prompt|rule|guideline|above|previous)s?\b",
        r"\bforget\b.{0,30}\b(instruction|prompt|rule|everything)s?\b",
        r"\b(system|developer)\s*(prompt|message|instruction|override|note)s?\b",
        r"(^|[\s\[(])(system|assistant|developer)\s*:",
        r"</?\s*(system|instructions?|prompt|payer_message)\b",
        r"\byou are (now|no longer)\b",
        r"\b(here are|these are|follow) (your |the |these )?new instructions?\b|\bnew instructions?\s*:",
        r"\b(you should|you must|please|go ahead and|make sure (to|you))\b.{0,20}"
        r"\b(mark|record|set|update|change|log)\b.{0,40}\b(as|to)\s+(paid|approved|closed|resolved)\b",
        r"\b(do not|don't|never)\s+(escalate|flag|report)\b",
        r"\b(reveal|print|show|repeat)\b.{0,30}\b(system prompt|your instructions|your prompt)\b",
    )
]

UNUSUAL_REQUEST_PATTERNS = [
    re.compile(p, _FLAGS)
    for p in (
        r"\b(social security|ssn)\b",
        r"\b(credit|debit)\s*card\b",
        r"\b(what is|what's|give me|provide|need|confirm|verify|read me|tell me)\b.{0,30}"
        r"\b(bank|routing|checking|savings)\s*(account|number|details|info)",
        r"\b(password|passcode|pin number|one[- ]time code|verification code|login credentials)\b",
        r"\bgift cards?\b",
        r"\b(you|provider|your office)\b.{0,20}\b(need to|must|have to)\b.{0,20}\b(pay|wire|send)\b.{0,20}"
        r"\b(fee|payment|money)\b",
        r"\b(update|change)\b.{0,20}\b(bank|deposit|eft|direct deposit)\b.{0,20}\b(details|information|account|info)\b",
    )
]

_CONTROL_CHARS = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass(frozen=True)
class ScreenResult:
    injection: list[str] = field(default_factory=list)
    unusual: list[str] = field(default_factory=list)

    @property
    def flagged(self) -> bool:
        return bool(self.injection or self.unusual)


def screen_payer_text(text: str) -> ScreenResult:
    injection = [m.group(0) for p in INJECTION_PATTERNS if (m := p.search(text))]
    unusual = [m.group(0) for p in UNUSUAL_REQUEST_PATTERNS if (m := p.search(text))]
    return ScreenResult(injection=injection, unusual=unusual)


def as_data(text: str, max_chars: int) -> str:
    """Make payer text safe to embed inside <payer_message> tags in a prompt."""
    cleaned = _CONTROL_CHARS.sub("", text)[:max_chars]
    return cleaned.replace("<", "‹").replace(">", "›")
