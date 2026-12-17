"""Run a claim follow-up: fully automatic (simulated payer) or interactive (a person plays the payer)."""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from datetime import date
from typing import Callable

from langgraph.types import Command

from . import prompts
from .config import ROOT, Settings
from .graph import build_graph
from .observability import Tracing
from .schemas import CallNote, Claim, Turn
from .state import CallState, Deps, initial_state

CLAIMS_PATH = ROOT / "data" / "claims.json"

_GRAPH = None


def graph():
    """Compiled once per process. Each run is isolated by its own thread_id."""
    global _GRAPH
    if _GRAPH is None:
        _GRAPH = build_graph()
    return _GRAPH


def load_claims(path=CLAIMS_PATH) -> dict[str, Claim]:
    rows = json.loads(path.read_text())
    return {row["claim_id"]: Claim.model_validate(row) for row in rows}


def new_thread_id(claim_id: str) -> str:
    return f"{claim_id}-{uuid.uuid4().hex[:8]}"


def call_config(thread_id: str, claim: Claim, deps: Deps, tracing: Tracing, payer_mode: str) -> dict:
    s = deps.settings
    return {
        "configurable": {"thread_id": thread_id},
        "callbacks": tracing.callbacks(),
        "metadata": tracing.metadata(
            claim_id=claim.claim_id,
            thread_id=thread_id,
            settings=s,
            model=deps.llm.model_name,
            prompt_versions=prompts.versions(),
            payer_mode=payer_mode,
        ),
        "run_name": "claim_follow_up",
        # Hard backstop. The explicit counters in state end the call long before this.
        "recursion_limit": 10 * s.max_turns + 6 * s.max_payer_retries + 3 * s.max_note_attempts + 20,
    }


@dataclass
class FollowUpResult:
    thread_id: str
    state: CallState
    trace_id: str | None
    trace_url: str | None

    @property
    def note(self) -> CallNote:
        note = self.state["note"]
        assert note is not None
        return note

    @property
    def transcript(self) -> list[Turn]:
        return self.state["transcript"]


def run_follow_up(
    claim: Claim,
    deps: Deps,
    *,
    as_of: date | None = None,
    tracing: Tracing | None = None,
    payer_mode: str = "simulated",
    on_turn: Callable[[Turn], None] | None = None,
) -> FollowUpResult:
    """Run one complete follow-up call against a PayerChannel. One trace per call."""
    if deps.payer is None:
        raise ValueError("run_follow_up needs a payer channel; use InteractiveSession for a human payer")
    tracing = tracing or Tracing.start()
    thread_id = new_thread_id(claim.claim_id)
    config = call_config(thread_id, claim, deps, tracing, payer_mode)
    app = graph()
    for update in app.stream(
        initial_state(claim, as_of or date.today()), config, context=deps, stream_mode="updates"
    ):
        if on_turn:
            for node_update in update.values():
                if isinstance(node_update, dict):
                    for turn in node_update.get("transcript", []):
                        on_turn(turn)
    state: CallState = app.get_state(config).values  # type: ignore[assignment]
    result = FollowUpResult(thread_id, state, tracing.trace_id, tracing.trace_url())
    if state.get("note") is not None:
        tracing.record_outcome(state["note"])
    tracing.flush()
    return result


class InteractiveSession:
    """A person plays the payer. The graph pauses (LangGraph interrupt) at each payer turn.

    The same Langfuse handler is reused across resumes, so the whole call stays one trace.
    """

    def __init__(self, claim: Claim, deps: Deps, *, as_of: date | None = None, tracing: Tracing | None = None):
        if deps.payer is not None:
            raise ValueError("InteractiveSession expects deps.payer=None")
        self.claim = claim
        self.deps = deps
        self.as_of = as_of or date.today()
        self.tracing = tracing or Tracing.start()
        self.thread_id = new_thread_id(claim.claim_id)
        self.config = call_config(self.thread_id, claim, deps, self.tracing, "human")
        self.pending_message: str | None = None
        self._recorded = False

    def _advance(self, payload) -> str | None:
        out = graph().invoke(payload, self.config, context=self.deps)
        interrupts = out.get("__interrupt__") if isinstance(out, dict) else None
        self.pending_message = interrupts[0].value["agent_message"] if interrupts else None
        if self.pending_message is None and not self._recorded:
            note = self.state.get("note")
            if note is not None:
                self.tracing.record_outcome(note)
            self.tracing.flush()
            self._recorded = True
        return self.pending_message

    def start(self) -> str | None:
        return self._advance(initial_state(self.claim, self.as_of))

    def reply(self, text: str) -> str | None:
        if self.pending_message is None:
            raise RuntimeError("the call is not waiting for a payer reply")
        return self._advance(Command(resume=text))

    @property
    def state(self) -> CallState:
        return graph().get_state(self.config).values  # type: ignore[return-value]

    @property
    def done(self) -> bool:
        return self.pending_message is None and self.state.get("note") is not None

    @property
    def note(self) -> CallNote | None:
        return self.state.get("note")

    @property
    def trace_url(self) -> str | None:
        return self.tracing.trace_url()
