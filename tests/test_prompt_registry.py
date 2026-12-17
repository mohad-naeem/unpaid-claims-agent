"""Langfuse prompt management: version selection, fallback, and trace-link metadata."""

from types import SimpleNamespace

import langfuse
import pytest

from claim_agent import prompt_registry, prompts
from claim_agent.prompt_registry import Prompt, get_prompt

from .fakes import FakeLLM
from .helpers import run_script


class FakeLangfuse:
    def __init__(self, *, fallback=False, fail=False, version=7):
        self.fallback, self.fail, self.version = fallback, fail, version
        self.requests = []

    def get_prompt(self, name, **kwargs):
        self.requests.append((name, kwargs))
        if self.fail:
            raise ConnectionError("langfuse down")
        text = kwargs["fallback"] if self.fallback else f"LANGFUSE TEXT for {name}"
        return SimpleNamespace(name=name, prompt=text, version=self.version, is_fallback=self.fallback)


@pytest.fixture
def langfuse_on(monkeypatch):
    def install(client):
        monkeypatch.setattr(prompt_registry, "langfuse_enabled", lambda: True)
        monkeypatch.setattr(langfuse, "get_client", lambda *a, **k: client)
        return client

    return install


def test_local_files_are_used_when_langfuse_is_off():
    p = prompts.load("agent_system")
    assert (p.source, p.version, p.name) == ("local", "v1", "claims-agent-system")
    assert "langfuse_prompt" not in p.trace_metadata()


def test_production_label_version_is_used_and_linked(langfuse_on, monkeypatch):
    client = langfuse_on(FakeLangfuse(version=7))
    monkeypatch.setenv("LANGFUSE_PROMPT_LABEL", "production")
    p = prompts.load("note_writer")
    assert (p.source, p.version, p.text) == ("langfuse", "7", "LANGFUSE TEXT for claims-note-writer")
    assert p.trace_metadata()["langfuse_prompt"] is p.client
    name, kwargs = client.requests[-1]
    assert name == "claims-note-writer" and kwargs["label"] == "production" and kwargs["fallback"]


def test_every_agent_llm_call_carries_its_langfuse_prompt(langfuse_on):
    langfuse_on(FakeLangfuse(version=7))
    result, llm = run_script("CLM-1003", "CLM-1003", llm=FakeLLM())
    expected = {"extract_facts": "claims-extract-facts", "compose_question": "claims-agent-system",
                "draft_note": "claims-note-writer"}
    assert {c["run_name"] for c in llm.calls} == set(expected)
    for call in llm.calls:
        linked = call["metadata"]["langfuse_prompt"]
        assert linked.name == expected[call["run_name"]] and linked.version == 7
        assert call["messages"][0] == ("system", f"LANGFUSE TEXT for {linked.name}")  # same version used and linked
    assert result.note.prompt_versions == {k: "langfuse:7" for k in prompts.PROMPTS}


@pytest.mark.parametrize("client", [FakeLangfuse(fallback=True), FakeLangfuse(fail=True)])
def test_missing_or_unreachable_langfuse_falls_back_to_local_file(langfuse_on, client):
    langfuse_on(client)
    p = prompts.load("extract_facts")
    assert p.source == "local" and p.client is None
    assert p.text.startswith("You extract facts")


def test_compile_fills_variables_and_leaves_other_braces(tmp_path):
    f = tmp_path / "x_v2.txt"
    f.write_text('Hi {{name}}. File: {"a": {"b": 1}}')
    p = get_prompt("x", f)
    assert p.version == "v2"
    assert p.compile(name="Dana") == 'Hi Dana. File: {"a": {"b": 1}}'
    with pytest.raises(KeyError):
        Prompt(name="y", text="Hi {{name}}", version="v1", source="local").compile()
