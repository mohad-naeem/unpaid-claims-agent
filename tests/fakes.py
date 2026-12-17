"""A fake LLM that follows the real LLMClient protocol.

* extraction: looks up the payer reply in the script's fact book (or a custom function)
* compose:    echoes the goal line from the real prompt
* note:       by default writes a faithful draft from the <verified_facts> block of the
              real prompt; can be told to return malformed or fabricated output per attempt
"""

from __future__ import annotations

import json
import re
from typing import Callable

from pydantic import ValidationError

from claim_agent.llm import LLMUnavailableError, StructuredOutputError
from claim_agent.schemas import CallNoteDraft, ExtractedFact, FactField, TurnExtraction

from .scripted_calls import fact_book

_PAYER = re.compile(r"<payer_message>\n(.*?)\n</payer_message>", re.S)
_VERIFIED = re.compile(r"<verified_facts>\n(.*?)\n</verified_facts>", re.S)
_GOAL = re.compile(r"YOUR GOAL FOR THIS TURN:\n(.*)$", re.S)


def faithful_draft(user_message: str) -> CallNoteDraft:
    verified = json.loads(_VERIFIED.search(user_message).group(1))
    kwargs: dict = {f.value: None for f in FactField}
    kwargs["claim_status"] = verified.get("claim_status", {}).get("value", "unknown")
    kwargs["documents_requested"] = []
    evidence = []
    for name, entry in verified.items():
        if isinstance(entry, list):
            kwargs[name] = [e["value"] for e in entry]
            evidence += [{"field": name, "quote": e["quote"]} for e in entry]
        else:
            value = entry["value"]
            kwargs[name] = float(value) if name == "paid_amount" else value
            evidence.append({"field": name, "quote": entry["quote"]})
    return CallNoteDraft.model_validate(
        {
            **kwargs,
            "evidence": evidence,
            "summary": "Summary of what the representative said on the call.",
            "next_steps": ["Act on the verified facts in this note."],
        }
    )


def malformed(_: str) -> CallNoteDraft:
    """Output that fails the real Pydantic validators (bad date, empty steps, no evidence)."""
    bad = '{"claim_status": "denied", "denial_code": "CO-197", "payment_date": "Nov 14", "summary": "x", "next_steps": []}'
    try:
        CallNoteDraft.model_validate_json(bad)
    except ValidationError as exc:
        raise StructuredOutputError(str(exc)) from exc
    raise AssertionError("expected validation to fail")


def fabricate(user_message: str) -> CallNoteDraft:
    """Valid schema, but invents a denial code and a quote the payer never said."""
    draft = faithful_draft(user_message).model_dump()
    draft["denial_code"] = "CO-50"
    draft["evidence"] = [e for e in draft["evidence"] if e["field"] != "denial_code"]
    draft["evidence"].append({"field": "denial_code", "quote": "The denial code is CO-50"})
    return CallNoteDraft.model_validate(draft)


def invented_date_in_steps(user_message: str) -> CallNoteDraft:
    draft = faithful_draft(user_message).model_dump()
    draft["next_steps"] = ["Call the payer back on March 1, 2027 to check the appeal."]
    return CallNoteDraft.model_validate(draft)


def unavailable(_: str) -> CallNoteDraft:
    raise LLMUnavailableError("AuthenticationError: invalid api key (simulated)")


NoteBehavior = Callable[[str], CallNoteDraft]


class FakeLLM:
    model_name = "fake-llm"

    def __init__(
        self,
        *,
        notes: list[NoteBehavior] | None = None,
        extract: Callable[[str], TurnExtraction] | None = None,
        compose_fails: bool = False,
    ) -> None:
        self._book = fact_book()
        self._notes = list(notes or [])
        self._extract = extract
        self._compose_fails = compose_fails
        self.calls: list[dict] = []

    def _user(self, messages) -> str:
        return next(text for role, text in messages if role == "human")

    def structured(self, schema, messages, *, run_name, metadata):
        user = self._user(messages)
        self.calls.append({"run_name": run_name, "messages": messages, "metadata": metadata})
        if schema is TurnExtraction:
            payer_text = _PAYER.search(user).group(1)
            if self._extract is not None:
                return self._extract(payer_text)
            facts = [ExtractedFact(field=f, value=v, quote=q) for f, v, q in self._book.get(payer_text, [])]
            return TurnExtraction(facts=facts)
        if schema is CallNoteDraft:
            behavior = self._notes.pop(0) if self._notes else faithful_draft
            return behavior(user)
        raise AssertionError(f"unexpected schema {schema}")

    def text(self, messages, *, run_name, metadata):
        self.calls.append({"run_name": run_name, "messages": messages, "metadata": metadata})
        if self._compose_fails:
            raise LLMUnavailableError("simulated outage")
        goal = _GOAL.search(self._user(messages)).group(1).strip()
        return f"(agent) {goal}"

    def runs(self, name: str) -> list[dict]:
        return [c for c in self.calls if c["run_name"] == name]
