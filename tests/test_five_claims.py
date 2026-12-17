"""All five fictional claims, end to end, with deterministic payer scripts.

Expected outcomes live in tests/expected_outcomes.json; the agent never reads them.
"""

import pytest

from claim_agent.evidence import quote_in_text
from claim_agent.schemas import EscalationReason, Speaker

from .helpers import EXPECTED, run_script


@pytest.mark.parametrize("claim_id", sorted(EXPECTED))
def test_claim_outcome_matches_expected(claim_id):
    result, _ = run_script(claim_id, claim_id)
    note = result.note
    exp = EXPECTED[claim_id]

    assert note.claim_status.value == exp["claim_status"]
    assert note.call_outcome.value == exp["call_outcome"]
    assert sorted(r.value for r in note.escalation_reasons) == sorted(exp["escalation_reasons"])
    assert note.escalation_required == bool(exp["escalation_reasons"])
    for field, value in exp["facts"].items():
        assert getattr(note, field) == value, field
    assert note.missing_information == []
    assert note.generated_by == "llm"
    assert note.agent_turns <= 8
    assert result.state["rejected_facts"] == []

    payer_lines = [t.text for t in result.transcript if t.speaker == Speaker.PAYER]
    for ev in note.evidence:
        assert any(quote_in_text(ev.quote, line) for line in payer_lines), ev


def test_denied_claim_escalates_for_appeal_decision():
    note = run_script("CLM-1001", "CLM-1001")[0].note
    assert note.denial_reason == "No prior authorization on file for the MRI"
    detail = note.escalation_details[note.escalation_reasons.index(EscalationReason.DENIAL_NEEDS_REVIEW)]
    assert "CO-197" in detail and "2027-01-19" in detail


def test_no_response_on_file_flags_timely_filing_risk():
    result, _ = run_script("CLM-1002", "CLM-1002")
    note = result.note
    detail = note.escalation_details[note.escalation_reasons.index(EscalationReason.TIMELY_FILING_RISK)]
    # date of service 2026-09-28 + 90-day limit = 2026-12-27, 10 days after the fixed test date
    assert "2026-12-27" in detail and "10 days away" in detail
    assert note.paid_amount is None and note.denial_code is None
