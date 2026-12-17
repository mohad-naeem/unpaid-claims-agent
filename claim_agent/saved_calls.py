"""Finished calls saved to disk, so the app can show them without re-running anything.

scripts/record_sample_calls.py runs real calls and saves them here. SavedCall is a
read-only stand-in for a finished CallSession: it has the same attributes the app
reads, so the app draws it exactly like a call it just ran.
"""

from __future__ import annotations

import json
from dataclasses import asdict
from datetime import date
from pathlib import Path

from .schemas import CallNote, Claim, Contradiction, RejectedFact, SecurityFlag, Turn, VerifiedFact
from .session import CallSession, StepRecord

SAMPLES_DIR = Path(__file__).resolve().parent.parent / "data" / "sample_calls"

_LISTS = {
    "transcript": Turn,
    "facts": VerifiedFact,
    "rejected_facts": RejectedFact,
    "contradictions": Contradiction,
    "security_flags": SecurityFlag,
}


def save_call(session: CallSession, path: Path, *, label: str, description: str, model: str) -> None:
    state = session.state
    data = {
        "label": label,
        "description": description,
        "model": model,
        "recorded_on": date.today().isoformat(),
        "as_of": session.as_of.isoformat(),
        "thread_id": session.thread_id,
        "payer_mode": session.payer_mode,
        "trace_url": session.trace_url,
        "claim": session.claim.model_dump(mode="json"),
        "note": session.note.model_dump(mode="json") if session.note else None,
        "steps": [asdict(s) for s in session.steps],
        "state": {
            "agent_turns": state.get("agent_turns", 0),
            "errors": list(state.get("errors", [])),
            "events": list(state.get("events", [])),
            **{k: [x.model_dump(mode="json") for x in state.get(k, [])] for k in _LISTS},
        },
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2))


class SavedCall:
    """A finished call loaded from disk. Read-only; the app never steps it."""

    status = "done"
    done = True
    next_node = None
    stop_requested = False

    def __init__(self, data: dict) -> None:
        self.label: str = data["label"]
        self.description: str = data["description"]
        self.model: str = data["model"]
        self.recorded_on: str = data["recorded_on"]
        self.as_of = date.fromisoformat(data["as_of"])
        self.thread_id: str = data["thread_id"]
        self.payer_mode: str = data["payer_mode"]
        self.trace_url: str | None = data.get("trace_url")
        self.claim = Claim.model_validate(data["claim"])
        self.note = CallNote.model_validate(data["note"]) if data.get("note") else None
        self.steps = [StepRecord(**{**s, "events": tuple(s["events"])}) for s in data["steps"]]
        raw = data["state"]
        self.state = {
            "agent_turns": raw["agent_turns"],
            "errors": raw["errors"],
            "events": raw["events"],
            **{k: [cls.model_validate(x) for x in raw[k]] for k, cls in _LISTS.items()},
            "note": self.note,
        }

    @property
    def elapsed_seconds(self) -> float:
        return sum(s.seconds for s in self.steps)

    @property
    def llm_calls(self) -> int:
        from .session import LLM_STEPS

        return sum(1 for s in self.steps if s.node in LLM_STEPS)


def load_saved_calls(directory: Path = SAMPLES_DIR) -> list[SavedCall]:
    return [SavedCall(json.loads(p.read_text())) for p in sorted(directory.glob("*.json"))]
