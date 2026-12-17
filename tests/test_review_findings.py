"""Regression tests for weaknesses found in a critical review after the first green run."""

import time

from claim_agent.config import Settings
from claim_agent.llm import LangChainChatLLM, LLMUnavailableError
from claim_agent.prompts import compose_messages
from claim_agent.schemas import CallOutcome, ClaimStatus, Contradiction, FactField, Speaker
from payer_sim import ScriptedPayer

from .fakes import FakeLLM
from .helpers import CLAIMS, run_script
from .scripted_calls import replies


class LeadingComposer(FakeLLM):
    """Composer that asks leading questions containing invented facts."""

    def text(self, messages, *, run_name, metadata):
        self.calls.append({"run_name": run_name, "messages": messages, "metadata": metadata})
        return "Can you confirm the denial code is CO-50 and the appeal deadline is March 1, 2027?"


def test_invented_facts_in_agent_questions_are_never_said_to_the_payer():
    result, _ = run_script("CLM-1001", "CLM-1001", llm=LeadingComposer())
    agent_lines = " ".join(t.text for t in result.transcript if t.speaker == Speaker.AGENT)
    assert "CO-50" not in agent_lines
    assert "March 1, 2027" not in agent_lines


def test_payer_verification_questions_do_not_use_up_the_ask_budget():
    script = [
        "Can I get the patient's date of birth?",
        "And what's the provider NPI?",
        "And the billed amount?",
        *replies("CLM-1001"),
    ]
    result, _ = run_script("", "CLM-1001", payer=ScriptedPayer(script))
    assert result.note.claim_status == ClaimStatus.DENIED
    assert result.note.denial_code == "CO-197"


def test_a_hanging_payer_line_times_out():
    class Hanging:
        def respond(self, message):
            time.sleep(0.5)
            return "late reply"

    settings = Settings(payer_timeout_s=0.05)
    start = time.monotonic()
    result, _ = run_script("", "CLM-1003", payer=Hanging(), settings=settings)
    assert result.note.call_outcome == CallOutcome.PAYER_UNRESPONSIVE
    assert time.monotonic() - start < 1.2  # 3 attempts x 0.05s, not 3 x 0.5s


def test_unexpected_exceptions_from_the_chat_model_become_llm_unavailable():
    from langchain_core.runnables import RunnableLambda

    def boom(_):
        raise ValueError("unexpected")

    llm = LangChainChatLLM(RunnableLambda(boom), "x")
    try:
        llm.text([("human", "hi")], run_name="t", metadata={})
    except LLMUnavailableError:
        pass
    else:
        raise AssertionError("expected LLMUnavailableError")


def test_clarification_prompt_uses_plain_words_not_enum_codes():
    c = Contradiction(
        field=FactField.CLAIM_STATUS, first_value="pending_review", first_turn=1,
        second_value="pending_info_requested", second_turn=3,
    )
    user = compose_messages(system="s", claim=CLAIMS["CLM-1003"], transcript=[], targets=[FactField.CLAIM_STATUS],
                            clarify=c, max_chars=2000)[1][1]
    goal = user.split("YOUR GOAL FOR THIS TURN:")[1]
    assert "pending_review" not in goal and "pending_info_requested" not in goal
