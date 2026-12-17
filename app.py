"""Streamlit demo: follow-up calls on made-up claims that you can watch and steer.

    .venv/bin/streamlit run app.py

A call runs one step at a time (claim_agent.session.CallSession), and the page
redraws after every step, so you see each step as it happens. You can pause and
resume, step through by hand, take over the payer's side (and hand it back), or
end the call early and still get a note. Several calls can be open at once; only
the one on screen runs, and switching away pauses it.
"""

from __future__ import annotations

import json
import time
from datetime import date

import streamlit as st

from claim_agent.config import Settings
from claim_agent.evidence import current_values, quotes_for
from claim_agent.llm import check_llm_key, make_llm
from claim_agent.render import NODE_LABELS, note_markdown
from claim_agent.rules import STATUS_LABELS, missing_fields, status_of
from claim_agent.runner import load_claims
from claim_agent.saved_calls import SavedCall, load_saved_calls
from claim_agent.schemas import FIELD_LABELS, Speaker
from claim_agent.session import CallSession
from payer_sim import BEHAVIORS, make_payer

st.set_page_config(page_title="Unpaid claim follow-up agent", layout="wide")
st.title("Unpaid claim follow-up agent")
st.caption("All claims, patients and payers here are made up.")

settings = Settings.from_env()
claims = load_claims()


@st.cache_data(ttl=300, show_spinner=False)
def key_status(provider: str) -> tuple[bool, str]:
    return check_llm_key(provider)


ok, msg = key_status(settings.provider)
if not ok:
    st.error(msg)
    st.stop()

ss = st.session_state
ss.setdefault("calls", {})  # thread_id -> {"session", "behavior", "running", "step_once", "error", "notice"}
ss.setdefault("active", None)
if "samples_loaded" not in ss:  # finished sample calls (scripts/record_sample_calls.py), shown on open
    samples = load_saved_calls()
    for saved in reversed(samples):  # the sidebar lists newest first, so the first sample ends up on top
        ss.calls[saved.thread_id] = {
            "session": saved, "behavior": "cooperative", "running": False, "step_once": False,
            "error": None, "notice": None, "label": saved.label,
        }
    ss.active = samples[0].thread_id if samples else None
    ss.samples_loaded = True
PAYER_LABELS = {"simulated": "Simulator (AI)", "human": "Me"}
PAYER_MODES = {label: mode for mode, label in PAYER_LABELS.items()}


def new_call(claim_id: str, who: str, behavior: str, as_of: date, start_paused: bool) -> None:
    claim = claims[claim_id]
    # The simulator is created even when you play the payer, so you can hand the role to it mid-call.
    simulator = make_payer(
        claim.claim_id, claim.payer_name, behavior, model=settings.payer_model, provider=settings.provider,
        thinking_level=settings.thinking_level,
    )
    session = CallSession(
        claim, llm=make_llm(settings), settings=settings, simulator=simulator, payer_mode=who, as_of=as_of,
        tags=[f"behavior:{behavior}", "app"],
    )
    for other in ss.calls.values():  # only one call runs at a time
        other["running"] = False
    ss.calls[session.thread_id] = {
        "session": session, "behavior": behavior, "running": not start_paused, "step_once": False,
        "error": None, "notice": None,
    }
    ss.active = session.thread_id


def switch_to(thread_id: str) -> None:
    previous = ss.calls.get(ss.active)
    if previous and previous["running"] and not previous["session"].done:
        previous["running"] = False
        previous["notice"] = "Paused because you switched to another call."
    ss.active = thread_id
    st.rerun()


def call_tag(call: dict) -> str:
    status = call["session"].status
    if status == "done":
        return "finished"
    if status == "waiting_for_payer":
        return "your turn"
    return "running" if call["running"] else "paused"


