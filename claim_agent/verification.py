"""Check an LLM-written note draft against the verified record, and build the final note.

Rules enforced here (deterministic):
  * every fact in the draft must match a verified payer statement (no new values)
  * every evidence quote must be words the payer actually said
  * summary and next steps may not mention dates, dollar amounts or reference
    numbers that do not appear in the verified facts, the transcript or the claim
  * the final note takes its facts from the verified ledger and its escalation
    decision and missing-information list from the rules, never from the LLM
"""

from __future__ import annotations

import re
from datetime import date
from typing import Iterable, Literal

from . import rules
from .evidence import (
    DOLLAR,
    alnum,
    find_amounts,
    find_dates,
    quote_in_text,
    quotes_for,
    same_value,
    text_supported,
)
from .schemas import (
    AMOUNT_FIELDS,
    LIST_FIELDS,
    TEXT_FIELDS,
    CallNote,
    CallNoteDraft,
    CallOutcome,
    Claim,
    ClaimStatus,
    Contradiction,
    EscalationReason,
    Evidence,
    FactField,
    Speaker,
    Turn,
    VerifiedFact,
    parse_iso_date,
)

Values = rules.Values

# Common billing terms that contain digits but are not facts about this claim.
_ALLOWED_TOKENS = {"277ca", "999", "835", "837", "837p", "837i", "cms1500", "ub04", "hipaa", "x12"}
_ORDINAL = re.compile(r"^\d+(st|nd|rd|th)$")
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")


def _payer_texts(transcript: Iterable[Turn]) -> list[str]:
    return [t.text for t in transcript if t.speaker == Speaker.PAYER]


def _format(field: FactField, value: object) -> str:
    if field in AMOUNT_FIELDS and isinstance(value, (int, float)):
        return f"{float(value):.2f}"
    return str(value)


def unsupported_details(text: str, *, values: Values, transcript: list[Turn], claim: Claim) -> list[str]:
    """Dates, dollar amounts and reference-like tokens in free text that have no source."""
    payer_text = " ".join(_payer_texts(transcript))
    value_text = " ".join(v if isinstance(v, str) else " ".join(v) for v in values.values())
    claim_text = claim.model_dump_json() + f" {claim.timely_filing_deadline.isoformat()}"
    corpus = f"{payer_text} {value_text} {claim_text}"

    known_dates: set[date] = set()
    for raw in re.findall(r"\d{4}-\d{2}-\d{2}", f"{value_text} {claim_text}"):
        try:
            known_dates.add(parse_iso_date(raw))
        except ValueError:
            pass
    payer_dates = find_dates(payer_text)

    problems: list[str] = []
    spans: list[tuple[int, int]] = []

    for m in find_dates(text):
        spans.append(m.span)
        ok = any(d.month == m.month and d.day == m.day and (m.year is None or d.year == m.year) for d in known_dates)
        ok = ok or any(
            p.month == m.month and p.day == m.day and (m.year is None or p.year is None or p.year == m.year)
            for p in payer_dates
        )
        if not ok:
            problems.append(f"mentions the date \"{text[m.span[0]:m.span[1]]}\", which nobody stated")

    corpus_amounts = find_amounts(corpus)
    for m in DOLLAR.finditer(text):
        spans.append(m.span())
        amount = float(m.group(1).replace(",", "") + (m.group(2) or ""))
        if not any(abs(a - amount) < 0.005 for a in corpus_amounts):
            problems.append(f"mentions the amount \"{m.group(0)}\", which nobody stated")

    masked = list(text)
    for start, end in spans:
        masked[start:end] = " " * (end - start)
    corpus_alnum = alnum(corpus)
    for tok in _TOKEN.findall("".join(masked)):
        a = alnum(tok)
        has_digit = any(ch.isdigit() for ch in a)
        has_alpha = any(ch.isalpha() for ch in a)
        if not has_digit or _ORDINAL.match(a) or a in _ALLOWED_TOKENS:
            continue
        if (has_alpha and len(a) >= 4) or (not has_alpha and len(a) >= 3):
            if a not in corpus_alnum:
                problems.append(f"mentions \"{tok}\", which does not appear in the call or the claim record")
    return problems


