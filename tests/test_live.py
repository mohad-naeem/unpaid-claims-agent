"""Real LLM calls (LLM_PROVIDER: Gemini by default, or OpenAI). Skipped by default (costs money). Run: pytest -m live

Uses the LLM payer simulator for the two demo claims (denied, no response on file).
LLM output varies, so this checks outcomes, not exact wording.
"""

import os

import pytest

from claim_agent.config import Settings
from claim_agent.llm import make_llm
from claim_agent.runner import run_follow_up
from claim_agent.state import Deps
from payer_sim import make_payer

from .helpers import AS_OF, CLAIMS, EXPECTED

pytestmark = pytest.mark.live


_KEY_VARS = {"gemini": ("GOOGLE_API_KEY", "GEMINI_API_KEY"), "openai": ("OPENAI_API_KEY",)}


@pytest.mark.skipif(
    not any(os.getenv(v) for v in _KEY_VARS[Settings.from_env().provider]), reason="no API key for LLM_PROVIDER"
)
@pytest.mark.parametrize("claim_id", ["CLM-1001", "CLM-1002"])
def test_live_demo_claims(claim_id):
    settings = Settings.from_env()
    claim = CLAIMS[claim_id]
    llm = make_llm(settings)
    payer = make_payer(
        claim_id, claim.payer_name, model=settings.payer_model, provider=settings.provider,
        thinking_level=settings.thinking_level,
    )
    result = run_follow_up(claim, Deps(llm=llm, payer=payer, settings=settings), as_of=AS_OF)
    note = result.note
    exp = EXPECTED[claim_id]
    assert note.claim_status.value == exp["claim_status"]
    assert set(exp["escalation_reasons"]) <= {r.value for r in note.escalation_reasons}
