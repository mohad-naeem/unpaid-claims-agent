"""Prompts are managed and versioned in Langfuse Prompt Management.

* Source of truth at runtime: the Langfuse prompt version carrying LANGFUSE_PROMPT_LABEL
  (default "production"). Edit it in the Langfuse UI, or edit the local file and run
  scripts/sync_prompts.py, which creates a new version only when the text changed.
* Fallback: the local file (prompts/*_vN.txt) when Langfuse is disabled, unreachable or
  the prompt does not exist there yet. Tests always use the local files.
* Trace linking: Prompt.trace_metadata() carries the Langfuse prompt client under the
  `langfuse_prompt` key, which the native Langfuse LangChain handler uses to link the
  next generation to that exact prompt version.

Generic on purpose: it knows nothing about which prompts exist.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from .observability import langfuse_enabled

log = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 60


def prompt_label() -> str:
    return os.getenv("LANGFUSE_PROMPT_LABEL", "production")


@dataclass(frozen=True)
class Prompt:
    name: str  # the Langfuse prompt name
    text: str
    version: str  # Langfuse version number, or the local file version ("v1")
    source: Literal["langfuse", "local"]
    client: Any | None = field(default=None, compare=False, repr=False)

    @property
    def id(self) -> str:
        return f"{self.source}:{self.version}"

    def compile(self, **variables: str) -> str:
        """Fill {{variable}} placeholders (Langfuse syntax). Other braces are left alone."""
        text = self.text
        for key, value in variables.items():
            text = text.replace("{{" + key + "}}", str(value))
        missing = re.findall(r"\{\{\s*(\w+)\s*\}\}", text)
        if missing:
            raise KeyError(f"prompt {self.name} has unfilled variables: {missing}")
        return text

    def trace_metadata(self) -> dict:
        meta: dict = {"prompt_name": self.name, "prompt_version": self.version, "prompt_source": self.source}
        if self.client is not None:
            meta["langfuse_prompt"] = self.client  # read by the Langfuse callback handler to link the generation
        return meta


def local_version(path: Path) -> str:
    match = re.search(r"_(v\d+)\.txt$", path.name)
    return match.group(1) if match else "v0"


def get_prompt(name: str, local_path: Path) -> Prompt:
    local = Prompt(name=name, text=local_path.read_text().strip(), version=local_version(local_path), source="local")
    if not langfuse_enabled():
        return local
    try:
        from langfuse import get_client

        client = get_client().get_prompt(
            name,
            label=prompt_label(),
            type="text",
            cache_ttl_seconds=CACHE_TTL_SECONDS,
            fallback=local.text,
            max_retries=1,
            fetch_timeout_seconds=5,
        )
    except Exception as exc:  # prompt management must never stop a call
        log.warning("Using local prompt %s: Langfuse fetch failed (%s)", name, exc)
        return local
    if getattr(client, "is_fallback", False):
        log.warning("Using local prompt %s: not found in Langfuse with label %r", name, prompt_label())
        return local
    return Prompt(name=name, text=client.prompt.strip(), version=str(client.version), source="langfuse", client=client)
