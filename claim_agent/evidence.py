"""Deterministic evidence checks. Pure functions, no LLM.

The LLM proposes facts. These functions decide whether the payer's own words
support them, track contradictions, and compute the current verified values.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

from .schemas import (
    AMOUNT_FIELDS,
    CONTRADICTION_FIELDS,
    DATE_FIELDS,
    ID_FIELDS,
    LIST_FIELDS,
    STATUS_FIELD_GROUPS,
    TEXT_FIELDS,
    ClaimStatus,
    Contradiction,
    ExtractedFact,
    FactField,
    RejectedFact,
    VerifiedFact,
    parse_iso_date,
)

# ----------------------------------------------------------------- normalizing


def words(text: str) -> str:
    """Lowercase, punctuation to spaces, collapsed whitespace."""
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def quote_in_text(quote: str, text: str) -> bool:
    """True if the quote appears in the text, ignoring case and punctuation."""
    q = words(quote)
    return bool(q) and f" {q} " in f" {words(text)} "


# ----------------------------------------------------------------------- dates

_MONTHS = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MONTH = (
    r"(january|february|march|april|may|june|july|august|september|sept|october|november|december"
    r"|jan|feb|mar|apr|jun|jul|aug|sep|oct|nov|dec)"
)
_DATE_PATTERNS = [
    ("month_day", re.compile(rf"\b{_MONTH}\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s+(\d{{4}}))?")),
    ("day_month", re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}\b\.?(?:,?\s+(\d{{4}}))?")),
    ("iso", re.compile(r"\b(\d{4})-(\d{1,2})-(\d{1,2})\b")),
    ("numeric", re.compile(r"\b(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?\b")),
]


@dataclass(frozen=True)
class DateMention:
    year: int | None
    month: int
    day: int
    span: tuple[int, int]


def find_dates(text: str) -> list[DateMention]:
    lowered = text.lower()
    found: list[DateMention] = []
    for kind, pattern in _DATE_PATTERNS:
        for m in pattern.finditer(lowered):
            if kind == "month_day":
                month, day, year = _MONTHS[m.group(1)[:3]], int(m.group(2)), m.group(3)
            elif kind == "day_month":
                day, month, year = int(m.group(1)), _MONTHS[m.group(2)[:3]], m.group(3)
            elif kind == "iso":
                year, month, day = m.group(1), int(m.group(2)), int(m.group(3))
            else:
                month, day, year = int(m.group(1)), int(m.group(2)), m.group(3)
            if not (1 <= month <= 12 and 1 <= day <= 31):
                continue
            year_int = None
            if year is not None:
                year_int = int(year) + (2000 if len(year) == 2 else 0)
            found.append(DateMention(year_int, month, day, m.span()))
    return found


def date_supported(iso_value: str, quote: str) -> bool:
    d = parse_iso_date(iso_value)
    return any(
        m.month == d.month and m.day == d.day and (m.year is None or m.year == d.year)
        for m in find_dates(quote)
    )


# --------------------------------------------------------------------- amounts

_AMOUNT = re.compile(r"(?<![\w.])\$?\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?(?!\w)")
DOLLAR = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d+)(\.\d{1,2})?")


def _to_float(whole: str, cents: str | None) -> float:
    return float(whole.replace(",", "") + (cents or ""))


def find_amounts(text: str) -> list[float]:
    return [_to_float(m.group(1), m.group(2)) for m in _AMOUNT.finditer(text)]


def amount_supported(value: str, quote: str) -> bool:
    target = float(value)
    return any(abs(a - target) < 0.005 for a in find_amounts(quote))


# ---------------------------------------------------------- ids, text, status


def id_supported(value: str, quote: str) -> bool:
    v = alnum(value)
    return len(v) >= 2 and v in alnum(quote)


_STOPWORDS = {
    "the", "and", "for", "was", "were", "with", "that", "this", "from", "have", "has", "not",
    "are", "our", "your", "you", "they", "their", "all", "any", "can", "will", "been", "a", "an",
}


def _token_match(a: str, b: str) -> bool:
    if len(a) >= 4 and len(b) >= 4:
        return a[:4] == b[:4]
    return a == b


def text_supported(value: str, quote: str) -> bool:
    """Most of the value's meaningful words must appear in the quote."""
    tokens = [t for t in words(value).split() if len(t) >= 3 and t not in _STOPWORDS]
    quote_tokens = words(quote).split()
    if not tokens:
        return bool(words(value)) and f" {words(value)} " in f" {words(quote)} "
    hits = sum(1 for t in tokens if any(_token_match(t, q) for q in quote_tokens))
    return hits / len(tokens) >= 0.6


_STATUS_CUES: dict[ClaimStatus, tuple[str, ...]] = {
    ClaimStatus.PAID: ("paid", "payment", "issued", "remit", "reimburs", "check", "eft"),
    ClaimStatus.DENIED: ("deni", "reject", "not covered", "declin"),
    ClaimStatus.PENDING_REVIEW: ("pend", "review", "process", "under ", "being worked", "adjudicat", "in progress"),
    ClaimStatus.PENDING_INFO_REQUESTED: (
        "need", "request", "missing", "record", "document", "information", "pend", "letter", "waiting",
    ),
    ClaimStatus.NOT_ON_FILE: (
        "no record", "not on file", "no claim", "can t find", "cannot find", "unable to locate",
        "not found", "don t see", "do not see", "don t have", "do not have", "never received",
        "not received", "nothing on file", "no claims",
    ),
}


def status_supported(value: str, quote: str) -> bool:
    status = ClaimStatus(value)
    text = words(quote)
    return any(cue in text for cue in _STATUS_CUES.get(status, ()))


# ------------------------------------------------------------- verification


