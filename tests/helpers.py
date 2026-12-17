from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from claim_agent.config import Settings
from claim_agent.runner import FollowUpResult, load_claims, run_follow_up
from claim_agent.state import Deps
from payer_sim import ScriptedPayer

from .fakes import FakeLLM
from .scripted_calls import replies

AS_OF = date(2026, 12, 17)  # fixed "today" so deadline rules are repeatable
CLAIMS = load_claims()
EXPECTED = json.loads((Path(__file__).parent / "expected_outcomes.json").read_text())


def run_script(
    script: str,
    claim_id: str = "CLM-1001",
    *,
    llm: FakeLLM | None = None,
    settings: Settings | None = None,
    payer=None,
) -> tuple[FollowUpResult, FakeLLM]:
    llm = llm or FakeLLM()
    payer = payer or ScriptedPayer(replies(script))
    result = run_follow_up(
        CLAIMS[claim_id],
        Deps(llm=llm, payer=payer, settings=settings or Settings()),
        as_of=AS_OF,
    )
    return result, llm