# ----------------------------------------------------------------- sidebar
with st.sidebar:
    st.header("New call")
    claim_choice = st.selectbox("Claim", [f"{c}: {claims[c].status_on_file[:40]}" for c in claims])
    claim_id = claim_choice.split(":")[0]
    who = PAYER_MODES[st.radio("Who plays the payer?", list(PAYER_MODES))]
    behavior = st.selectbox("Simulated payer behavior", list(BEHAVIORS), help="Also used if you hand the payer role to the simulator later.")
    as_of = st.date_input("Today's date (for deadline rules)", value=date.today())
    start_paused = st.checkbox("Start paused (step through it myself)")
    if st.button("Start call", type="primary", width="stretch"):
        new_call(claim_id, who, behavior, as_of, start_paused)
    st.caption(f"Model: {settings.provider}/{settings.model} (thinking: {settings.thinking_level or 'default'})")

    if ss.calls:
        st.header("Calls")
        st.caption("Only the call on screen runs. Opening another one pauses it.")
        for t in reversed(list(ss.calls)):
            c = ss.calls[t]
            if st.button(
                c.get("label") or f"{c['session'].claim.claim_id} · {t[-8:]}", key=f"open_{t}", width="stretch",
                type="primary" if t == ss.active else "secondary",
            ):
                if t != ss.active:
                    switch_to(t)
            st.caption(f"{call_tag(c)} · {len(c['session'].steps)} steps")

    st.divider()
    claim_for_record = ss.calls[ss.active]["session"].claim if ss.active in ss.calls else claims[claim_id]
    with st.expander(f"Billing record the agent sees ({claim_for_record.claim_id})"):
        st.json(claim_for_record.model_dump(mode="json"))

call = ss.calls.get(ss.active)
if call is None:
    st.info("Pick a claim in the sidebar and press **Start call**. You can pause, step through, take over the "
            "payer, or end the call at any point.")
    st.stop()

s: CallSession = call["session"]
tid = s.thread_id
claim = s.claim
status = s.status
state = s.state
next_label = NODE_LABELS.get(s.next_node or "", s.next_node or "")

# ------------------------------------------------------------ header + controls
head, close = st.columns([6, 1])
head.subheader(f"{claim.claim_id} · {claim.payer_name}")
if isinstance(s, SavedCall):
    head.caption(f"{s.description} Model: {s.model}. Recorded {s.recorded_on} (deadline rules as of {s.as_of}).")
if close.button("Close call", key=f"close_{tid}"):
    del ss.calls[tid]
    ss.active = next(reversed(ss.calls), None)
    st.rerun()

pending_reply: str | None = None
if status != "done":
    c1, c2, c3, c4, c5 = st.columns([1, 1, 1, 1.3, 2.2])
    if c1.button("▶ Run", key=f"run_{tid}", disabled=call["running"], width="stretch"):
        call["running"], call["notice"], call["error"] = True, None, None
    if c2.button("⏸ Pause", key=f"pause_{tid}", disabled=not call["running"], width="stretch"):
        call["running"] = False
        call["notice"] = "Paused. Nothing runs until you press Run or Step."
    if c3.button(
        "⏭ Step", key=f"step_{tid}", disabled=call["running"] or status == "waiting_for_payer",
        width="stretch", help="Run exactly one step, then pause.",
    ):
        call["step_once"], call["error"] = True, None
    if c4.button(
        "⏹ End call", key=f"stop_{tid}", disabled=status == "not_started" or s.stop_requested,
        width="stretch", help="Stop asking questions and write the note from what was verified so far.",
    ):
        call["notice"] = s.request_stop()
        call["running"], call["error"] = True, None  # let the wrap-up (closing line + note) run
    mode = PAYER_MODES[
        c5.radio(
            "Payer", list(PAYER_MODES), index=list(PAYER_MODES).index(PAYER_LABELS[s.payer_mode]),
            key=f"payer_{tid}", horizontal=True,
            help="Take over the payer's side at any point, or hand it back to the simulator.",
        )
    ]
    if mode != s.payer_mode:
        s.set_payer_mode(mode)

    # The buttons above may have changed the call; redraw from its current state.
    status, state = s.status, s.state
    next_label = NODE_LABELS.get(s.next_node or "", s.next_node or "")
    if status == "waiting_for_payer":
        line = "Waiting for **your reply as the payer** (box at the bottom of the conversation)."
    elif call["running"]:
        line = f"Running · next: **{next_label}**"
    elif status == "not_started":
        line = "Ready. Press **Run** or **Step** to start the call."
    else:
        line = f"Paused · next: **{next_label}**"
    if s.stop_requested:
        line += " · ending the call"
    st.markdown(line)
else:
    st.markdown("Call finished.")

if call["notice"]:
    st.info(call["notice"])
if call["error"]:
    st.error(call["error"])

m1, m2, m3, m4, m5 = st.columns(5)
m1.metric("Agent turns", f"{state.get('agent_turns', 0)} / {settings.max_turns}")
m2.metric("Steps", len(s.steps))
m3.metric("Agent AI calls", s.llm_calls)
m4.metric("Time in steps", f"{s.elapsed_seconds:.0f}s")
m5.metric("Payer", PAYER_LABELS[s.payer_mode])
if s.trace_url:
    st.markdown(f"[Open this call's Langfuse trace]({s.trace_url}) (updates live)")

