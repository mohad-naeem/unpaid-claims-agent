"""The StateGraph: nodes, explicit transitions, and deterministic routing functions.

    START -> start_call -> payer_respond
    payer_respond --reply--> screen_reply
                  --no answer, retries left--> nudge_payer -> payer_respond
                  --unresponsive--> route
    screen_reply  --clean--> extract_facts -> update_ledger -> route
                  --flagged--> route
    route         --ask / clarify--> compose_question -> payer_respond
                  --end_call--> end_call -> assess_outcome -> draft_note -> validate_note
    validate_note --valid--> END
                  --invalid, attempts left--> draft_note
                  --invalid, no attempts left / LLM down--> fallback_note -> END
"""

from __future__ import annotations

from typing import Literal

from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph

from . import nodes, schemas
from .schemas import NextAction
from .state import CallState, Deps

# Types stored in checkpoints (needed for the human-payer mode, which pauses the graph).
_STATE_TYPES = [
    "Claim", "Turn", "VerifiedFact", "RejectedFact", "Contradiction", "SecurityFlag",
    "Evidence", "CallNoteDraft", "CallNote", "ClaimStatus", "FactField", "EscalationReason",
    "CallOutcome", "Speaker", "NextAction",
]


def make_checkpointer() -> InMemorySaver:
    allowed = [(schemas.__name__, name) for name in _STATE_TYPES]
    return InMemorySaver(serde=JsonPlusSerializer(allowed_msgpack_modules=allowed))


# ------------------------------------------------------- routing (no LLM here)


def after_payer(state: CallState) -> Literal["screen_reply", "nudge_payer", "route"]:
    if state["last_reply_index"] is not None:
        return "screen_reply"
    return "route" if state["payer_unresponsive"] else "nudge_payer"


def after_screen(state: CallState) -> Literal["extract_facts", "route"]:
    return "route" if state["reply_flagged"] else "extract_facts"


def after_route(state: CallState) -> Literal["compose_question", "end_call"]:
    return "end_call" if state["next_action"] == NextAction.END_CALL else "compose_question"


def after_validate(state: CallState) -> Literal["done", "draft_note", "fallback_note"]:
    if state["note"] is not None:
        return "done"
    return "fallback_note" if state["note_give_up"] else "draft_note"


def build_graph(checkpointer: InMemorySaver | None = None):
    g = StateGraph(CallState, context_schema=Deps)

    g.add_node("start_call", nodes.start_call)
    g.add_node("payer_respond", nodes.payer_respond)
    g.add_node("nudge_payer", nodes.nudge_payer)
    g.add_node("screen_reply", nodes.screen_reply)
    g.add_node("extract_facts", nodes.extract_facts)
    g.add_node("update_ledger", nodes.update_ledger)
    g.add_node("route", nodes.route)
    g.add_node("compose_question", nodes.compose_question)
    g.add_node("end_call", nodes.end_call)
    g.add_node("assess_outcome", nodes.assess_outcome)
    g.add_node("draft_note", nodes.draft_note)
    g.add_node("validate_note", nodes.validate_note)
    g.add_node("fallback_note", nodes.fallback_note)

    g.add_edge(START, "start_call")
    g.add_edge("start_call", "payer_respond")
    g.add_conditional_edges("payer_respond", after_payer)
    g.add_edge("nudge_payer", "payer_respond")
    g.add_conditional_edges("screen_reply", after_screen)
    g.add_edge("extract_facts", "update_ledger")
    g.add_edge("update_ledger", "route")
    g.add_conditional_edges("route", after_route)
    g.add_edge("compose_question", "payer_respond")
    g.add_edge("end_call", "assess_outcome")
    g.add_edge("assess_outcome", "draft_note")
    g.add_edge("draft_note", "validate_note")
    g.add_conditional_edges(
        "validate_note",
        after_validate,
        {"done": END, "draft_note": "draft_note", "fallback_note": "fallback_note"},
    )
    g.add_edge("fallback_note", END)

    return g.compile(checkpointer=checkpointer or make_checkpointer(), name="claim_follow_up")
