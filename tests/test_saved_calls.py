"""The saved sample calls load back into the objects the app draws."""

from claim_agent.saved_calls import load_saved_calls


def test_sample_calls_load_with_notes_and_transcripts():
    calls = {c.claim.claim_id: c for c in load_saved_calls()}
    assert set(calls) == {"CLM-1001", "CLM-1002", "CLM-1004"}
    assert calls["CLM-1002"].payer_mode == "human"
    assert calls["CLM-1001"].payer_mode == calls["CLM-1004"].payer_mode == "simulated"
    for c in calls.values():
        assert c.done and c.note is not None and c.state["transcript"] and c.steps
    # Escalated where the rules require a person; one clean handoff.
    assert calls["CLM-1001"].note.escalation_required and calls["CLM-1002"].note.escalation_required
    assert not calls["CLM-1004"].note.escalation_required
