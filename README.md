# Unpaid claim follow-up agent

A small LangGraph agent that follows up on an unpaid insurance claim. It talks to a payer representative (an LLM simulator, or you typing), finds out the claim's status, and writes a call note a billing team can act on. **All data is made up.**

## Deliverables

| Deliverable | Where |
|---|---|
| Video: the 3 most important prompts (what I expected, what I got, what I changed) | [Loom](https://www.loom.com/share/3dd0a0ac88734c75ae16cce9dc422fa7) |
| Working agent | This repo. The Streamlit app opens with three recorded live calls: CLM-1001 (denied) and CLM-1004 (paid, clean handoff) with the AI payer, and CLM-1002 (no response on file) in typed-reply mode |
| Full prompt log, raw and in order | [prompt_log.md](prompt_log.md): the build session's prompts, exported unedited from the Claude Code session log by [scripts/export_prompt_log.py](scripts/export_prompt_log.py) (`--session 9218053a`) |
| The agent's system prompt | [claim_agent/prompts/agent_system_v1.txt](claim_agent/prompts/agent_system_v1.txt); the other prompts are next to it: [extract_facts_v1.txt](claim_agent/prompts/extract_facts_v1.txt), [note_writer_v1.txt](claim_agent/prompts/note_writer_v1.txt), and the simulator's [payer_rep_v1.txt](payer_sim/payer_rep_v1.txt). Langfuse names: `claims-agent-system`, `claims-extract-facts`, `claims-note-writer`, `claims-payer-simulator` |
| One-page summary for a billing manager | [docs/billing_manager_summary.md](docs/billing_manager_summary.md) |
| Half-page engineer handoff | [HANDOFF.md](HANDOFF.md) |

Also: [docs/TEST_REPORT.md](docs/TEST_REPORT.md) covers the tests, the real failures they found, and the known limitations.

## Quick start

```bash
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt
cp .env.example .env          # add GOOGLE_API_KEY (Langfuse optional)
.venv/bin/python -m pytest    # offline, no API calls
.venv/bin/streamlit run app.py
```

## The five test claims

| Claim | What our records show | What the payer will say (hidden from the agent) |
|---|---|---|
| CLM-1001 | Denial, no reason recorded | Denied, CO-197, no prior authorization; appeal by 2027-01-19 |
| CLM-1002 | **No response on file** | No record of the claim; timely filing deadline is 10 days away |
| CLM-1003 | No payment after 42 days | Pending medical review, decision by 2027-01-08 |
| CLM-1004 | Portal says paid, nothing received | Paid $842.50 by EFT on 2026-11-14, trace EFT-7781204 |
| CLM-1005 | Pended, no letter received | Needs operative report and office notes by 2026-12-24 |

Payer behaviors to try: `cooperative`, `contradictory`, `prompt_injection`, `unresponsive`.

## How it works

```mermaid
graph TD
  START --> start_call --> payer_respond
  payer_respond -- reply --> screen_reply
  payer_respond -- no answer --> nudge_payer --> payer_respond
  payer_respond -- unresponsive --> route
  screen_reply -- clean --> extract_facts --> update_ledger --> route
  screen_reply -- flagged --> route
  route -- ask / clarify --> compose_question --> payer_respond
  route -- end --> end_call --> assess_outcome --> draft_note --> validate_note
  validate_note -- valid --> END
  validate_note -- invalid, retries left --> draft_note
  validate_note -- give up --> fallback_note --> END
```

**Decisions and why**

1. **One `StateGraph`, no multi-agent pattern.** One conversation, one goal. Typed `CallState`, 13 small nodes, explicit conditional edges.
2. **The LLM does three jobs:** extract facts from a payer reply, phrase the next question, and draft the note. Plain code does everything else: routing, contradiction detection, escalation, deadline math, and checking the note.
3. **The model proposes facts; code decides.** Each extracted fact needs a word-for-word quote. Code checks that the payer said it and that the quote supports the value (dates, amounts and codes parsed and compared). The final note's facts come only from the verified list. Escalation and the missing-information list come only from rules.
4. **Payer text is untrusted.** It's screened for injection and sensitive requests before any LLM sees it. It's wrapped as data in prompts, can't break out of its tags, and is withheld from later prompts once flagged.
5. **The agent can't see the hidden answers.** The simulator lives in `payer_sim/`, behind a `respond(text)` interface passed at runtime (never in state). Expected outcomes live in `tests/`. A test checks the imports.
6. **Every loop has a limit:** turns, payer retries, asks per field, note attempts, LLM failures, payer timeout, LLM client timeout and retries, plus `recursion_limit`.
7. **Prompts are managed and versioned in Langfuse.** The agent uses the version labelled `production` (`LANGFUSE_PROMPT_LABEL`). Every generation is linked to the exact prompt version it used, through the handler's native `langfuse_prompt` hook. Local files in `claim_agent/prompts/` seed Langfuse (`scripts/sync_prompts.py` creates a version only when the text changed) and are the offline fallback.
8. **Native observability.** Langfuse's own LangChain `CallbackHandler` gives one trace per call, with nested nodes and LLM generations. The only additions are trace attributes and three outcome scores.
9. **The app runs a call one step at a time, so a person stays in control.** `claim_agent/session.py` runs one graph node per step (LangGraph `interrupt_after="*"`), and LangGraph saves the state after each step. The page redraws after every step: the conversation, what has been verified so far (with the payer's words), what is still needed, and a log of each step with its timing. You can pause and resume, step through by hand, take over the payer's side and hand it back to the simulator, or end the call early. Ending early still produces a note, built from verified facts and escalated if anything is missing. Several calls can be open at once; only the one on screen runs. The payer is passed in on every step, never stored in state, so switching who plays the payer needs no special case in the graph. The trace ID is pinned to the call, so a stepped call is still one Langfuse trace.

## Stack

Python 3.13, LangGraph 1.3.4, Gemini through langchain-google-genai 4.6.0 (the default) or OpenAI through langchain-openai 1.8.10, picked with `LLM_PROVIDER`. Both use native JSON-schema structured outputs. Also Pydantic 2, Langfuse 5.3 (optional), Streamlit and pytest. The model defaults to `gemini-3.8-flash`; change it with `GEMINI_MODEL`, or with `OPENAI_MODEL` when `LLM_PROVIDER=openai`. Gemini runs with `thinking_level=low` (`GEMINI_THINKING_LEVEL`). On this agent's small tasks that halved extraction time with the same output, and cut a call from about $0.028 to $0.009.
