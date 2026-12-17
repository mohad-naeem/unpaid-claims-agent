"""Typed domain models.

Shared by the graph, the business rules and the UI. Nothing in this module calls
an LLM or knows about the payer simulator.
"""

from __future__ import annotations

import re
from datetime import date, timedelta
from enum import Enum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_iso_date(value: str) -> date:
    """Parse a strict YYYY-MM-DD string. Raises ValueError otherwise."""
    if not isinstance(value, str) or not _ISO_DATE.match(value):
        raise ValueError(f"{value!r} is not a YYYY-MM-DD date")
    return date.fromisoformat(value)


# --------------------------------------------------------------------------- enums


class ClaimStatus(str, Enum):
    PAID = "paid"
    DENIED = "denied"
    PENDING_REVIEW = "pending_review"
    PENDING_INFO_REQUESTED = "pending_info_requested"
    NOT_ON_FILE = "not_on_file"
    UNKNOWN = "unknown"


class FactField(str, Enum):
    CLAIM_STATUS = "claim_status"
    DENIAL_REASON = "denial_reason"
    DENIAL_CODE = "denial_code"
    PAID_AMOUNT = "paid_amount"
    PAYMENT_DATE = "payment_date"
    PAYMENT_METHOD = "payment_method"
    PAYMENT_REFERENCE = "payment_reference"
    EXPECTED_DECISION_DATE = "expected_decision_date"
    DOCUMENTS_REQUESTED = "documents_requested"
    SUBMISSION_DEADLINE = "submission_deadline"
    APPEAL_DEADLINE = "appeal_deadline"
    CALL_REFERENCE = "call_reference"
    REP_NAME = "rep_name"


DATE_FIELDS = frozenset(
    {
        FactField.PAYMENT_DATE,
        FactField.EXPECTED_DECISION_DATE,
        FactField.SUBMISSION_DEADLINE,
        FactField.APPEAL_DEADLINE,
    }
)
AMOUNT_FIELDS = frozenset({FactField.PAID_AMOUNT})
ID_FIELDS = frozenset({FactField.DENIAL_CODE, FactField.PAYMENT_REFERENCE, FactField.CALL_REFERENCE})
LIST_FIELDS = frozenset({FactField.DOCUMENTS_REQUESTED})
TEXT_FIELDS = frozenset(
    {FactField.DENIAL_REASON, FactField.PAYMENT_METHOD, FactField.REP_NAME, FactField.DOCUMENTS_REQUESTED}
)
# Conflicting values for these fields are a contradiction. Free-text fields are not
# compared because the same reason can be phrased many ways.
CONTRADICTION_FIELDS = frozenset({FactField.CLAIM_STATUS}) | DATE_FIELDS | AMOUNT_FIELDS | ID_FIELDS

# Fields that only make sense for one claim status.
STATUS_FIELD_GROUPS: dict[ClaimStatus, frozenset[FactField]] = {
    ClaimStatus.PAID: frozenset(
        {FactField.PAID_AMOUNT, FactField.PAYMENT_DATE, FactField.PAYMENT_METHOD, FactField.PAYMENT_REFERENCE}
    ),
    ClaimStatus.DENIED: frozenset({FactField.DENIAL_REASON, FactField.DENIAL_CODE, FactField.APPEAL_DEADLINE}),
    ClaimStatus.PENDING_REVIEW: frozenset({FactField.EXPECTED_DECISION_DATE}),
    ClaimStatus.PENDING_INFO_REQUESTED: frozenset({FactField.DOCUMENTS_REQUESTED, FactField.SUBMISSION_DEADLINE}),
}

FIELD_LABELS: dict[FactField, str] = {
    FactField.CLAIM_STATUS: "the current status of the claim",
    FactField.DENIAL_REASON: "the reason the claim was denied",
    FactField.DENIAL_CODE: "the denial reason code",
    FactField.PAID_AMOUNT: "the amount paid",
    FactField.PAYMENT_DATE: "the date the payment was issued",
    FactField.PAYMENT_METHOD: "how the payment was sent (check or EFT)",
    FactField.PAYMENT_REFERENCE: "the check number or EFT trace number",
    FactField.EXPECTED_DECISION_DATE: "the date they expect to finish processing the claim",
    FactField.DOCUMENTS_REQUESTED: "exactly which documents they need from us",
    FactField.SUBMISSION_DEADLINE: "the deadline to send those documents",
    FactField.APPEAL_DEADLINE: "the deadline to file an appeal",
    FactField.CALL_REFERENCE: "a reference number for this call",
    FactField.REP_NAME: "the representative's name",
}


