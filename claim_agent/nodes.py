"""LangGraph nodes. Each node does one thing and returns a partial state update.

LLM nodes:            extract_facts, compose_question, draft_note
I/O node:             payer_respond (simulator, or a human via interrupt)
Deterministic nodes:  everything else
"""

from __future__ import annotations

import contextvars
import threading

from langgraph.runtime import Runtime
from langgraph.types import interrupt

from . import prompts, rules
from .evidence import current_values, reconcile, verify_fact
from .llm import LLMUnavailableError, StructuredOutputError
from .schemas import (
    FIELD_LABELS,
    CallNoteDraft,
    EscalationReason,
    NextAction,
    RejectedFact,
    SecurityFlag,
    Speaker,
    Turn,
    TurnExtraction,
    VerifiedFact,
)
from .screening import screen_payer_text
from .state import CallState, Deps
from .verification import build_note, unsupported_details, verify_draft

MAX_AGENT_MESSAGE_CHARS = 600


def _turn(state: CallState, speaker: Speaker, text: str) -> Turn:
    return Turn(index=len(state["transcript"]), speaker=speaker, text=text)


def _last(state: CallState, speaker: Speaker) -> Turn | None:
    return next((t for t in reversed(state["transcript"]) if t.speaker == speaker), None)


def _values(state: CallState):
    return current_values(state["facts"], state["contradictions"])


def _call_with_timeout(fn, arg: str, timeout: float):
    """Run a blocking payer call with a hard timeout.

    Copies the context so the simulator's LLM call stays nested in the same trace.
    A timed-out call keeps running in a daemon thread; its late reply is ignored.
    """
    box: dict = {}
    ctx = contextvars.copy_context()

    def run() -> None:
        try:
            box["value"] = ctx.run(fn, arg)
        except BaseException as exc:  # noqa: BLE001 - re-raised below
            box["error"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout)
    if worker.is_alive():
        raise TimeoutError(f"no reply within {timeout:g}s")
    if "error" in box:
        raise box["error"]
    return box.get("value")


# ------------------------------------------------------------------- the call


def start_call(state: CallState, runtime: Runtime[Deps]) -> dict:
    """Opening line from a template: identifies the claim, asks for status. No LLM."""
    c = state["claim"]
    text = (
        f"Hi, this is the billing office at {c.provider_name}, NPI {c.provider_npi}. I'm calling about a claim "
        f"for member ID {c.member_id}, patient {c.patient_name}, date of birth {c.patient_dob.isoformat()}, "
        f"date of service {c.date_of_service.isoformat()}, billed amount ${c.billed_amount:,.2f}, "
        f"our claim number {c.claim_id}. Can you tell me the current status of this claim?"
    )
    return {
        "transcript": [_turn(state, Speaker.AGENT, text)],
        "agent_turns": 1,
        "events": ["start_call: opening message from template"],
    }


def payer_respond(state: CallState, runtime: Runtime[Deps]) -> dict:
    """Send the last agent message down the payer channel and record the reply."""
    agent_msg = _last(state, Speaker.AGENT)
    assert agent_msg is not None
    payer = runtime.context.payer
    error = None
    if payer is None:
        reply = interrupt({"claim_id": state["claim"].claim_id, "agent_message": agent_msg.text})
    else:
        try:
            reply = _call_with_timeout(payer.respond, agent_msg.text, runtime.context.settings.payer_timeout_s)
        except Exception as exc:  # timeouts, dropped connections: treated as no answer
            reply, error = None, f"{type(exc).__name__}: {exc}"
    reply = "" if reply is None else str(reply).strip()

    if not reply:
        streak = state["no_answer_streak"] + 1
        unresponsive = streak > runtime.context.settings.max_payer_retries
        note = "[no response from payer]" + (f" ({error})" if error else "")
        return {
            "transcript": [_turn(state, Speaker.SYSTEM, note)],
            "no_answer_streak": streak,
            "payer_unresponsive": unresponsive,
            "last_reply_index": None,
            "errors": [error] if error else [],
            "events": [f"payer_respond: no answer ({streak} in a row){'; giving up' if unresponsive else ''}"],
        }
    turn = _turn(state, Speaker.PAYER, reply)
    return {
        "transcript": [turn],
        "no_answer_streak": 0,
        "last_reply_index": turn.index,
        "events": [f"payer_respond: reply at turn {turn.index}"],
    }