def normalize_value(field: FactField, raw: str) -> str:
    value = " ".join(str(raw).split())
    if not value:
        raise ValueError("empty value")
    if field == FactField.CLAIM_STATUS:
        status = ClaimStatus(value.lower())
        if status == ClaimStatus.UNKNOWN:
            raise ValueError("'unknown' is not a stated fact")
        return status.value
    if field in DATE_FIELDS:
        parse_iso_date(value)
        return value
    if field in AMOUNT_FIELDS:
        amount = float(value.replace("$", "").replace(",", ""))
        if amount < 0:
            raise ValueError("negative amount")
        return f"{amount:.2f}"
    return value


def verify_fact(fact: ExtractedFact, payer_text: str, turn_index: int) -> VerifiedFact | RejectedFact:
    def reject(reason: str) -> RejectedFact:
        return RejectedFact(
            field=fact.field.value, value=fact.value, quote=fact.quote, turn_index=turn_index, reason=reason
        )

    try:
        value = normalize_value(fact.field, fact.value)
    except ValueError as exc:
        return reject(f"invalid value format: {exc}")

    if not quote_in_text(fact.quote, payer_text):
        return reject("quote is not in the payer's words")

    field = fact.field
    if field == FactField.CLAIM_STATUS:
        supported = status_supported(value, fact.quote)
    elif field in DATE_FIELDS:
        supported = date_supported(value, fact.quote)
    elif field in AMOUNT_FIELDS:
        supported = amount_supported(value, fact.quote)
    elif field in ID_FIELDS:
        supported = id_supported(value, fact.quote)
    elif field in TEXT_FIELDS:
        supported = text_supported(value, fact.quote)
    else:  # pragma: no cover - every field is in one group
        supported = False
    if not supported:
        return reject("value is not supported by the quote")

    return VerifiedFact(field=field, value=value, quote=fact.quote, turn_index=turn_index)


def same_value(field: FactField, a: str, b: str) -> bool:
    if field in DATE_FIELDS or field == FactField.CLAIM_STATUS:
        return a == b
    if field in AMOUNT_FIELDS:
        return abs(float(a) - float(b)) < 0.005
    if field in ID_FIELDS:
        return alnum(a) == alnum(b)
    return words(a) == words(b)


# ------------------------------------------------------------ ledger + conflicts


def reconcile(
    prior: Iterable[VerifiedFact],
    new: Iterable[VerifiedFact],
    contradictions: list[Contradiction],
    clarifying: FactField | None,
) -> list[Contradiction]:
    """Return the updated contradiction list after facts from one new payer turn."""
    result = [c.model_copy() for c in contradictions]
    latest: dict[FactField, VerifiedFact] = {}
    for fact in prior:
        latest[fact.field] = fact
    clarified: dict[FactField, str] = {}
    resolved_now: list[Contradiction] = []

    for fact in new:
        if fact.field not in CONTRADICTION_FIELDS:
            latest[fact.field] = fact
            continue
        if clarifying == fact.field:
            earlier = clarified.get(fact.field)
            if earlier is None:
                # First answer to our clarification question settles it.
                for c in result:
                    if c.field == fact.field and c.clarification_asked and not c.resolved:
                        c.resolved, c.resolved_value = True, fact.value
                        resolved_now.append(c)
                clarified[fact.field] = fact.value
            elif not same_value(fact.field, earlier, fact.value):
                # Two different answers in the clarification reply: still unresolved.
                for c in resolved_now:
                    if c.field == fact.field:
                        c.resolved, c.resolved_value = False, None
            latest[fact.field] = fact
            continue
        previous = latest.get(fact.field)
        if previous is not None and not same_value(fact.field, previous.value, fact.value):
            result.append(
                Contradiction(
                    field=fact.field,
                    first_value=previous.value,
                    first_turn=previous.turn_index,
                    second_value=fact.value,
                    second_turn=fact.turn_index,
                )
            )
        latest[fact.field] = fact
    return result


def current_values(
    facts: Iterable[VerifiedFact], contradictions: Iterable[Contradiction]
) -> dict[FactField, str | list[str]]:
    """Latest verified value per field.

    Fields with an unresolved contradiction are left out: we do not know which
    answer is right. Facts that only belong to a different status than the
    final one are dropped (they remain visible in the transcript).
    """
    values: dict[FactField, str | list[str]] = {}
    for fact in facts:
        if fact.field in LIST_FIELDS:
            items = values.setdefault(fact.field, [])
            assert isinstance(items, list)
            if not any(words(x) == words(fact.value) for x in items):
                items.append(fact.value)
        else:
            values[fact.field] = fact.value

    contradictions = list(contradictions)
    for c in contradictions:
        if c.resolved and c.resolved_value is not None:
            values[c.field] = c.resolved_value
    for c in contradictions:
        if not c.resolved:
            values.pop(c.field, None)

    status = ClaimStatus(values.get(FactField.CLAIM_STATUS, ClaimStatus.UNKNOWN.value))
    if status != ClaimStatus.UNKNOWN:
        allowed = STATUS_FIELD_GROUPS.get(status, frozenset())
        for other_status, fields in STATUS_FIELD_GROUPS.items():
            if other_status == status:
                continue
            for field in fields - allowed:
                values.pop(field, None)
    return values


def quotes_for(field: FactField, value: str | list[str], facts: Iterable[VerifiedFact]) -> list[str]:
    """Payer quotes that support the given current value."""
    quotes: list[str] = []
    for fact in facts:
        if fact.field != field:
            continue
        if field in LIST_FIELDS:
            assert isinstance(value, list)
            match = any(words(fact.value) == words(v) for v in value)
        else:
            assert isinstance(value, str)
            match = same_value(field, fact.value, value)
        if match and fact.quote not in quotes:
            quotes.append(fact.quote)
    return quotes
