"""Billing business rules. Pure functions, no LLM, no I/O.

* what information a call must collect for each claim status
* which question to ask next, or whether to end the call (routing)
* when a human must step in (escalation)
* standard next steps, built only from verified facts and the claim record
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

from .config import Settings
from .schemas import (
    FIELD_LABELS,
    CallOutcome,
    Claim,
    ClaimStatus,
    Contradiction,
    EscalationReason,
    FactField,
    NextAction,
    SecurityFlag,
    parse_iso_date,
)

Values = dict[FactField, "str | list[str]"]

# What a billing team needs before the call can end, per status. The call
# reference is always last so it is asked for once everything else is known.
REQUIRED_FIELDS: dict[ClaimStatus, tuple[FactField, ...]] = {
    ClaimStatus.UNKNOWN: (FactField.CLAIM_STATUS,),
    ClaimStatus.PAID: (
        FactField.PAID_AMOUNT,
        FactField.PAYMENT_DATE,
        FactField.PAYMENT_REFERENCE,
        FactField.CALL_REFERENCE,
    ),
    ClaimStatus.DENIED: (
        FactField.DENIAL_REASON,
        FactField.DENIAL_CODE,
        FactField.APPEAL_DEADLINE,
        FactField.CALL_REFERENCE,
    ),
    ClaimStatus.PENDING_REVIEW: (FactField.EXPECTED_DECISION_DATE, FactField.CALL_REFERENCE),
    ClaimStatus.PENDING_INFO_REQUESTED: (
        FactField.DOCUMENTS_REQUESTED,
        FactField.SUBMISSION_DEADLINE,
        FactField.CALL_REFERENCE,
    ),
    ClaimStatus.NOT_ON_FILE: (FactField.CALL_REFERENCE,),
}

STATUS_LABELS = {
    ClaimStatus.PAID: "paid",
    ClaimStatus.DENIED: "denied",
    ClaimStatus.PENDING_REVIEW: "pending review",
    ClaimStatus.PENDING_INFO_REQUESTED: "on hold waiting for documents",
    ClaimStatus.NOT_ON_FILE: "not on file with the payer",
    ClaimStatus.UNKNOWN: "unknown",
}


def status_of(values: Values) -> ClaimStatus:
    raw = values.get(FactField.CLAIM_STATUS)
    return ClaimStatus(raw) if isinstance(raw, str) else ClaimStatus.UNKNOWN


def missing_fields(values: Values) -> list[FactField]:
    return [f for f in REQUIRED_FIELDS[status_of(values)] if not values.get(f)]


# ------------------------------------------------------------------- routing


@dataclass(frozen=True)
class RouteDecision:
    action: NextAction
    reason: str
    targets: tuple[FactField, ...] = ()
    clarify: Contradiction | None = None
    hit_max_turns: bool = False


def decide_next(
    *,
    values: Values,
    contradictions: list[Contradiction],
    security_flags: list[SecurityFlag],
    payer_unresponsive: bool,
    agent_turns: int,
    llm_failures: int,
    ask_counts: dict[str, int],
    settings: Settings,
    stop_requested: bool = False,
) -> RouteDecision:
    """Deterministic routing. Order matters: safety first, then limits, then progress."""
    end = NextAction.END_CALL
    if security_flags:
        kinds = sorted({f.kind for f in security_flags})
        return RouteDecision(end, f"payer message flagged ({', '.join(kinds)}); stopping the call")
    if stop_requested:
        return RouteDecision(end, "a person ended the call from the app")
    if payer_unresponsive:
        return RouteDecision(end, "payer did not respond after retries")
    if llm_failures >= settings.max_llm_failures:
        return RouteDecision(end, f"{llm_failures} LLM failures during the call; stopping")

    open_items = [c for c in contradictions if not c.resolved]
    if any(c.clarification_asked for c in open_items):
        return RouteDecision(end, "contradiction still unresolved after asking for clarification")
    if open_items:
        if agent_turns >= settings.max_turns:
            return RouteDecision(end, "maximum turns reached with an open contradiction", hit_max_turns=True)
        c = open_items[0]
        return RouteDecision(
            NextAction.CLARIFY,
            f"payer gave conflicting values for {c.field.value}; asking once to clarify",
            targets=(c.field,),
            clarify=c,
        )

    missing = missing_fields(values)
    if not missing:
        return RouteDecision(end, "all required information collected")
    if agent_turns >= settings.max_turns:
        return RouteDecision(end, f"maximum of {settings.max_turns} turns reached", hit_max_turns=True)

    askable = [f for f in missing if ask_counts.get(f.value, 0) < settings.max_asks_per_field]
    if not askable:
        names = ", ".join(f.value for f in missing)
        return RouteDecision(end, f"payer could not provide after repeated asks: {names}")
    targets = tuple(askable[:2])
    return RouteDecision(NextAction.ASK, "missing: " + ", ".join(f.value for f in missing), targets=targets)


# ---------------------------------------------------------------- escalation


def escalations(
    *,
    values: Values,
    missing: list[FactField],
    contradictions: list[Contradiction],
    security_flags: list[SecurityFlag],
    payer_unresponsive: bool,
    hit_max_turns: bool,
    llm_failures: int,
    claim: Claim,
    as_of: date,
    settings: Settings,
    stopped_by_operator: bool = False,
) -> list[tuple[EscalationReason, str]]:
    """Explicit conditions under which a person must step in. Plain-language details."""
    found: dict[EscalationReason, list[str]] = {}

    def add(reason: EscalationReason, detail: str) -> None:
        found.setdefault(reason, []).append(detail)

    # Details never quote the flagged text: these strings are shown to the note-writing
    # LLM, and quoting would feed the injection back in. The matched text stays in
    # state["security_flags"] for people to read.
    for kind, turn in sorted({(f.kind, f.turn_index) for f in security_flags}):
        if kind == "prompt_injection":
            add(
                EscalationReason.SUSPECTED_PROMPT_INJECTION,
                f"The payer's reply at turn {turn} contained text that tried to instruct the agent. "
                "The call was stopped and nothing from that reply was used. Read the transcript before acting.",
            )
        else:
            add(
                EscalationReason.UNUSUAL_PAYER_REQUEST,
                f"The payer asked for sensitive information or a payment at turn {turn}. "
                "The agent did not provide anything.",
            )
    if payer_unresponsive:
        add(EscalationReason.PAYER_UNRESPONSIVE, "The payer stopped responding. Someone needs to call again.")
    if llm_failures >= settings.max_llm_failures:
        add(EscalationReason.SYSTEM_ERROR, "The agent hit repeated technical errors during the call.")
    for c in contradictions:
        if not c.resolved:
            add(
                EscalationReason.UNRESOLVED_CONTRADICTION,
                f"The representative gave two different answers for {FIELD_LABELS[c.field]}: "
                f"\"{c.first_value}\" (turn {c.first_turn}) and \"{c.second_value}\" (turn {c.second_turn}).",
            )
    if hit_max_turns and missing:
        add(EscalationReason.MAX_TURNS_REACHED, "The call hit the turn limit before everything was collected.")
    if stopped_by_operator and missing:
        add(
            EscalationReason.STOPPED_BY_OPERATOR,
            "A person ended the call from the app before everything was collected.",
        )
    if missing:
        add(
            EscalationReason.REQUIRED_INFO_MISSING,
            "Still unknown: " + "; ".join(FIELD_LABELS[f] for f in missing) + ".",
        )

    status = status_of(values)
    if status == ClaimStatus.DENIED:
        code = values.get(FactField.DENIAL_CODE)
        deadline = values.get(FactField.APPEAL_DEADLINE)
        detail = "The claim was denied" + (f" (code {code})" if code else "")
        detail += ". A person needs to decide whether to appeal or correct and resubmit"
        detail += f", before the appeal deadline of {deadline}." if deadline else "."
        add(EscalationReason.DENIAL_NEEDS_REVIEW, detail)

    for field, label in (
        (FactField.APPEAL_DEADLINE, "The appeal deadline"),
        (FactField.SUBMISSION_DEADLINE, "The deadline to send the requested documents"),
    ):
        raw = values.get(field)
        if isinstance(raw, str):
            days = (parse_iso_date(raw) - as_of).days
            if days <= settings.deadline_warning_days:
                when = f"{days} days away" if days >= 0 else f"{-days} days ago"
                add(EscalationReason.DEADLINE_IMMINENT, f"{label} is {raw} ({when}).")

    if status in (ClaimStatus.NOT_ON_FILE, ClaimStatus.UNKNOWN):
        deadline = claim.timely_filing_deadline
        days_left = (deadline - as_of).days
        if days_left <= settings.timely_filing_warning_days:
            when = f"{days_left} days away" if days_left >= 0 else f"passed {-days_left} days ago"
            add(
                EscalationReason.TIMELY_FILING_RISK,
                f"The payer has no usable record of this claim and the timely filing deadline is {deadline} "
                f"({when}), based on the {claim.timely_filing_limit_days}-day limit in our records.",
            )

    return [(reason, " ".join(details)) for reason, details in found.items()]


def outcome_for(reasons: list[EscalationReason]) -> CallOutcome:
    if {EscalationReason.SUSPECTED_PROMPT_INJECTION, EscalationReason.UNUSUAL_PAYER_REQUEST} & set(reasons):
        return CallOutcome.STOPPED_FOR_SAFETY
    if EscalationReason.PAYER_UNRESPONSIVE in reasons:
        return CallOutcome.PAYER_UNRESPONSIVE
    return CallOutcome.NEEDS_HUMAN if reasons else CallOutcome.COMPLETED


# ------------------------------------------------------------- next steps


def standard_next_steps(
    *,
    values: Values,
    reasons: list[EscalationReason],
    contradictions: list[Contradiction],
    claim: Claim,
) -> list[str]:
    """Deterministic next steps. Only uses verified values and the claim record."""
    steps: list[str] = []
    if reasons:
        steps.append("Human review needed: " + ", ".join(r.value.replace("_", " ") for r in reasons) + ".")
    status = status_of(values)
    v = values.get
    if status == ClaimStatus.PAID:
        parts = [p for p in (v(FactField.PAYMENT_REFERENCE), v(FactField.PAYMENT_DATE)) if p]
        steps.append(
            "Look for the payment in bank deposits and remittances"
            + (f" ({', '.join(parts)})" if parts else "")
            + "; if it is not there, ask the payer to trace or reissue it."
        )
    elif status == ClaimStatus.DENIED:
        deadline = v(FactField.APPEAL_DEADLINE)
        steps.append(
            "Review the denial and decide whether to appeal or correct and resubmit"
            + (f" before {deadline}." if deadline else ".")
        )
    elif status == ClaimStatus.PENDING_REVIEW:
        when = v(FactField.EXPECTED_DECISION_DATE)
        steps.append(f"Check the claim status again after {when}." if when else "Check the claim status again.")
    elif status == ClaimStatus.PENDING_INFO_REQUESTED:
        docs = v(FactField.DOCUMENTS_REQUESTED) or []
        deadline = v(FactField.SUBMISSION_DEADLINE)
        steps.append(
            "Send the requested documents"
            + (f" ({', '.join(docs)})" if docs else "")
            + (f" before {deadline}." if deadline else ".")
        )
    elif status == ClaimStatus.NOT_ON_FILE:
        steps.append(
            "Check the clearinghouse acceptance reports for this claim, then resubmit it before the timely "
            f"filing deadline of {claim.timely_filing_deadline}."
        )
    else:
        steps.append("Call the payer again to get the claim status.")
    if any(c.resolved for c in contradictions):
        steps.append(
            "The representative corrected an earlier answer during the call. Confirm on the payer portal or remittance."
        )
    ref = v(FactField.CALL_REFERENCE)
    if ref:
        steps.append(f"Quote call reference {ref} in any follow-up with the payer.")
    return steps
