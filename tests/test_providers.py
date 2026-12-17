"""Provider switch (Gemini default, OpenAI optional). Offline: no request leaves the machine."""

import pytest
from langchain_core.runnables import RunnableLambda
from langchain_google_genai.chat_models import (
    GoogleAPIError,
    GoogleAuthenticationError,
    GoogleInvalidRequestError,
    GoogleRateLimitError,
)

from claim_agent.config import Settings
from claim_agent.llm import (
    GeminiChatLLM,
    LangChainChatLLM,
    LLMUnavailableError,
    OpenAIChatLLM,
    StructuredOutputError,
    check_gemini_key,
    classify_error,
    make_chat,
    make_llm,
)
from claim_agent.schemas import TurnExtraction


@pytest.fixture
def clean_env(monkeypatch):
    for var in ("LLM_PROVIDER", "GEMINI_MODEL", "OPENAI_MODEL", "PAYER_SIM_MODEL", "GEMINI_THINKING_LEVEL"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-real")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test-not-real")
    return monkeypatch


def test_gemini_is_the_default_provider(clean_env):
    s = Settings.from_env()
    assert (s.provider, s.model, s.payer_model) == ("gemini", "gemini-3.8-flash", "gemini-3.8-flash")
    assert isinstance(make_llm(s), GeminiChatLLM)


def test_openai_can_still_be_selected(clean_env):
    clean_env.setenv("LLM_PROVIDER", "OpenAI")
    clean_env.setenv("OPENAI_MODEL", "gpt-4.1")
    s = Settings.from_env()
    assert (s.provider, s.model, s.payer_model) == ("openai", "gpt-4.1", "gpt-4.1")
    assert isinstance(make_llm(s), OpenAIChatLLM)


def test_model_overrides_are_per_provider(clean_env):
    clean_env.setenv("OPENAI_MODEL", "gpt-4.1")  # ignored while the provider is gemini
    clean_env.setenv("PAYER_SIM_MODEL", "gemini-3.8-flash-lite")
    s = Settings.from_env()
    assert (s.model, s.payer_model) == ("gemini-3.8-flash", "gemini-3.8-flash-lite")


def test_unknown_provider_is_rejected(clean_env):
    clean_env.setenv("LLM_PROVIDER", "llama")
    with pytest.raises(ValueError, match="LLM_PROVIDER"):
        Settings.from_env()


def test_gemini_3_keeps_its_default_temperature(clean_env):
    assert make_chat("gemini", "gemini-3.8-flash", timeout=5, max_retries=0).temperature is None
    assert make_chat("gemini", "gemini-2.5-pro", timeout=5, max_retries=0).temperature == 0.0


@pytest.mark.parametrize(
    "exc, expected",
    [
        (GoogleInvalidRequestError("Invalid JSON payload: schema field not supported"), StructuredOutputError),
        (GoogleInvalidRequestError("API key not valid. Please pass a valid API key."), LLMUnavailableError),
        (GoogleAuthenticationError("unauthenticated"), LLMUnavailableError),
        (GoogleRateLimitError("quota exceeded"), LLMUnavailableError),
        (GoogleAPIError(code=503, response_json={"error": {"message": "overloaded"}}), LLMUnavailableError),
        (ValueError("could not parse"), StructuredOutputError),
    ],
)
def test_gemini_errors_are_classified(exc, expected):
    assert isinstance(classify_error(exc), expected)


class _RaisingChat(RunnableLambda):
    """Chat model stand-in whose structured runnable raises the given error."""

    def __init__(self, exc):
        super().__init__(lambda x: x)
        self.exc = exc

    def with_structured_output(self, schema, **kwargs):
        def boom(_):
            raise self.exc

        return RunnableLambda(boom)


def test_a_gemini_outage_during_extraction_is_reported_as_unavailable():
    llm = LangChainChatLLM(_RaisingChat(GoogleRateLimitError("quota exceeded")), "gemini-3.8-flash")
    with pytest.raises(LLMUnavailableError):
        llm.structured(TurnExtraction, [("human", "hi")], run_name="extract_facts", metadata={})


def test_missing_gemini_key_fails_before_any_request(monkeypatch):
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    ok, message = check_gemini_key()
    assert not ok and "GOOGLE_API_KEY" in message


def test_gemini_3_thinks_low_by_default_and_env_can_restore_the_model_default(clean_env):
    assert Settings.from_env().thinking_level == "low"
    assert make_chat("gemini", "gemini-3.8-flash", timeout=5, max_retries=0, thinking_level="low").thinking_level == "low"
    assert make_llm(Settings.from_env())._chat.thinking_level == "low"
    clean_env.setenv("GEMINI_THINKING_LEVEL", "")
    assert Settings.from_env().thinking_level is None
    clean_env.setenv("GEMINI_THINKING_LEVEL", "MEDIUM")
    assert Settings.from_env().thinking_level == "medium"


def test_thinking_level_is_not_sent_to_gemini_2(clean_env):
    chat = make_chat("gemini", "gemini-2.5-flash", timeout=5, max_retries=0, thinking_level="low")
    assert getattr(chat, "thinking_level", None) is None


GEMINI_3_REPLY = [  # the shape Gemini 3 returns with thinking on: text plus a thought signature
    {"type": "text", "text": "The claim was denied on November 20, 2026.", "extras": {"signature": "Eq0BCqoBAVjVB3u8"}},
]


def test_simulated_payer_reply_is_plain_text_not_gemini_parts():
    from langchain_core.messages import AIMessage

    from payer_sim import LLMPayerSimulator

    sim = LLMPayerSimulator("CLM-1001", "Maplestone Health Plan (fictional)",
                            chat=RunnableLambda(lambda _: AIMessage(content=GEMINI_3_REPLY)))
    assert sim.respond("What is the status?") == "The claim was denied on November 20, 2026."


def test_agent_text_call_drops_thinking_and_signatures():
    from langchain_core.messages import AIMessage

    parts = [{"type": "thinking", "thinking": "plan the question"}, *GEMINI_3_REPLY]
    llm = LangChainChatLLM(RunnableLambda(lambda _: AIMessage(content=parts)), "gemini-3.8-flash")
    assert llm.text([("human", "hi")], run_name="compose_question", metadata={}) == GEMINI_3_REPLY[0]["text"]