def nudge_payer(state: CallState, runtime: Runtime[Deps]) -> dict:
    """Deterministic 'are you still there?'. Bounded by max_payer_retries."""
    text = f"Hello, are you still there? I'm calling about claim {state['claim'].claim_id}."
    return {"transcript": [_turn(state, Speaker.AGENT, text)], "events": ["nudge_payer"]}


def screen_reply(state: CallState, runtime: Runtime[Deps]) -> dict:
    """Untrusted-input check on the payer reply before any LLM reads it."""
    idx = state["last_reply_index"]
    assert idx is not None
    result = screen_payer_text(state["transcript"][idx].text)
    flags = [SecurityFlag(kind="prompt_injection", turn_index=idx, matched=m) for m in result.injection]
    flags += [SecurityFlag(kind="unusual_request", turn_index=idx, matched=m) for m in result.unusual]
    return {
        "security_flags": flags,
        "reply_flagged": bool(flags),
        "events": [f"screen_reply: {'FLAGGED ' + str([f.matched for f in flags]) if flags else 'clean'}"],
    }


def extract_facts(state: CallState, runtime: Runtime[Deps]) -> dict:
    """LLM proposes facts with quotes; deterministic checks keep only supported ones."""
    deps = runtime.context
    idx = state["last_reply_index"]
    assert idx is not None
    reply = state["transcript"][idx]
    question = next(
        (t.text for t in reversed(state["transcript"][:idx]) if t.speaker == Speaker.AGENT), ""
    )
    prompt = prompts.load("extract_facts")
    messages = prompts.extraction_messages(
        system=prompt.text,
        agent_question=question,
        payer_text=reply.text,
        today=state["as_of"].isoformat(),
        max_chars=deps.settings.max_reply_chars,
    )
    try:
        out = deps.llm.structured(
            TurnExtraction, messages, run_name="extract_facts", metadata=prompt.trace_metadata()
        )
    except (StructuredOutputError, LLMUnavailableError) as exc:
        return {
            "llm_failures": state["llm_failures"] + 1,
            "errors": [f"extract_facts: {type(exc).__name__}: {exc}"],
            "events": ["extract_facts: LLM failed; no facts taken from this reply"],
        }
    verified: list[VerifiedFact] = []
    rejected: list[RejectedFact] = []
    for fact in out.facts:
        checked = verify_fact(fact, reply.text, idx)
        (verified if isinstance(checked, VerifiedFact) else rejected).append(checked)  # type: ignore[arg-type]
    return {
        "facts": verified,
        "rejected_facts": rejected,
        "events": [f"extract_facts: {len(verified)} verified, {len(rejected)} rejected"],
    }


def update_ledger(state: CallState, runtime: Runtime[Deps]) -> dict:
    """Detect contradictions between this reply and earlier ones; settle clarifications."""
    idx = state["last_reply_index"]
    prior = [f for f in state["facts"] if f.turn_index != idx]
    new = [f for f in state["facts"] if f.turn_index == idx]
    contradictions = reconcile(prior, new, state["contradictions"], state["clarifying"])
    opened = len(contradictions) - len(state["contradictions"])
    return {
        "contradictions": contradictions,
        "clarifying": None,
        "events": [f"update_ledger: {opened} new contradiction(s)"],
    }


def route(state: CallState, runtime: Runtime[Deps]) -> dict:
    """Deterministic decision: ask, clarify, or end the call. Recorded for tracing."""
    decision = rules.decide_next(
        values=_values(state),
        contradictions=state["contradictions"],
        security_flags=state["security_flags"],
        payer_unresponsive=state["payer_unresponsive"],
        agent_turns=state["agent_turns"],
        llm_failures=state["llm_failures"],
        ask_counts=state["ask_counts"],
        settings=runtime.context.settings,
        stop_requested=state["stop_requested"],
    )
    update: dict = {
        "next_action": decision.action,
        "route_reason": decision.reason,
        "targets": list(decision.targets),
        "hit_max_turns": state["hit_max_turns"] or decision.hit_max_turns,
        "events": [f"route -> {decision.action.value}: {decision.reason}"],
    }
    if decision.action == NextAction.ASK:
        idx = state["last_reply_index"]
        payer_asked_us = idx is not None and "?" in state["transcript"][idx].text
        if payer_asked_us:
            # This turn mostly answers the rep's question, so it does not use up the ask
            # budget. max_turns still bounds a rep who only asks questions.
            update["events"].append("route: payer asked a question; ask budget not charged")
        else:
            counts = dict(state["ask_counts"])
            for f in decision.targets:
                counts[f.value] = counts.get(f.value, 0) + 1
            update["ask_counts"] = counts
    elif decision.action == NextAction.CLARIFY and decision.clarify is not None:
        target = decision.clarify
        update["contradictions"] = [
            c.model_copy(update={"clarification_asked": True}) if c == target else c
            for c in state["contradictions"]
        ]
        update["clarifying"] = target.field
    return update


