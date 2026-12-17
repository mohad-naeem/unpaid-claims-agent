"""The only way the agent can reach the payer.

Like a phone line: the agent says something and hears something back. The agent
never sees how the other side produces its answers. Returning None (or raising)
means "no answer".
"""

from __future__ import annotations

from typing import Protocol


class PayerChannel(Protocol):
    def respond(self, agent_message: str) -> str | None: ...
