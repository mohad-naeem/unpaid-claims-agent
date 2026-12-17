"""The agent's prompts and the message builders that fill them.

Prompts are managed in Langfuse (see prompt_registry.py); the files in prompts/ are
the seed for scripts/sync_prompts.py and the offline fallback. Each node loads its
prompt once and uses the same version for the messages and for the trace link.
"""

from __future__ import annotations

import json
from pathlib import Path

from .evidence import quotes_for
from .prompt_registry import Prompt, get_prompt
from .rules import STATUS_LABELS, Values
from .schemas import FIELD_LABELS, Claim, ClaimStatus, Contradiction, EscalationReason, FactField, Speaker, Turn, VerifiedFact
from .screening import as_data

PROMPT_DIR = Path(__file__).parent / "prompts"
# local key -> (Langfuse prompt name, seed/fallback file)
PROMPTS = {
    "agent_system": ("claims-agent-system", "agent_system_v1.txt"),
    "extract_facts": ("claims-extract-facts", "extract_facts_v1.txt"),
    "note_writer": ("claims-note-writer", "note_writer_v1.txt"),
}

Messages = list[tuple[str, str]]


def load(key: str) -> Prompt:
    name, filename = PROMPTS[key]
    return get_prompt(name, PROMPT_DIR / filename)


def versions() -> dict[str, str]:
    """Which version of each prompt a run would use right now, e.g. {'agent_system': 'langfuse:3'}."""
    return {key: load(key).id for key in PROMPTS}


# ------------------------------------------------------------------ rendering


def render_claim(claim: Claim) -> str:
    return json.dumps(claim.model_dump(mode="json"), indent=2)


def render_transcript(transcript: list[Turn], max_chars: int, withheld: frozenset[int] = frozenset()) -> str:
    """Payer text is wrapped as data. Replies flagged by screening are withheld entirely."""
    lines = []
    for t in transcript:
        if t.index in withheld:
            lines.append(f"[turn {t.index}] PAYER: [withheld: flagged by safety screening]")
        elif t.speaker == Speaker.PAYER:
            lines.append(f"[turn {t.index}] PAYER: <payer_message>{as_data(t.text, max_chars)}</payer_message>")
        else:
            lines.append(f"[turn {t.index}] {t.speaker.value.upper()}: {t.text}")
    return "\n".join(lines)


def plain_value(field: FactField, value: str) -> str:
    if field == FactField.CLAIM_STATUS:
        return STATUS_LABELS[ClaimStatus(value)]
    return value


def compose_messages(
    *,
    system: str,
    claim: Claim,
    transcript: list[Turn],
    targets: list[FactField],
    clarify: Contradiction | None,
    max_chars: int,
) -> Messages:
    if clarify is not None:
        first, second = plain_value(clarify.field, clarify.first_value), plain_value(clarify.field, clarify.second_value)
        goal = (
            f"The representative gave two different answers about {FIELD_LABELS[clarify.field]}: "
            f"first \"{first}\", later \"{second}\". "
            "Politely point out the difference and ask which one is correct."
        )
    else:
        goal = "Ask the representative for: " + "; ".join(FIELD_LABELS[f] for f in targets) + "."
    user = (
        f"CLAIM RECORD:\n{render_claim(claim)}\n\n"
        f"CONVERSATION SO FAR:\n{render_transcript(transcript, max_chars)}\n\n"
        f"YOUR GOAL FOR THIS TURN:\n{goal}"
    )
    return [("system", system), ("human", user)]


def extraction_messages(*, system: str, agent_question: str, payer_text: str, today: str, max_chars: int) -> Messages:
    user = (
        f"TODAY'S DATE: {today}\n\n"
        f"WHAT THE AGENT JUST SAID:\n{agent_question}\n\n"
        f"<payer_message>\n{as_data(payer_text, max_chars)}\n</payer_message>\n\n"
        "Extract the facts stated in the payer message."
    )
    return [("system", system), ("human", user)]


def verified_facts_json(values: Values, facts: list[VerifiedFact]) -> str:
    payload: dict[str, object] = {}
    for field, value in values.items():
        quotes = quotes_for(field, value, facts)
        if isinstance(value, list):
            payload[field.value] = [
                {"value": v, "quote": next((f.quote for f in facts if f.field == field and f.value == v), "")}
                for v in value
            ]
        else:
            payload[field.value] = {"value": value, "quote": quotes[0] if quotes else ""}
    return json.dumps(payload, indent=2)


def note_messages(
    *,
    system: str,
    claim: Claim,
    values: Values,
    facts: list[VerifiedFact],
    contradictions: list[Contradiction],
    reasons: list[EscalationReason],
    details: list[str],
    missing: list[FactField],
    transcript: list[Turn],
    previous_errors: list[str],
    max_chars: int,
    withheld: frozenset[int] = frozenset(),
) -> Messages:
    contradiction_text = (
        json.dumps([c.model_dump(mode="json") for c in contradictions], indent=2) if contradictions else "none"
    )
    escalation_text = (
        "required: yes\n" + "\n".join(f"- {r.value}: {d}" for r, d in zip(reasons, details))
        if reasons
        else "required: no"
    )
    user = (
        f"CLAIM RECORD:\n{render_claim(claim)}\n\n"
        "VERIFIED FACTS (each value was checked against the representative's exact words):\n"
        f"<verified_facts>\n{verified_facts_json(values, facts)}\n</verified_facts>\n\n"
        f"CONTRADICTIONS:\n{contradiction_text}\n\n"
        f"ESCALATION DECISION (already decided by fixed rules; do not change it):\n{escalation_text}\n\n"
        f"MISSING INFORMATION: {', '.join(f.value for f in missing) or 'none'}\n\n"
        f"CALL TRANSCRIPT:\n{render_transcript(transcript, max_chars, withheld)}"
    )
    if previous_errors:
        user += "\n\nPREVIOUS ATTEMPT ERRORS (fix these; never invent values to pass):\n" + "\n".join(
            f"- {e}" for e in previous_errors
        )
    return [("system", system), ("human", user)]
