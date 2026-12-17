"""Optional Langfuse tracing through Langfuse's native LangChain/LangGraph callback.

What the native CallbackHandler records by itself (no custom code):
  * one trace per graph invocation, with every node as a nested observation
    (a call run step by step pins one trace id, so it is still one trace per call)
  * routing: each node's output includes next_action / route_reason / events
  * every LLM call as a generation: prompt, output, tokens, cost, latency
  * the payer simulator's LLM call nested under payer_respond
  * validation failures and retries (repeated draft_note / validate_note nodes)
  * final state as trace output (note, escalation reasons, transcript)

What this module adds (small and deliberate):
  * trace attributes via the handler's documented langfuse_* metadata keys
  * three trace scores after the run (escalated, claim_status, note_source),
    because these are only known at the end and are what a dashboard filters on

Enabled only when LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set and
LANGFUSE_TRACING_ENABLED is not "false".
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

from .config import Settings
from .schemas import CallNote

log = logging.getLogger(__name__)


def langfuse_enabled() -> bool:
    if os.getenv("LANGFUSE_TRACING_ENABLED", "true").strip().lower() in {"false", "0", "no", "off"}:
        return False
    return bool(os.getenv("LANGFUSE_PUBLIC_KEY") and os.getenv("LANGFUSE_SECRET_KEY"))


@dataclass
class Tracing:
    handler: Any | None = None
    extra_tags: list[str] = field(default_factory=list)
    fixed_trace_id: str | None = None

    @classmethod
    def start(cls, trace_seed: str | None = None) -> "Tracing":
        """trace_seed pins the trace id (derived from the seed, e.g. the call's thread_id).

        Needed when one call runs as several graph invocations (the app runs it step by
        step so a person can pause it): every invocation then lands in the same trace.
        """
        if not langfuse_enabled():
            return cls(None)
        try:
            from langfuse import Langfuse
            from langfuse.langchain import CallbackHandler

            if trace_seed is None:
                return cls(CallbackHandler())
            trace_id = Langfuse.create_trace_id(seed=trace_seed)
            return cls(CallbackHandler(trace_context={"trace_id": trace_id}), fixed_trace_id=trace_id)
        except Exception as exc:  # tracing must never break a call
            log.warning("Langfuse disabled: %s", exc)
            return cls(None)

    @property
    def enabled(self) -> bool:
        return self.handler is not None

    def callbacks(self) -> list:
        return [self.handler] if self.handler else []

    def metadata(
        self,
        *,
        claim_id: str,
        thread_id: str,
        settings: Settings,
        model: str,
        prompt_versions: dict[str, str],
        payer_mode: str,
    ) -> dict:
        """Trace attributes. Keys starting with langfuse_ are read by the handler."""
        return {
            "langfuse_trace_name": "claim-follow-up",
            "langfuse_session_id": thread_id,
            "langfuse_tags": ["claim-follow-up", f"claim:{claim_id}", f"payer:{payer_mode}", *self.extra_tags],
            "claim_id": claim_id,
            "agent_model": model,
            "prompt_versions": ",".join(f"{k}={v}" for k, v in sorted(prompt_versions.items())),
            "prompt_label": os.getenv("LANGFUSE_PROMPT_LABEL", "production"),
            "max_turns": settings.max_turns,
        }

    @property
    def trace_id(self) -> str | None:
        if not self.handler:
            return None
        return self.fixed_trace_id or getattr(self.handler, "last_trace_id", None)

    def trace_url(self) -> str | None:
        if not self.enabled or not self.trace_id:
            return None
        try:
            from langfuse import get_client

            return get_client().get_trace_url(trace_id=self.trace_id)
        except Exception:
            return None

    def record_outcome(self, note: CallNote) -> None:
        if not self.enabled or not self.trace_id:
            return
        try:
            from langfuse import get_client

            client = get_client()
            reasons = ", ".join(r.value for r in note.escalation_reasons) or "none"
            client.create_score(
                trace_id=self.trace_id, name="escalated", value=1.0 if note.escalation_required else 0.0,
                data_type="BOOLEAN", comment=reasons,
            )
            client.create_score(
                trace_id=self.trace_id, name="claim_status", value=note.claim_status.value, data_type="CATEGORICAL"
            )
            client.create_score(
                trace_id=self.trace_id, name="note_source", value=note.generated_by, data_type="CATEGORICAL"
            )
        except Exception as exc:
            log.warning("Could not record Langfuse scores: %s", exc)

    def flush(self) -> None:
        if not self.enabled:
            return
        try:
            from langfuse import get_client

            get_client().flush()
        except Exception as exc:
            log.warning("Langfuse flush failed: %s", exc)