# ------------------------------------------------------------------ the note
note = s.note
if note is not None:
    if note.escalation_required:
        st.error("A person needs to step in: " + ", ".join(r.value.replace("_", " ") for r in note.escalation_reasons))
    else:
        st.success("No escalation needed.")
    left, right = st.columns([3, 2])
    left.markdown(note_markdown(note))
    with right.expander("Call note JSON"):
        st.code(json.dumps(note.model_dump(mode="json"), indent=2), language="json")
    st.divider()

# ------------------------------------------------------- conversation + live view
convo, live = st.columns([3, 2])
with convo:
    st.markdown("#### Conversation")
    for t in state.get("transcript", []):
        if t.speaker == Speaker.SYSTEM:
            st.caption(t.text)
        else:
            with st.chat_message("assistant" if t.speaker == Speaker.AGENT else "user"):
                st.markdown(f"**{'Agent' if t.speaker == Speaker.AGENT else 'Payer'}:** {t.text}")
    progress = st.empty()  # the step in flight shows here
    if status == "waiting_for_payer":
        typed = st.chat_input("Type the payer's reply", key=f"reply_{tid}")
        if typed is not None:
            pending_reply = typed
        if st.button("Payer says nothing (no answer)", key=f"noanswer_{tid}"):
            pending_reply = ""

with live:
    st.markdown("#### Live view")
    know, steps_tab, checks = st.tabs(["What we know", "Steps", "Checks"])
    facts = state.get("facts", [])
    values = current_values(facts, state.get("contradictions", []))
    with know:
        current = status_of(values)
        st.markdown(f"**Verified status:** {STATUS_LABELS[current]}")
        rows = [
            {
                "fact": FIELD_LABELS[f],
                "value": ", ".join(v) if isinstance(v, list) else v,
                "payer's words": " / ".join(quotes_for(f, v, facts)),
            }
            for f, v in values.items()
        ]
        if rows:
            st.dataframe(rows, hide_index=True, width="stretch")
        else:
            st.caption("Nothing verified yet.")
        still = missing_fields(values)
        st.markdown("**Still needed:** " + ("; ".join(FIELD_LABELS[f] for f in still) if still else "nothing"))
        for c in state.get("contradictions", []):
            verdict = f"resolved: {c.resolved_value}" if c.resolved else "unresolved"
            st.warning(
                f"Conflicting answers for {FIELD_LABELS[c.field]}: \"{c.first_value}\" (turn {c.first_turn}) vs "
                f"\"{c.second_value}\" (turn {c.second_turn}), {verdict}"
            )
    with steps_tab:
        if s.steps:
            st.dataframe(
                [
                    {
                        "#": i,
                        "step": ("waiting for your reply" if r.paused_for_payer else NODE_LABELS.get(r.node, r.node)),
                        "secs": round(r.seconds, 1),
                        "what happened": " | ".join(r.events),
                    }
                    for i, r in reversed(list(enumerate(s.steps, 1)))
                ],
                hide_index=True,
                width="stretch",
            )
        else:
            st.caption("No steps yet.")
    with checks:
        rejected = state.get("rejected_facts", [])
        st.markdown(f"**Statements dropped by the checks:** {len(rejected)}")
        if rejected:
            st.json([r.model_dump() for r in rejected])
        flags = state.get("security_flags", [])
        st.markdown(f"**Safety flags:** {len(flags)}")
        if flags:
            st.json([f.model_dump() for f in flags])
        errors = state.get("errors", [])
        if errors:
            st.markdown("**Errors handled during the call**")
            st.code("\n".join(errors))

# ------------------------------------------------- advance the call (last, so the page is drawn first)
if pending_reply is not None and s.status == "waiting_for_payer":
    with progress.container(), st.spinner("Sending your reply...", show_time=True):
        s.step(pending_reply)
    st.rerun()

if s.status not in ("done", "waiting_for_payer") and (call["running"] or call["step_once"]):
    call["step_once"] = False
    label = NODE_LABELS.get(s.next_node or "", s.next_node or "")
    try:
        with progress.container(), st.spinner(f"{label}...", show_time=True):
            s.step()
    except Exception as exc:  # noqa: BLE001 - shown to the person; the call stays paused and can be retried
        call["running"] = False
        call["error"] = f"Step failed ({label}): {type(exc).__name__}: {exc}. The call is paused; press Step to retry."
    if s.done:
        call["running"] = False
    time.sleep(0.05)  # let the browser draw the update before the next step
    st.rerun()