def verify_draft(draft: CallNoteDraft, *, values: Values, transcript: list[Turn], claim: Claim) -> list[str]:
    """Return a list of problems. Empty list means the draft is consistent with the record."""
    errors: list[str] = []
    expected_status = values.get(FactField.CLAIM_STATUS, ClaimStatus.UNKNOWN.value)
    if draft.claim_status.value != expected_status:
        errors.append(
            f"claim_status is \"{draft.claim_status.value}\" but the verified status is \"{expected_status}\"."
        )

    for field in FactField:
        if field == FactField.CLAIM_STATUS:
            continue
        draft_value = getattr(draft, field.value)
        verified = values.get(field)
        if field in LIST_FIELDS:
            for item in draft_value:
                if not verified or not any(text_supported(item, v) for v in verified):
                    errors.append(f"{field.value} item \"{item}\" is not in VERIFIED FACTS. Remove it.")
            continue
        if draft_value is None:
            continue
        shown = _format(field, draft_value)
        if verified is None:
            errors.append(f"{field.value} = \"{shown}\" is not in VERIFIED FACTS. Set it to null.")
        elif field in TEXT_FIELDS:
            assert isinstance(verified, str)
            if not text_supported(shown, verified):
                errors.append(f"{field.value} = \"{shown}\" does not match the verified value \"{verified}\".")
        elif not same_value(field, shown, str(verified)):
            errors.append(f"{field.value} = \"{shown}\" does not match the verified value \"{verified}\".")

    payer_texts = _payer_texts(transcript)
    for ev in draft.evidence:
        if not any(quote_in_text(ev.quote, t) for t in payer_texts):
            errors.append(
                f"evidence quote for {ev.field.value} was not said by the payer: \"{ev.quote}\". "
                "Copy quotes exactly from VERIFIED FACTS."
            )

    free_text = draft.summary + "\n" + "\n".join(draft.next_steps)
    for problem in unsupported_details(free_text, values=values, transcript=transcript, claim=claim):
        errors.append(f"summary/next_steps {problem}. Only use details from VERIFIED FACTS or the claim record.")
    return errors


def _fact_kwargs(values: Values) -> dict[str, object]:
    kwargs: dict[str, object] = {}
    for field in FactField:
        raw = values.get(field)
        if field == FactField.CLAIM_STATUS:
            kwargs[field.value] = ClaimStatus(raw) if raw else ClaimStatus.UNKNOWN
        elif field in LIST_FIELDS:
            kwargs[field.value] = list(raw or [])
        elif field in AMOUNT_FIELDS:
            kwargs[field.value] = float(raw) if raw is not None else None
        else:
            kwargs[field.value] = raw
    return kwargs


def _fallback_summary(values: Values, reasons: list[EscalationReason]) -> str:
    status = rules.status_of(values)
    text = f"Claim status from the call: {rules.STATUS_LABELS[status]}."
    if reasons:
        text += " A person needs to review this claim (see escalation reasons)."
    text += (
        " This note was assembled automatically from statements checked against the transcript, "
        "because the AI-written note did not pass its checks."
    )
    return text


def build_note(
    *,
    draft: CallNoteDraft | None,
    claim: Claim,
    values: Values,
    facts: list[VerifiedFact],
    contradictions: list[Contradiction],
    missing: list[FactField],
    reasons: list[EscalationReason],
    details: list[str],
    outcome: CallOutcome,
    rejected_count: int,
    agent_turns: int,
    model: str,
    prompt_versions: dict[str, str],
    generated_by: Literal["llm", "fallback"],
) -> CallNote:
    kwargs = _fact_kwargs(values)

    evidence: list[Evidence] = list(draft.evidence) if draft else []
    covered = {e.field for e in evidence}
    for field, value in values.items():
        if field not in covered and value:
            for quote in quotes_for(field, value, facts):
                evidence.append(Evidence(field=field, quote=quote))

    if draft is not None:
        summary, next_steps = draft.summary, list(draft.next_steps)
    else:
        summary = _fallback_summary(values, reasons)
        next_steps = rules.standard_next_steps(
            values=values, reasons=reasons, contradictions=contradictions, claim=claim
        )

    return CallNote(
        **kwargs,
        evidence=evidence,
        summary=summary,
        next_steps=next_steps,
        claim_id=claim.claim_id,
        payer_name=claim.payer_name,
        date_of_service=claim.date_of_service,
        billed_amount=claim.billed_amount,
        call_outcome=outcome,
        missing_information=missing,
        escalation_required=bool(reasons),
        escalation_reasons=reasons,
        escalation_details=details,
        contradictions=contradictions,
        unverified_statements_dropped=rejected_count,
        generated_by=generated_by,
        model=model,
        prompt_versions=prompt_versions,
        agent_turns=agent_turns,
    )
