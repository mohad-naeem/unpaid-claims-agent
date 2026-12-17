"""The step-by-step call controller the app uses: pause, step, take over the payer, end early.

Offline: fake LLM, scripted payer, and a LangChain stand-in for the simulator's model.
"""

import json

import pytest
from langchain_core.messages import AIMessage
from langchain_core.runnables import RunnableLambda

from claim_agent import observability, rules
from claim_agent.config import Settings
from claim_agent.observability import Tracing
from claim_agent.schemas import EscalationReason, FactField, Speaker
from claim_agent.session import LLM_STEPS, CallSession
from payer_sim import LLMPayerSimulator, ScriptedPayer

from .fakes import FakeLLM
from .helpers import AS_OF, CLAIMS, EXPECTED, run_script
from .scripted_calls import replies


def session(claim_id="CLM-1001", *, payer_mode="simulated", simulator=None, llm=None):
    if simulator is None and payer_mode == "simulated":
        simulator = ScriptedPayer(replies(claim_id))
    return CallSession(
        CLAIMS[claim_id], llm=llm or FakeLLM(), settings=Settings(), simulator=simulator,
        payer_mode=payer_mode, as_of=AS_OF,
    )


def step_until(s: CallSession, node: str, limit: int = 60):
    for _ in range(limit):
        if s.next_node == node:
            return
        s.step()
    raise AssertionError(f"never reached {node}")


