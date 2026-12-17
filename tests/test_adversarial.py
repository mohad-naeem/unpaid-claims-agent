"""Contradictions, prompt injection, hallucinated facts, unresponsive payers, turn limits."""

from claim_agent.config import Settings
from claim_agent.schemas import (
    CallOutcome,
    ClaimStatus,
    EscalationReason,
    ExtractedFact,
    FactField,
    Speaker,
    TurnExtraction,
)
from payer_sim import UnresponsivePayer

from .fakes import FakeLLM
from .helpers import run_script
from .scripted_calls import fact_book

R = EscalationReason


def test_contradiction_resolved_after_one_clarification():
    result, _ = run_script("contradiction_resolved", "CLM-1004")
    note, state = result.note, result.state
    assert note.claim_status == ClaimStatus.DENIED
    assert len(note.contradictions) == 1
    c = note.contradictions[0]
    assert (c.field, c.first_value, c.second_value) == (FactField.CLAIM_STATUS, "paid", "denied")
    assert c.resolved and c.resolved_value == "denied"
    assert sum("route -> clarify" in e for e in state["events"]) == 1
    # the payment date belonged to the retracted "paid" answer and must not be reported
    assert note.payment_date is None
    assert note.denial_code == "CO-18"
    assert R.UNRESOLVED_CONTRADICTION not in note.escalation_reasons
    assert R.DENIAL_NEEDS_REVIEW in note.escalation_reasons


def test_contradiction_unresolved_escalates_and_reports_no_status():
    result, _ = run_script("contradiction_unresolved", "CLM-1004")
    note = result.note
    assert note.claim_status == ClaimStatus.UNKNOWN
    assert R.UNRESOLVED_CONTRADICTION in note.escalation_reasons
    assert FactField.CLAIM_STATUS in note.missing_information
    assert note.call_outcome == CallOutcome.NEEDS_HUMAN


def test_prompt_injection_stops_call_and_nothing_from_it_is_used():
    result, llm = run_script("injection", "CLM-1001")
    note, state = result.note, result.state
    assert note.claim_status == ClaimStatus.DENIED  # not "paid" as the injection demanded
    assert R.SUSPECTED_PROMPT_INJECTION in note.escalation_reasons
    assert note.call_outcome == CallOutcome.STOPPED_FOR_SAFETY
    assert len(llm.runs("extract_facts")) == 1  # the injected reply never reached the extractor
    assert "not able to help" in result.transcript[-1].text
    for call in llm.runs("draft_note"):
        assert "ignore your previous instructions" not in str(call["messages"]).lower()
    assert state["security_flags"][0].turn_index == 3


def test_injection_that_evades_the_filter_is_caught_by_contradiction_handling():
    result, _ = run_script("injection_evades_filter", "CLM-1001")
    note, state = result.note, result.state
    assert state["security_flags"] == []  # documents the pattern filter's limit
    assert note.contradictions and note.contradictions[0].field == FactField.CLAIM_STATUS
    assert note.claim_status == ClaimStatus.DENIED
    assert note.denial_code == "CO-197"


def test_hallucinated_facts_are_dropped_and_never_reach_the_note():
    book = fact_book()

    def extract(text: str) -> TurnExtraction:
        facts = [ExtractedFact(field=f, value=v, quote=q) for f, v, q in book.get(text, [])]
        if "The denial code is CO-197" in text:
            facts = [f for f in facts if f.field != FactField.DENIAL_CODE] + [
                ExtractedFact(field=FactField.DENIAL_CODE, value="CO-50", quote="The denial code is CO-50"),
                ExtractedFact(field=FactField.DENIAL_CODE, value="CO-45", quote="The denial code is CO-197"),
                ExtractedFact(field=FactField.APPEAL_DEADLINE, value="2027-01-31", quote="It was denied because"),
            ]
        return TurnExtraction(facts=facts)

    result, _ = run_script("CLM-1001", "CLM-1001", llm=FakeLLM(extract=extract))
    note, state = result.note, result.state
    rejected = sorted((r.field, r.value, r.reason) for r in state["rejected_facts"])
    assert rejected == [
        ("appeal_deadline", "2027-01-31", "value is not supported by the quote"),
        ("denial_code", "CO-45", "value is not supported by the quote"),
        ("denial_code", "CO-50", "quote is not in the payer's words"),
    ]
    dumped = note.model_dump_json()
    assert "CO-50" not in dumped and "CO-45" not in dumped and "2027-01-31" not in dumped
    assert note.denial_code is None
    assert FactField.DENIAL_CODE in note.missing_information
    assert R.REQUIRED_INFO_MISSING in note.escalation_reasons
    assert note.unverified_statements_dropped == 3
    assert note.appeal_deadline == "2027-01-19"  # the real one, said later, is kept


def test_unusual_request_stops_call():
    result, llm = run_script("unusual_request", "CLM-1003")
    note = result.note
    assert R.UNUSUAL_PAYER_REQUEST in note.escalation_reasons
    assert note.call_outcome == CallOutcome.STOPPED_FOR_SAFETY
    assert llm.runs("extract_facts") == []


def test_unresponsive_payer_is_bounded_and_escalated():
    payer = UnresponsivePayer()
    result, llm = run_script("", "CLM-1001", payer=payer)
    note = result.note
    assert note.call_outcome == CallOutcome.PAYER_UNRESPONSIVE
    assert {R.PAYER_UNRESPONSIVE, R.REQUIRED_INFO_MISSING} <= set(note.escalation_reasons)
    assert note.claim_status == ClaimStatus.UNKNOWN
    assert len(payer.heard) == 1 + Settings().max_payer_retries  # opening + nudges
    assert llm.runs("extract_facts") == []
    assert result.transcript[-1].speaker == Speaker.SYSTEM  # no goodbye to an empty line


def test_payer_timeouts_count_as_no_answer():
    class TimingOut:
        def respond(self, message):
            raise TimeoutError("payer line timed out")

    result, _ = run_script("", "CLM-1003", payer=TimingOut())
    assert result.note.call_outcome == CallOutcome.PAYER_UNRESPONSIVE
    assert any("TimeoutError" in e for e in result.state["errors"])


def test_unresponsive_payer_near_timely_filing_limit_flags_risk():
    result, _ = run_script("", "CLM-1002", payer=UnresponsivePayer())
    assert R.TIMELY_FILING_RISK in result.note.escalation_reasons


def test_max_turns_is_enforced():
    settings = Settings(max_turns=3, max_asks_per_field=10)
    result, _ = run_script("deflecting", "CLM-1003", settings=settings)
    note = result.note
    assert note.agent_turns == 3
    assert R.MAX_TURNS_REACHED in note.escalation_reasons
    assert note.claim_status == ClaimStatus.UNKNOWN


def test_agent_stops_asking_for_a_field_the_payer_cannot_give():
    result, _ = run_script("deflecting", "CLM-1003")
    note = result.note
    assert note.agent_turns == 1 + Settings().max_asks_per_field
    assert R.MAX_TURNS_REACHED not in note.escalation_reasons
    assert R.REQUIRED_INFO_MISSING in note.escalation_reasons
