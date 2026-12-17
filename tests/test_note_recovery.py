"""Bounded recovery for invalid structured outputs. Never fabricate; escalate when recovery fails."""

from claim_agent.schemas import CallOutcome, ClaimStatus, EscalationReason

from .fakes import FakeLLM, fabricate, faithful_draft, invented_date_in_steps, malformed, unavailable
from .helpers import EXPECTED, run_script

R = EscalationReason


def test_malformed_output_is_retried_then_accepted():
    result, llm = run_script("CLM-1001", llm=FakeLLM(notes=[malformed]))
    state, note = result.state, result.note
    assert note.generated_by == "llm"
    assert state["note_attempts"] == 2
    assert "schema" in state["note_validation_errors"][0]
    second_prompt = str(llm.runs("draft_note")[1]["messages"])
    assert "PREVIOUS ATTEMPT ERRORS" in second_prompt


def test_always_malformed_falls_back_to_verified_facts_and_escalates():
    result, _ = run_script("CLM-1001", llm=FakeLLM(notes=[malformed] * 3))
    note, state = result.note, result.state
    assert note.generated_by == "fallback"
    assert state["note_attempts"] == 3
    assert R.NOTE_VALIDATION_FAILED in note.escalation_reasons
    assert note.call_outcome == CallOutcome.NEEDS_HUMAN
    for field, value in EXPECTED["CLM-1001"]["facts"].items():
        assert getattr(note, field) == value
    assert note.claim_status == ClaimStatus.DENIED


def test_fabricated_values_never_reach_the_note():
    result, _ = run_script("CLM-1001", llm=FakeLLM(notes=[fabricate] * 3))
    note, state = result.note, result.state
    assert note.generated_by == "fallback"
    assert "CO-50" not in note.model_dump_json()
    assert note.denial_code == "CO-197"
    assert any("denial_code" in e for e in state["note_validation_errors"])
    assert any("not said by the payer" in e for e in state["note_validation_errors"])


def test_fabricated_then_corrected_is_accepted():
    result, llm = run_script("CLM-1001", llm=FakeLLM(notes=[fabricate, faithful_draft]))
    assert result.note.generated_by == "llm"
    assert result.state["note_attempts"] == 2
    assert "denial_code" in str(llm.runs("draft_note")[1]["messages"])


def test_invented_date_in_next_steps_is_rejected():
    result, _ = run_script("CLM-1001", llm=FakeLLM(notes=[invented_date_in_steps] * 3))
    assert result.note.generated_by == "fallback"
    assert any("march 1, 2027" in e.lower() for e in result.state["note_validation_errors"])
    assert "2027-03-01" not in result.note.model_dump_json()


def test_llm_outage_goes_straight_to_fallback_without_retrying():
    result, llm = run_script("CLM-1001", llm=FakeLLM(notes=[unavailable]))
    assert result.note.generated_by == "fallback"
    assert len(llm.runs("draft_note")) == 1


def test_question_composer_outage_uses_a_template_question():
    result, _ = run_script("CLM-1003", "CLM-1003", llm=FakeLLM(compose_fails=True))
    note, state = result.note, result.state
    assert note.claim_status == ClaimStatus.PENDING_REVIEW
    assert state["llm_failures"] == 1
    assert any(t.text.startswith("Could you tell me") for t in result.transcript)
