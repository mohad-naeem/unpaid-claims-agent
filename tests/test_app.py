"""The Streamlit app, driven headlessly (streamlit.testing.AppTest) with the fake LLM and scripted payer."""

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from payer_sim import ScriptedPayer

from .fakes import FakeLLM
from .scripted_calls import replies

APP = str(Path(__file__).resolve().parent.parent / "app.py")


@pytest.fixture
def app(monkeypatch):
    monkeypatch.setattr("claim_agent.llm.check_llm_key", lambda provider: (True, "ok"))
    monkeypatch.setattr("claim_agent.llm.make_llm", lambda settings: FakeLLM())
    monkeypatch.setattr(
        "payer_sim.make_payer", lambda claim_id, payer_name, behavior="cooperative", **kw: ScriptedPayer(replies(claim_id))
    )
    at = AppTest.from_file(APP, default_timeout=60)
    at.session_state["samples_loaded"] = True  # start with no saved sample calls; tests/test_saved_calls.py covers them
    at.run()
    assert not at.exception
    return at


def button(at, label):
    return next(b for b in at.button if b.label == label)


def start(at, *, human=False, paused=False):
    if human:
        at.sidebar.radio[0].set_value("Me")
    at.sidebar.checkbox[0].set_value(paused)
    at.sidebar.button[0].click().run()
    assert not at.exception


def texts(elements):
    return [e.value for e in elements]


def metric(at, label):
    return next(m.value for m in at.metric if m.label == label)


def test_a_simulated_call_runs_to_the_note(app):
    start(app)
    assert "Call finished." in texts(app.markdown)
    assert any("denial needs review" in e for e in texts(app.error))
    assert any(m.startswith("## Call note: CLM-1001") for m in texts(app.markdown))


def test_start_paused_then_step_then_run(app):
    start(app, paused=True)
    assert metric(app, "Steps") == "0"
    button(app, "⏭ Step").click().run()
    assert metric(app, "Steps") == "1"
    assert any("Paused · next: **Waiting for the payer's reply**" in m for m in texts(app.markdown))
    button(app, "▶ Run").click().run()
    assert "Call finished." in texts(app.markdown)


def test_playing_the_payer_and_ending_the_call_early(app):
    start(app, human=True)
    assert any("your reply as the payer" in m for m in texts(app.markdown))
    app.chat_input[0].set_value(replies("CLM-1001")[0]).run()  # "denied"
    assert any("your reply as the payer" in m for m in texts(app.markdown))
    button(app, "⏹ End call").click().run()
    assert "Call finished." in texts(app.markdown)
    banner = " ".join(texts(app.error))
    assert "stopped by operator" in banner and "denial needs review" in banner


def test_taking_over_mid_call_and_handing_back(app):
    start(app, paused=True)
    for _ in range(3):
        button(app, "⏭ Step").click().run()
    next(r for r in app.radio if r.label == "Payer").set_value("Me").run()
    button(app, "▶ Run").click().run()
    assert any("your reply as the payer" in m for m in texts(app.markdown))
    next(r for r in app.radio if r.label == "Payer").set_value("Simulator (AI)").run()
    assert "Call finished." in texts(app.markdown)
    assert not app.exception


def test_starting_a_second_call_pauses_the_first(app):
    start(app, paused=True)
    button(app, "⏭ Step").click().run()
    box = app.sidebar.selectbox[0]
    box.set_value(next(o for o in box.options if o.startswith("CLM-1003")))
    start(app, paused=True)
    opened = [b.label for b in app.sidebar.button if b.key and b.key.startswith("open_")]
    assert [o.split(" · ")[0] for o in opened] == ["CLM-1003", "CLM-1001"]
    assert "paused · 1 steps" in texts(app.sidebar.caption)
    assert metric(app, "Steps") == "0"  # the new call is on screen
    next(b for b in app.sidebar.button if b.label == opened[1]).click().run()
    assert metric(app, "Steps") == "1"  # back on the first call, still paused where it was