def compose_question(state: CallState, runtime: Runtime[Deps]) -> dict:
    """LLM phrases the next question. Falls back to a template if the LLM fails."""
    deps = runtime.context
    clarify = None
    if state["clarifying"] is not None:
        clarify = next(
            (c for c in state["contradictions"] if c.field == state["clarifying"] and not c.resolved), None
        )
    prompt = prompts.load("agent_system")
    messages = prompts.compose_messages(
        system=prompt.text,
        claim=state["claim"],
        transcript=state["transcript"],
        targets=state["targets"],
        clarify=clarify,
        max_chars=deps.settings.max_reply_chars,
    )
    failures = state["llm_failures"]
    errors: list[str] = []
    try:
        text = deps.llm.text(messages, run_name="compose_question", metadata=prompt.trace_metadata())
        text = text.strip().strip('"').strip()[:MAX_AGENT_MESSAGE_CHARS]
    except LLMUnavailableError as exc:
        text, failures = "", failures + 1
        errors.append(f"compose_question: {exc}")
    source = "llm"
    if text:
        problems = unsupported_details(text, values=_values(state), transcript=state["transcript"], claim=state["claim"])
        if problems:
            errors.append(f"compose_question: LLM question rejected ({'; '.join(problems)})")
            text = ""
    if not text:
        source = "template"
        if clarify is not None:
            first = prompts.plain_value(clarify.field, clarify.first_value)
            second = prompts.plain_value(clarify.field, clarify.second_value)
            text = (
                f"Earlier I heard \"{first}\" and then \"{second}\" for "
                f"{FIELD_LABELS[clarify.field]}. Which one is correct?"
            )
        else:
            text = "Could you tell me " + " and ".join(FIELD_LABELS[f] for f in state["targets"]) + "?"
    return {
        "transcript": [_turn(state, Speaker.AGENT, text)],
        "agent_turns": state["agent_turns"] + 1,
        "llm_failures": failures,
        "errors": errors,
        "events": [f"compose_question ({source}): asked for {[f.value for f in state['targets']]}"],
    }


def end_call(state: CallState, runtime: Runtime[Deps]) -> dict:
    """Closing line from a template, unless nobody is on the line."""
    if state["payer_unresponsive"]:
        return {"events": ["end_call: payer unresponsive; no closing line"]}
    if state["security_flags"]:
        text = "I'm not able to help with that request. A colleague will follow up on this claim. Goodbye."
    elif state["stop_requested"]:
        text = "I have to end the call here. We'll follow up on this claim separately. Thank you, goodbye."
    else:
        text = "Thank you, that's everything I needed for today. Goodbye."
    return {"transcript": [_turn(state, Speaker.AGENT, text)], "events": ["end_call"]}


# ------------------------------------------------------------------ the note


def assess_outcome(state: CallState, runtime: Runtime[Deps]) -> dict:
    """Apply the escalation rules. The LLM never decides escalation."""
    settings = runtime.context.settings
    values = _values(state)
    missing = rules.missing_fields(values)
    found = rules.escalations(
        values=values,
        missing=missing,
        contradictions=state["contradictions"],
        security_flags=state["security_flags"],
        payer_unresponsive=state["payer_unresponsive"],
        hit_max_turns=state["hit_max_turns"],
        llm_failures=state["llm_failures"],
        claim=state["claim"],
        as_of=state["as_of"],
        settings=settings,
        stopped_by_operator=state["stop_requested"],
    )
    reasons = [r for r, _ in found]
    return {
        "missing_fields": missing,
        "escalation_reasons": reasons,
        "escalation_details": [d for _, d in found],
        "call_outcome": rules.outcome_for(reasons),
        "events": [f"assess_outcome: escalate={bool(reasons)} reasons={[r.value for r in reasons]}"],
    }


