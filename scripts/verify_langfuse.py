"""Check that Langfuse really records a claim follow-up, without spending LLM credits.

Runs CLM-1003 with the test fake LLM for the agent and a LangChain fake chat model
for the payer simulator (so the simulator's call is a real LangChain generation),
then reads the trace back from the Langfuse public API and prints what was stored.

    .venv/bin/python scripts/verify_langfuse.py            # one-shot run (CLI, tests)
    .venv/bin/python scripts/verify_langfuse.py --stepped  # step-by-step run, as the app does it
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from langchain_core.language_models.fake_chat_models import FakeListChatModel  # noqa: E402

from claim_agent.config import Settings  # noqa: E402
from claim_agent.llm import LangChainChatLLM  # noqa: E402
from claim_agent.observability import Tracing, langfuse_enabled  # noqa: E402
from claim_agent.runner import run_follow_up  # noqa: E402
from claim_agent.session import CallSession  # noqa: E402
from claim_agent.state import Deps  # noqa: E402
from payer_sim import LLMPayerSimulator  # noqa: E402
from tests.fakes import FakeLLM  # noqa: E402
from tests.helpers import AS_OF, CLAIMS  # noqa: E402
from tests.scripted_calls import replies  # noqa: E402


class VerificationLLM(FakeLLM):
    """Fake extraction and note, but questions go through the real LangChain chain path
    (LangChainChatLLM with a fake chat model) so prompt linking is exercised for free."""

    def __init__(self) -> None:
        super().__init__()
        chat = FakeListChatModel(responses=["Could you tell me the expected decision date and a reference number?"])
        self._lc = LangChainChatLLM(chat, "fake-chat")

    def text(self, messages, *, run_name, metadata):
        self.calls.append({"run_name": run_name, "messages": messages, "metadata": metadata})
        return self._lc.text(messages, run_name=run_name, metadata=metadata)


def main() -> int:
    if not langfuse_enabled():
        print("Langfuse is not configured (LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY).")
        return 1
    claim = CLAIMS["CLM-1003"]
    payer = LLMPayerSimulator(
        claim.claim_id, claim.payer_name, chat=FakeListChatModel(responses=[r for r in replies("CLM-1003") if r])
    )
    stepped = "--stepped" in sys.argv
    if stepped:
        call = CallSession(
            claim, llm=VerificationLLM(), settings=Settings(), simulator=payer, as_of=AS_OF, tags=["verification-run"]
        )
        note = call.run_to_end()
        trace_id, trace_url = call.tracing.trace_id, call.trace_url
        print(f"stepped run: {len(call.steps)} steps, each its own graph invocation")
    else:
        tracing = Tracing.start()
        tracing.extra_tags.append("verification-run")
        result = run_follow_up(
            claim, Deps(llm=VerificationLLM(), payer=payer, settings=Settings()), as_of=AS_OF, tracing=tracing
        )
        note, trace_id, trace_url = result.note, result.trace_id, result.trace_url
    print(f"run finished: status={note.claim_status.value} trace_id={trace_id}")
    print(f"prompt versions used: {note.prompt_versions}")
    print(f"trace url: {trace_url}")

    from langfuse import get_client

    api = get_client().api
    obs, scores = [], []
    for _ in range(20):  # ingestion is asynchronous
        obs = api.observations.get_many(trace_id=trace_id, limit=100).data
        scores = api.scores.get_many(trace_id=trace_id).data
        if obs and len(scores) >= 3:
            break
        time.sleep(3)
    if not obs:
        print("trace not found yet")
        return 1

    # The v2 API returns only core+basic fields unless asked; input/output come back as JSON strings.
    obs = api.observations.get_many(trace_id=trace_id, limit=100, fields="core,basic,io,metadata,prompt").data
    by_id = {o.id: o for o in obs}

    def load(raw):
        return json.loads(raw) if isinstance(raw, str) else (raw or {})

    # Top level = no parent in this trace. A stepped run pins the trace id, and Langfuse then
    # gives each step a parent id that is not a stored observation, so check membership.
    roots = sorted((o for o in obs if o.parent_observation_id not in by_id), key=lambda o: o.start_time)
    root = roots[0]
    meta = root.metadata or {}
    print(f"\nobservations in this one trace: {len(obs)} ({len(roots)} top-level)  session_id={root.session_id}")
    print("trace metadata:", {k: meta[k] for k in ("claim_id", "agent_model", "prompt_versions", "max_turns") if k in meta})
    for column, value in (("traceName", "claim-follow-up"), ("tags", "verification-run")):
        kind, op = ("string", "=") if column == "traceName" else ("arrayOptions", "any of")
        f = json.dumps([{"type": kind, "column": column, "operator": op, "value": value if kind == "string" else [value]}])
        hits = {o.trace_id for o in api.observations.get_many(limit=50, filter=f).data}
        print(f"{column} '{value}' stored on this trace: {trace_id in hits}")
    print("scores:", sorted((sc.name, getattr(sc, "value", None)) for sc in scores))
    root_ids = {r.id for r in roots}
    seq = [o.name for o in sorted(obs, key=lambda o: o.start_time) if o.parent_observation_id in root_ids]
    print("node sequence:", " -> ".join(seq))
    for o in obs:
        if o.type == "GENERATION":
            parent = by_id[o.parent_observation_id].name if o.parent_observation_id in by_id else None
            print(f"generation '{o.name}' nested under '{parent}' -> prompt {o.prompt_name} v{o.prompt_version}")
    for o in sorted(obs, key=lambda o: o.start_time):
        if o.name == "route":
            out = load(o.output)
            print(f"routing: {out.get('next_action')} | {out.get('route_reason')}")
    out = load(roots[-1].output)
    note = out.get("note") or {}
    print(f"final note in trace output: {bool(note)}  status={note.get('claim_status')}  "
          f"escalation_reasons={out.get('escalation_reasons')}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
