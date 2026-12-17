"""A follow-up call that a person can watch and steer, one graph step at a time.

The Streamlit app drives calls through this class. Each step() runs exactly one graph
node (LangGraph's interrupt_after="*"), and LangGraph saves the state after every node,
so a person can:

* pause between any two steps and resume later (nothing runs while paused)
* step through the call one node at a time
* take over the payer's side mid-call and hand it back to the simulator: the payer is
  passed in as LangGraph context on every step, never stored in state
* end the call early: the agent stops asking and writes the note from what it verified

The graph, the rules and the checks are the same ones run_follow_up uses.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from datetime import date
from typing import Literal

from langgraph.types import Command

from .channel import PayerChannel
from .config import Settings
from .llm import LLMClient
from .observability import Tracing
from .runner import call_config, graph, new_thread_id
from .schemas import CallNote, Claim, NextAction, Speaker
from .state import CallState, Deps, initial_state

PayerMode = Literal["simulated", "human"]
Status = Literal["not_started", "ready", "waiting_for_payer", "done"]

# The agent is about to speak or listen: ending the call skips straight to the wrap-up.
_CONVERSATION_STEPS = frozenset({"compose_question", "payer_respond", "nudge_payer"})
# The agent is still processing a reply it already has: ending the call lets that finish,
# so nothing the payer already said is lost.
_PROCESSING_STEPS = frozenset({"screen_reply", "extract_facts", "update_ledger", "route"})
LLM_STEPS = frozenset({"extract_facts", "compose_question", "draft_note"})
STOP_REASON = "a person ended the call from the app"


@dataclass(frozen=True)
class StepRecord:
    node: str  # the graph node that ran
    seconds: float
    events: tuple[str, ...]  # decision-log lines the step added
    payer_mode: PayerMode
    paused_for_payer: bool = False  # the step stopped to wait for a person's reply


class CallSession:
    def __init__(
        self,
        claim: Claim,
        *,
        llm: LLMClient,
        settings: Settings,
        simulator: PayerChannel | None = None,
        payer_mode: PayerMode = "simulated",
        as_of: date | None = None,
        tracing: Tracing | None = None,
        tags: list[str] | None = None,
    ) -> None:
        if payer_mode == "simulated" and simulator is None:
            raise ValueError("a simulated payer needs a simulator")
        self.claim = claim
        self.llm = llm
        self.settings = settings
        self.simulator = simulator
        self._payer_mode: PayerMode = payer_mode
        self.as_of = as_of or date.today()
        self.thread_id = new_thread_id(claim.claim_id)
        # One call runs as many graph invocations, so the trace id is pinned to the thread.
        self.tracing = tracing or Tracing.start(trace_seed=self.thread_id)
        self.tracing.extra_tags.extend(tags or [])
        self._app = graph()
        self.config = call_config(self.thread_id, claim, self._deps(), self.tracing, payer_mode)
        # LangGraph's recursion_limit counts steps per invocation, and every step here is
        # its own invocation, so the same backstop is enforced across the whole call.
        self.max_steps: int = self.config["recursion_limit"]
        self.steps: list[StepRecord] = []
        self._started = False
        self._recorded = False
        self._simulator_behind = False  # a person typed payer replies the simulator has not seen

    # ------------------------------------------------------------------ queries

    def _snapshot(self):
        return self._app.get_state(self.config)

    @property
    def state(self) -> CallState:
        return self._snapshot().values if self._started else {}  # type: ignore[return-value]

    @property
    def next_node(self) -> str | None:
        if not self._started:
            return "start_call"
        nxt = self._snapshot().next
        return nxt[0] if nxt else None

    @property
    def status(self) -> Status:
        if not self._started:
            return "not_started"
        snap = self._snapshot()
        if not snap.next:
            return "done"
        if snap.interrupts and self._payer_mode == "human":
            return "waiting_for_payer"
        return "ready"

    @property
    def done(self) -> bool:
        return self.status == "done"

    @property
    def payer_mode(self) -> PayerMode:
        return self._payer_mode

    @property
    def stop_requested(self) -> bool:
        return bool(self.state.get("stop_requested"))

    @property
    def note(self) -> CallNote | None:
        return self.state.get("note")

    @property
    def pending_agent_message(self) -> str | None:
        """What the agent just said, when the call is waiting for a person's reply."""
        if self.status != "waiting_for_payer":
            return None
        return next((t.text for t in reversed(self.state["transcript"]) if t.speaker == Speaker.AGENT), None)

    @property
    def trace_url(self) -> str | None:
        return self.tracing.trace_url()

    @property
    def elapsed_seconds(self) -> float:
        return sum(s.seconds for s in self.steps)

    @property
    def llm_calls(self) -> int:
        """Agent LLM calls so far (the simulated payer's own calls are not counted)."""
        return sum(1 for s in self.steps if s.node in LLM_STEPS)

    # ----------------------------------------------------------------- controls

    def _deps(self) -> Deps:
        payer = self.simulator if self._payer_mode == "simulated" else None
        return Deps(llm=self.llm, payer=payer, settings=self.settings)

    def set_payer_mode(self, mode: PayerMode) -> None:
        """Switch who plays the payer. Takes effect at the next payer turn, or at once if
        the call is waiting for a person's reply."""
        if mode == "simulated" and self.simulator is None:
            raise ValueError("this call has no simulated payer")
        self._payer_mode = mode

    def _catch_up_simulator(self) -> None:
        """Give the simulator what was actually said, minus the agent message it is about to get."""
        sync = getattr(self.simulator, "sync_history", None)
        if not (self._simulator_behind and sync):
            return
        said = [(t.speaker.value, t.text) for t in self.state["transcript"] if t.speaker != Speaker.SYSTEM]
        if said and said[-1][0] == Speaker.AGENT.value:
            said = said[:-1]
        sync(said)
        self._simulator_behind = False

    def step(self, reply: str | None = None) -> StepRecord | None:
        """Run exactly one graph node. Returns None if the call is already over.

        When the call is waiting for a person's reply, pass it as `reply` ("" = no answer).
        """
        status = self.status
        if status == "done":
            return None
        if status == "waiting_for_payer":
            if reply is None:
                raise RuntimeError("the call is waiting for the payer's reply")
            payload = Command(resume=reply)
        elif reply is not None:
            raise RuntimeError("the call is not waiting for a payer reply")
        else:
            # Simulated payer while an earlier human-mode pause is pending: re-running
            # payer_respond with the simulator in context answers it.
            payload = initial_state(self.claim, self.as_of) if status == "not_started" else None
        if len(self.steps) >= self.max_steps:
            raise RuntimeError(f"step limit of {self.max_steps} reached; the call was stopped")

        node = self.next_node or ""
        if node == "payer_respond" and self._payer_mode == "simulated":
            self._catch_up_simulator()
        events_before = len(self.state.get("events", []))
        config = {**self.config, "run_name": f"step {len(self.steps) + 1:02d}: {node}"}
        ran: list[str] = []
        started = time.monotonic()
        for update in self._app.stream(
            payload, config, context=self._deps(), stream_mode="updates", interrupt_after="*"
        ):
            ran += [name for name in update if not name.startswith("__")]
        self._started = True
        if reply is not None:
            self._simulator_behind = True
        record = StepRecord(
            node=ran[0] if ran else node,
            seconds=time.monotonic() - started,
            events=tuple(self.state.get("events", [])[events_before:]),
            payer_mode=self._payer_mode,
            paused_for_payer=not ran,
        )
        self.steps.append(record)
        if self.done and not self._recorded:
            note = self.note
            if note is not None:
                self.tracing.record_outcome(note)
            self.tracing.flush()
            self._recorded = True
        return record

    def run_to_end(self, replies: list[str] | None = None) -> CallNote | None:
        """Run without pausing (tests, scripts). Human replies are taken from `replies`."""
        pending = list(replies or [])
        while not self.done:
            if self.status == "waiting_for_payer":
                self.step(pending.pop(0) if pending else "")
            else:
                self.step()
        return self.note

    def request_stop(self) -> str:
        """End the call early. The agent finishes processing any reply it already has, says
        goodbye, and writes the note from verified facts (escalated if anything is missing).
        Keep stepping (or run_to_end) afterwards to let it wrap up."""
        status = self.status
        if status == "not_started":
            return "The call has not started."
        if status == "done":
            return "The call is already over."
        if self.stop_requested:
            return "Already ending the call."
        node = self.next_node
        if node in _CONVERSATION_STEPS:
            self._app.update_state(
                self.config,
                {
                    "stop_requested": True,
                    "next_action": NextAction.END_CALL,
                    "route_reason": STOP_REASON,
                    "events": [f"operator: {STOP_REASON}; skipping to the wrap-up"],
                },
                as_node="route",  # as if routing had decided to end the call
            )
            return "Ending the call now. The agent will write the note from what it has."
        if node in _PROCESSING_STEPS:
            last = next((s.node for s in reversed(self.steps) if not s.paused_for_payer), None)
            self._app.update_state(
                self.config,
                {"stop_requested": True, "events": [f"operator: {STOP_REASON}; finishing the current reply first"]},
                as_node=last,
            )
            return "Ending the call after the agent finishes the reply it is reading."
        return "The agent is already wrapping up the call."