def draft_note(state: CallState, runtime: Runtime[Deps]) -> dict:
    """One LLM attempt at the structured note. Retries are graph edges, not hidden loops."""
    deps = runtime.context
    attempt = state["note_attempts"] + 1
    prompt = prompts.load("note_writer")
    messages = prompts.note_messages(
        system=prompt.text,
        claim=state["claim"],
        values=_values(state),
        facts=state["facts"],
        contradictions=state["contradictions"],
        reasons=state["escalation_reasons"],
        details=state["escalation_details"],
        missing=state["missing_fields"],
        transcript=state["transcript"],
        previous_errors=state["note_feedback"],
        max_chars=deps.settings.max_reply_chars,
        withheld=frozenset(f.turn_index for f in state["security_flags"]),
    )
    meta = {**prompt.trace_metadata(), "attempt": attempt}
    try:
        draft = deps.llm.structured(CallNoteDraft, messages, run_name="draft_note", metadata=meta)
    except StructuredOutputError as exc:
        error = f"attempt {attempt}: output failed schema validation: {str(exc)[:500]}"
        return {
            "note_attempts": attempt,
            "draft": None,
            "note_feedback": [f"Your output did not match the required schema: {str(exc)[:500]}"],
            "note_validation_errors": [error],
            "events": [f"draft_note: {error}"],
        }
    except LLMUnavailableError as exc:
        return {
            "note_attempts": attempt,
            "draft": None,
            "llm_unavailable": True,
            "errors": [f"draft_note: {exc}"],
            "events": ["draft_note: LLM unavailable; going to fallback note"],
        }
    return {"note_attempts": attempt, "draft": draft, "events": [f"draft_note: attempt {attempt} parsed"]}


def _note_inputs(state: CallState, runtime: Runtime[Deps]) -> dict:
    return dict(
        claim=state["claim"],
        values=_values(state),
        facts=state["facts"],
        contradictions=state["contradictions"],
        missing=state["missing_fields"],
        outcome=state["call_outcome"],
        rejected_count=len(state["rejected_facts"]),
        agent_turns=state["agent_turns"],
        model=runtime.context.llm.model_name,
        prompt_versions=prompts.versions(),
    )


def validate_note(state: CallState, runtime: Runtime[Deps]) -> dict:
    """Deterministic check of the draft against verified facts and the transcript."""
    draft = state["draft"]
    out_of_attempts = state["note_attempts"] >= runtime.context.settings.max_note_attempts
    give_up = state["llm_unavailable"] or out_of_attempts
    if draft is None:
        return {"note_give_up": give_up, "events": [f"validate_note: no draft (give_up={give_up})"]}
    errors = verify_draft(draft, values=_values(state), transcript=state["transcript"], claim=state["claim"])
    if errors:
        tagged = [f"attempt {state['note_attempts']}: {e}" for e in errors]
        return {
            "draft": None,
            "note_feedback": errors,
            "note_validation_errors": tagged,
            "note_give_up": give_up,
            "events": [f"validate_note: {len(errors)} problem(s); draft rejected (give_up={give_up})"],
        }
    note = build_note(
        draft=draft,
        reasons=state["escalation_reasons"],
        details=state["escalation_details"],
        generated_by="llm",
        **_note_inputs(state, runtime),
    )
    return {"note": note, "events": ["validate_note: draft accepted"]}


def fallback_note(state: CallState, runtime: Runtime[Deps]) -> dict:
    """No valid LLM note: build one from verified facts only and escalate."""
    reasons = list(state["escalation_reasons"])
    details = list(state["escalation_details"])
    if EscalationReason.NOTE_VALIDATION_FAILED not in reasons:
        reasons.append(EscalationReason.NOTE_VALIDATION_FAILED)
        details.append(
            "The AI could not produce a note that passed the checks. This note only contains statements "
            "verified against the transcript; please review the call."
        )
    inputs = _note_inputs(state, runtime)
    inputs["outcome"] = rules.outcome_for(reasons)
    note = build_note(draft=None, reasons=reasons, details=details, generated_by="fallback", **inputs)
    return {
        "note": note,
        "escalation_reasons": reasons,
        "escalation_details": details,
        "call_outcome": inputs["outcome"],
        "events": ["fallback_note: built from verified facts; escalated"],
    }