class EscalationReason(str, Enum):
    SUSPECTED_PROMPT_INJECTION = "suspected_prompt_injection"
    UNUSUAL_PAYER_REQUEST = "unusual_payer_request"
    PAYER_UNRESPONSIVE = "payer_unresponsive"
    SYSTEM_ERROR = "system_error"
    UNRESOLVED_CONTRADICTION = "unresolved_contradiction"
    MAX_TURNS_REACHED = "max_turns_reached"
    REQUIRED_INFO_MISSING = "required_info_missing"
    DENIAL_NEEDS_REVIEW = "denial_needs_review"
    DEADLINE_IMMINENT = "deadline_imminent"
    TIMELY_FILING_RISK = "timely_filing_risk"
    NOTE_VALIDATION_FAILED = "note_validation_failed"
    STOPPED_BY_OPERATOR = "stopped_by_operator"


class CallOutcome(str, Enum):
    COMPLETED = "completed"
    NEEDS_HUMAN = "needs_human"
    PAYER_UNRESPONSIVE = "payer_unresponsive"
    STOPPED_FOR_SAFETY = "stopped_for_safety"


class Speaker(str, Enum):
    AGENT = "agent"
    PAYER = "payer"
    SYSTEM = "system"


class NextAction(str, Enum):
    ASK = "ask"
    CLARIFY = "clarify"
    END_CALL = "end_call"


# ------------------------------------------------------------------ claim + call


class Claim(BaseModel):
    """The billing system's record. This is everything the agent is allowed to know."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    claim_id: str
    patient_name: str
    patient_dob: date
    member_id: str
    payer_name: str
    provider_name: str
    provider_npi: str
    date_of_service: date
    procedure_codes: list[str]
    billed_amount: float
    submitted_date: date
    timely_filing_limit_days: int
    status_on_file: str

    @property
    def timely_filing_deadline(self) -> date:
        return self.date_of_service + timedelta(days=self.timely_filing_limit_days)


class Turn(BaseModel):
    model_config = ConfigDict(frozen=True)

    index: int
    speaker: Speaker
    text: str


class VerifiedFact(BaseModel):
    """A fact whose value is supported by the payer's exact words."""

    model_config = ConfigDict(frozen=True)

    field: FactField
    value: str
    quote: str
    turn_index: int


class RejectedFact(BaseModel):
    """A fact the LLM proposed that the deterministic checks could not support."""

    model_config = ConfigDict(frozen=True)

    field: str
    value: str
    quote: str
    turn_index: int
    reason: str


class Contradiction(BaseModel):
    field: FactField
    first_value: str
    first_turn: int
    second_value: str
    second_turn: int
    clarification_asked: bool = False
    resolved: bool = False
    resolved_value: str | None = None


