"""State isolation between claims, and the agent's lack of access to hidden answers."""

import ast
import json
from pathlib import Path

from langchain_core.language_models.fake_chat_models import FakeListChatModel

from claim_agent.config import Settings
from claim_agent.runner import InteractiveSession
from claim_agent.state import Deps
from payer_sim import LLMPayerSimulator

from .fakes import FakeLLM
from .helpers import AS_OF, CLAIMS, EXPECTED, run_script
from .scripted_calls import replies

AGENT_DIR = Path(__file__).resolve().parent.parent / "claim_agent"


def test_sequential_claims_share_nothing():
    llm = FakeLLM()
    first, _ = run_script("CLM-1001", "CLM-1001", llm=llm)
    calls_before = len(llm.calls)
    second, _ = run_script("CLM-1003", "CLM-1003", llm=llm)

    assert first.thread_id != second.thread_id
    dumped = json.dumps([t.model_dump(mode="json") for t in second.transcript])
    dumped += json.dumps([f.model_dump(mode="json") for f in second.state["facts"]])
    for leaked in ("CLM-1001", "MSH-55120", "CO-197", "Avery"):
        assert leaked not in dumped
        assert leaked not in json.dumps([c["messages"] for c in llm.calls[calls_before:]])
    assert second.note.claim_status.value == EXPECTED["CLM-1003"]["claim_status"]


def test_interleaved_human_sessions_stay_separate():
    llm = FakeLLM()
    sessions = {
        cid: InteractiveSession(CLAIMS[cid], Deps(llm=llm, payer=None, settings=Settings()), as_of=AS_OF)
        for cid in ("CLM-1001", "CLM-1003")
    }
    scripts = {cid: replies(cid) for cid in sessions}
    for s in sessions.values():
        assert s.start() is not None
    while any(not s.done for s in sessions.values()):
        for cid, s in sessions.items():  # alternate between the two calls
            if not s.done:
                s.reply(scripts[cid].pop(0))
    for cid, s in sessions.items():
        assert s.note.claim_status.value == EXPECTED[cid]["claim_status"]
        assert s.note.claim_id == cid
    assert sessions["CLM-1001"].thread_id != sessions["CLM-1003"].thread_id


def test_agent_code_never_imports_the_simulator_or_reads_expected_outcomes():
    for path in AGENT_DIR.glob("*.py"):
        if path.name == "cli.py":  # entry point that wires the simulator in; not agent logic
            continue
        source = path.read_text()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
            else:
                continue
            assert not any(n.startswith(("payer_sim", "tests")) for n in names), (path.name, names)
        for forbidden in ("scenarios.json", "expected_outcomes", "payer_sim"):
            assert forbidden not in source, (path.name, forbidden)


def test_hidden_simulator_data_never_reaches_the_agent():
    claim = CLAIMS["CLM-1003"]
    fake_chat = FakeListChatModel(responses=[r for r in replies("CLM-1003") if r])
    sim = LLMPayerSimulator(claim.claim_id, claim.payer_name, chat=fake_chat)
    assert "ADJ-SECRET-4473" in sim._system  # the secret really is in the simulator's prompt

    result, llm = run_script("CLM-1003", "CLM-1003", payer=sim)
    everything_the_agent_saw = json.dumps([c["messages"] for c in llm.calls])
    final_state = json.dumps({k: str(v) for k, v in result.state.items()})
    for secret in ("ADJ-SECRET", "Priya", "2026-11-12"):
        assert secret not in everything_the_agent_saw
        assert secret not in final_state
    assert result.note.claim_status.value == "pending_review"