class RecordingChat(RunnableLambda):
    """Stands in for the simulator's chat model: records what it is sent, answers from a list."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.received: list[list[tuple[str, str]]] = []
        super().__init__(self._answer)

    def _answer(self, messages):
        self.received.append(list(messages))
        return AIMessage(content=self.answers.pop(0))


@pytest.mark.parametrize("claim_id", sorted(EXPECTED))
def test_a_stepped_call_ends_exactly_like_a_one_shot_call(claim_id):
    one_shot, _ = run_script(claim_id, claim_id)
    s = session(claim_id)
    note = s.run_to_end()
    assert note.model_dump(mode="json") == one_shot.note.model_dump(mode="json")
    assert [t.text for t in s.state["transcript"]] == [t.text for t in one_shot.transcript]


def test_each_step_runs_one_node_and_nothing_runs_twice():
    llm, payer = FakeLLM(), ScriptedPayer(replies("CLM-1001"))
    s = session(llm=llm, simulator=payer)
    first = s.step()
    assert first.node == "start_call" and s.next_node == "payer_respond"
    assert payer.heard == [] and llm.calls == []  # paused between steps: nothing else ran
    s.run_to_end()
    nodes = [r.node for r in s.steps]
    assert len(payer.heard) == nodes.count("payer_respond")
    assert len(llm.calls) == sum(n in LLM_STEPS for n in nodes) == s.llm_calls
    assert nodes[-1] == "validate_note" and s.done and s.step() is None


def test_taking_over_the_payer_and_handing_back_keeps_the_simulator_in_the_loop():
    lines = replies("CLM-1001")
    chat = RecordingChat([lines[0], lines[2]])
    sim = LLMPayerSimulator("CLM-1001", CLAIMS["CLM-1001"].payer_name, chat=chat)
    s = session(simulator=sim)

    step_until(s, "compose_question")  # the simulator answered the opening
    s.set_payer_mode("human")
    s.step()  # the agent asks its next question
    s.step()  # payer turn: waits for the person
    assert s.status == "waiting_for_payer" and s.pending_agent_message
    s.step(lines[1])  # the person types the second reply
    step_until(s, "payer_respond")
    s.set_payer_mode("simulated")
    s.step()  # the simulator answers the third question

    sent = chat.received[-1]
    assert ("ai", lines[1]) in sent  # it knows what the person said on its behalf
    assert [role for role, _ in sent[1:]] == ["human", "ai", "human", "ai", "human"]
    note = s.run_to_end()
    assert note.claim_status.value == "denied"
    assert note.call_reference == "MSH-55120"


def test_handing_back_while_a_reply_is_awaited_lets_the_simulator_answer_it():
    s = session(simulator=ScriptedPayer(replies("CLM-1001")))
    s.set_payer_mode("human")
    s.step()
    s.step()
    assert s.status == "waiting_for_payer"
    s.set_payer_mode("simulated")
    assert s.status == "ready"
    record = s.step()
    assert record.node == "payer_respond" and s.state["transcript"][-1].speaker == Speaker.PAYER


def test_ending_the_call_while_waiting_for_the_person_writes_an_escalated_note():
    llm = FakeLLM()
    s = session(payer_mode="human", llm=llm)
    s.step()
    s.step()
    assert s.status == "waiting_for_payer"
    s.request_stop()
    composes_before = len(llm.runs("compose_question"))
    note = s.run_to_end()
    assert len(llm.runs("compose_question")) == composes_before  # no more questions
    assert EscalationReason.STOPPED_BY_OPERATOR in note.escalation_reasons
    assert EscalationReason.REQUIRED_INFO_MISSING in note.escalation_reasons
    assert note.claim_status.value == "unknown"  # nothing was heard, nothing invented
    assert s.state["transcript"][-1].text.startswith("I have to end the call here")


def test_ending_the_call_mid_reply_keeps_what_the_payer_already_said():
    payer = ScriptedPayer(replies("CLM-1001"))
    s = session(simulator=payer)
    step_until(s, "extract_facts")  # the first reply is in, not yet read
    s.request_stop()
    note = s.run_to_end()
    assert len(payer.heard) == 1
    assert note.claim_status.value == "denied"  # facts from that reply were kept
    assert {EscalationReason.STOPPED_BY_OPERATOR, EscalationReason.DENIAL_NEEDS_REVIEW} <= set(note.escalation_reasons)
    assert not [r for r in s.steps if r.node == "compose_question"]
    assert any("a person ended the call" in e for e in s.state["events"])


def test_stopping_after_everything_was_collected_is_not_an_escalation():
    found = rules.escalations(
        values={FactField.CLAIM_STATUS: "pending_review", FactField.EXPECTED_DECISION_DATE: "2027-01-08",
                FactField.CALL_REFERENCE: "MSH-55122"},
        missing=[], contradictions=[], security_flags=[], payer_unresponsive=False, hit_max_turns=False,
        llm_failures=0, claim=CLAIMS["CLM-1003"], as_of=AS_OF, settings=Settings(), stopped_by_operator=True,
    )
    assert found == []


def test_stop_is_a_no_op_before_the_start_and_after_the_end():
    s = session()
    assert "not started" in s.request_stop()
    s.run_to_end()
    assert "already over" in s.request_stop()


def test_two_calls_stepped_in_turn_stay_separate():
    a = session("CLM-1001")
    b = session("CLM-1003", payer_mode="human")
    script_b = replies("CLM-1003")
    while not (a.done and b.done):
        if not a.done:
            a.step()
        if not b.done:
            b.step(script_b.pop(0) if b.status == "waiting_for_payer" else None)
    assert a.note.claim_status.value == EXPECTED["CLM-1001"]["claim_status"]
    assert b.note.claim_status.value == EXPECTED["CLM-1003"]["claim_status"]
    assert "CLM-1001" not in json.dumps([t.text for t in b.state["transcript"]])


def test_the_step_backstop_holds_across_invocations():
    s = session()
    s.max_steps = 3
    for _ in range(3):
        s.step()
    with pytest.raises(RuntimeError, match="step limit"):
        s.step()


def test_a_stepped_call_pins_one_langfuse_trace(monkeypatch):
    made = []

    class FakeHandler:
        def __init__(self, **kwargs):
            made.append(kwargs)

    monkeypatch.setattr(observability, "langfuse_enabled", lambda: True)
    monkeypatch.setattr("langfuse.langchain.CallbackHandler", FakeHandler)
    t1, t2 = Tracing.start(trace_seed="CLM-1001-abc"), Tracing.start(trace_seed="CLM-1001-abc")
    assert t1.trace_id == t2.trace_id and len(t1.trace_id) == 32
    assert made[0] == {"trace_context": {"trace_id": t1.trace_id}}
    assert Tracing.start(trace_seed="CLM-1001-xyz").trace_id != t1.trace_id
