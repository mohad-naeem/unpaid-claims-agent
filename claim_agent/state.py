"""Graph state. One CallState per claim follow-up, keyed by its own thread_id."""

from __future__ import annotations

import operator
from dataclasses import dataclass
from datetime import date
from typing import Annotated, TypedDict

from .channel import PayerChannel
from .config import Settings
from .llm import LLMClient
from .schemas import (
    CallNote,
    CallNoteDraft,
    CallOutcome,
    Claim,
    Contradiction,
    EscalationReason,
    FactField,
    NextAction,
    RejectedFact,
    SecurityFlag,
    Turn,
    VerifiedFact,
)


class CallState(TypedDict):
    # inputs, set once
    claim: Claim
    as_of: date
    # conversation
    transcript: Annotated[list[Turn], operator.add]
    agent_turns: int
    last_reply_index: int | None
    no_answer_streak: int
    payer_unresponsive: bool
    reply_flagged: bool
    # evidence
    facts: Annotated[list[VerifiedFact], operator.add]
    rejected_facts: Annotated[list[RejectedFact], operator.add]
    contradictions: list[Contradiction]
    clarifying: FactField | None
    security_flags: Annotated[list[SecurityFlag], operator.add]
    # routing
    ask_counts: dict[str, int]
    next_action: NextAction | None
    route_reason: str
    targets: list[FactField]
    hit_max_turns: bool
    llm_failures: int
    stop_requested: bool  # a person pressed "End call" in the app
    # outcome
    missing_fields: list[FactField]
    escalation_reasons: list[EscalationReason]
    escalation_details: list[str]
    call_outcome: CallOutcome | None
    note_attempts: int
    llm_unavailable: bool
    note_give_up: bool
    draft: CallNoteDraft | None
    note_feedback: list[str]
    note_validation_errors: Annotated[list[str], operator.add]
    note: CallNote | None
    errors: Annotated[list[str], operator.add]
    events: Annotated[list[str], operator.add]


def initial_state(claim: Claim, as_of: date) -> CallState:
    return CallState(
        claim=claim,
        as_of=as_of,
        transcript=[],
        agent_turns=0,
        last_reply_index=None,
        no_answer_streak=0,
        payer_unresponsive=False,
        reply_flagged=False,
        facts=[],
        rejected_facts=[],
        contradictions=[],
        clarifying=None,
        security_flags=[],
        ask_counts={},
        next_action=None,
        route_reason="",
        targets=[],
        hit_max_turns=False,
        llm_failures=0,
        stop_requested=False,
        missing_fields=[],
        escalation_reasons=[],
        escalation_details=[],
        call_outcome=None,
        note_attempts=0,
        llm_unavailable=False,
        note_give_up=False,
        draft=None,
        note_feedback=[],
        note_validation_errors=[],
        note=None,
        errors=[],
        events=[],
    )


@dataclass
class Deps:
    """Run-time dependencies, passed as LangGraph context (never stored in state).

    payer=None means a person plays the payer through LangGraph interrupts.
    """

    llm: LLMClient
    payer: PayerChannel | None
    settings: Settings