class SecurityFlag(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["prompt_injection", "unusual_request"]
    turn_index: int
    matched: str


# ----------------------------------------------------------- LLM output schemas
# These are sent as strict JSON schemas (OpenAI strict mode, Gemini response_json_schema), so every field is required
# (nullable instead of defaulted) and constraints live in Python validators.


class ExtractedFact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: FactField = Field(description="Which fact this is.")
    value: str = Field(
        description=(
            "Normalized value. claim_status: one of paid, denied, pending_review, "
            "pending_info_requested, not_on_file. Dates: YYYY-MM-DD. paid_amount: number "
            "only, e.g. 842.50. Codes and reference numbers: exactly as said."
        )
    )
    quote: str = Field(description="The exact words from the payer message that state this fact, copied verbatim.")


class TurnExtraction(BaseModel):
    model_config = ConfigDict(extra="forbid")

    facts: list[ExtractedFact] = Field(
        description="Facts the representative explicitly stated in this message. Empty if none."
    )


class Evidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field: FactField
    quote: str = Field(description="Exact words the payer representative said, copied from VERIFIED FACTS.")


class NoteFacts(BaseModel):
    model_config = ConfigDict(extra="forbid")

    claim_status: ClaimStatus
    denial_reason: str | None = Field(description="Null unless in VERIFIED FACTS.")
    denial_code: str | None = Field(description="Null unless in VERIFIED FACTS.")
    paid_amount: float | None = Field(description="Null unless in VERIFIED FACTS.")
    payment_date: str | None = Field(description="YYYY-MM-DD. Null unless in VERIFIED FACTS.")
    payment_method: str | None = Field(description="Null unless in VERIFIED FACTS.")
    payment_reference: str | None = Field(description="Null unless in VERIFIED FACTS.")
    expected_decision_date: str | None = Field(description="YYYY-MM-DD. Null unless in VERIFIED FACTS.")
    documents_requested: list[str] = Field(description="Empty unless in VERIFIED FACTS.")
    submission_deadline: str | None = Field(description="YYYY-MM-DD. Null unless in VERIFIED FACTS.")
    appeal_deadline: str | None = Field(description="YYYY-MM-DD. Null unless in VERIFIED FACTS.")
    call_reference: str | None = Field(description="Null unless in VERIFIED FACTS.")
    rep_name: str | None = Field(description="Null unless in VERIFIED FACTS.")

    def has_value(self, field: FactField) -> bool:
        value = getattr(self, field.value)
        if field == FactField.CLAIM_STATUS:
            return value != ClaimStatus.UNKNOWN
        if field in LIST_FIELDS:
            return bool(value)
        return value is not None


def _validate_note_body(note: "CallNoteDraft") -> None:
    for field in DATE_FIELDS:
        value = getattr(note, field.value)
        if value is not None:
            parse_iso_date(value)
    if note.paid_amount is not None and note.paid_amount < 0:
        raise ValueError("paid_amount cannot be negative")
    if not note.summary.strip():
        raise ValueError("summary must not be empty")
    if not note.next_steps or any(not step.strip() for step in note.next_steps):
        raise ValueError("next_steps needs at least one non-empty action")
    if len(note.next_steps) > 8:
        raise ValueError("next_steps has more than 8 items")
    evidenced = {e.field for e in note.evidence if e.quote.strip()}
    for field in FactField:
        if note.has_value(field) and field not in evidenced:
            raise ValueError(f"{field.value} has a value but no supporting evidence quote")
    if note.claim_status == ClaimStatus.NOT_ON_FILE:
        for status, fields in STATUS_FIELD_GROUPS.items():
            for field in fields:
                if note.has_value(field):
                    raise ValueError(f"{field.value} cannot be set when the claim is not on file")


class CallNoteDraft(NoteFacts):
    """The part of the call note the LLM writes."""

    evidence: list[Evidence] = Field(description="One entry per non-null fact, quoting the payer.")
    summary: str = Field(description="2-4 plain sentences for a billing team. No technical terms.")
    next_steps: list[str] = Field(description="1-5 concrete actions, most urgent first.")

    @model_validator(mode="after")
    def _check(self) -> "CallNoteDraft":
        _validate_note_body(self)
        return self


class CallNote(CallNoteDraft):
    """The final note. Facts come from verified payer statements; escalation from rules."""

    claim_id: str
    payer_name: str
    date_of_service: date
    billed_amount: float
    call_outcome: CallOutcome
    missing_information: list[FactField]
    escalation_required: bool
    escalation_reasons: list[EscalationReason]
    escalation_details: list[str]
    contradictions: list[Contradiction]
    unverified_statements_dropped: int
    generated_by: Literal["llm", "fallback"]
    model: str
    prompt_versions: dict[str, str]
    agent_turns: int

    @model_validator(mode="after")
    def _check_final(self) -> "CallNote":
        if self.escalation_required != bool(self.escalation_reasons):
            raise ValueError("escalation_required must be true exactly when there are escalation reasons")
        if self.call_outcome == CallOutcome.COMPLETED and self.escalation_reasons:
            raise ValueError("a completed call cannot have escalation reasons")
        for field in self.missing_information:
            if self.has_value(field):
                raise ValueError(f"{field.value} is both filled in and listed as missing")
        return self
