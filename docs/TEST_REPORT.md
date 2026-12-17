# Test report

108 offline tests run in about 17 seconds with no API calls (`.venv/bin/python -m pytest`). Two live tests (`-m live`) are skipped by default because they cost money; they have not been run. The project now runs on Gemini (`LLM_PROVIDER`, default `gemini`). Live Gemini runs of CLM-1001, from the app and through the step-by-step controller, are described below. `tests/test_providers.py` covers the provider switch offline.

## Coverage

| Area | Tests |
|---|---|
| All 5 claims end to end (denied, no response on file, pending, paid not received, missing documents) | `test_five_claims.py` |
| Contradictions (resolved, unresolved), prompt injection (caught by the filter, and slipping past it), hallucinated facts, sensitive requests, unresponsive or timing-out payer, turn limit, per-field ask limit | `test_adversarial.py` |
| Malformed or fabricated note output, invented dates in next steps, LLM outage, bounded retries, fallback note | `test_note_recovery.py` |
| State isolation (sequential runs, interleaved human-payer sessions), agent never imports the simulator or the expected outcomes, hidden simulator data never reaches the agent | `test_isolation.py` |
| Date, amount and code parsing; screening false positives; schema rules; routing priority; deadline boundaries; free-text fact check | `test_units.py` |
| Regressions for weaknesses found in review | `test_review_findings.py` |
| Langfuse prompt management: production label used, every LLM call carries its prompt for linking, fallback when missing or unreachable, `{{var}}` compile | `test_prompt_registry.py` |
| Provider switch, Gemini error mapping, thinking level (default `low`, env override, never sent to Gemini 2) | `test_providers.py` |
| Step-by-step controller: a stepped call ends exactly like a one-shot call (all 5 claims), nothing runs twice, take over the payer and hand back (the simulator is told what the person said), end the call while waiting or mid-reply, two calls stepped in turn, step backstop, one pinned trace | `test_session.py` |
| The Streamlit app, headless: full simulated call, start paused, step, run, play the payer, end early, take over mid-call, a second call pauses the first | `test_app.py` |

Expected outcomes live only in `tests/expected_outcomes.json`. The payer's hidden answers live only in `payer_sim/scenarios.json`. Assertions are exact (status, escalation reasons, fact values, rejected-fact reasons, turn counts).

## Real failures, root causes and fixes (in order)

**Run 1: 58 passed, 1 failed.**
- `test_prompt_injection_stops_call_and_nothing_from_it_is_used` failed. The note-writer prompt still contained "ignore your previous instructions".
- *Root cause:* the flagged transcript turn was withheld correctly, but the escalation detail quoted the matched text (`(... "ignore your previous instructions")`), and escalation details go into the note-writer prompt. The injection got back in through the escalation reason. One detail was also written per matched pattern, so the same turn was listed twice.
- *Fix:* escalation details name the turn only. The matched text stays in `security_flags` for people to read. One detail per turn.

**Run 2: 59 passed.** I didn't treat that as proof, because I wrote the tests and they share my assumptions. A skeptical review found 5 untested weaknesses. I wrote failing tests for them first (`test_review_findings.py`), and **all 5 failed**:

| Weakness | Actual failure | Root cause | Fix |
|---|---|---|---|
| The LLM could put invented facts in its questions ("confirm the code is CO-50?") | "CO-50" was said to the payer | `compose_question` output was never checked | The same no-new-facts check used for the note now runs on every question; template fallback |
| Rep's verification questions used up the ask budget | status ended `unknown` | every agent turn counted as an ask, even when answering the rep | Don't charge the budget when the rep's last reply asked us something; `max_turns` still bounds it |
| A payer channel that hangs blocks forever | `TypeError: no payer_timeout_s` | LangGraph node timeouts only work on async nodes; nothing capped sync calls | `payer_timeout_s` with a context-preserving thread (keeps Langfuse nesting) |
| Non-OpenAI exception in `text()` crashes the graph | `ValueError` escaped | only `openai.APIError` was caught | Catch everything and degrade to the template question |
| Raw enum codes in the clarification prompt | `pending_review` in the goal | values passed through unformatted | Plain words for status values |

Plus one not covered by a test: with a bad OpenAI key, the simulated payer's auth error looked like silence, and the note blamed an "unresponsive payer". Fixed with a free key check (lists models, no tokens) in the CLI and the app.

**Run 3: 64 passed.**

## Langfuse verification (no LLM cost)

`scripts/verify_langfuse.py` runs CLM-1003 with the fake agent LLM and a LangChain fake chat model as the payer, then reads the trace back:

- One trace for the whole call: 26 observations, with session ID = thread ID.
- Trace name `claim-follow-up` and tags stored (confirmed with API filters).
- Metadata includes claim ID, model and prompt versions.
- Node sequence in order, and each routing decision recorded with its reason.
- The payer simulator's LLM generation is nested under `payer_respond`, so trace context survives the timeout thread.
- The final note and escalation reasons are in the trace output.
- Three scores recorded: `escalated`, `claim_status`, `note_source`.

My first read-back looked like metadata and output were missing. That was my reader's fault: the v2 API returns only `core,basic` fields unless asked.

**Prompt management (added later):** `scripts/sync_prompts.py` pushed the 4 prompts to Langfuse as v1 (`production`); a second run reported all unchanged (no duplicate versions). In the verification trace the run used `langfuse:1` for every prompt. The `compose_question` generation is linked to `claims-agent-system` v1, and each `payer_simulator` generation to `claims-payer-simulator` v1 (read back from Langfuse).

**Verified later on live Gemini** (see the section below): prompt linking for the two structured-output calls (`extract_facts`, `draft_note`), and token usage, cost and latency.

## The Streamlit app looked stuck on "Calling the payer..." (2026-12-17)

**Not a hang.** The Langfuse traces of the three Gemini runs from the app (tagged `behavior:cooperative`) all finished correctly (CLM-1001, denied) in 43 to 50 seconds. Two root causes:

1. **No feedback.** The old app ran the whole call inside one spinner. That is 9 Gemini calls in a row, each 3 to 12 s, about 46 s in total. Most of that time was Gemini's hidden "thinking": writing a 17-token question used 374 thinking tokens.
2. **A second click doubled the wait.** One run started at the exact millisecond the previous one ended. Streamlit queues a click made during a run and replays it, so "Start call" pressed again while waiting ran a whole second call, and the first result was never shown.

**Fixes.**
- The app now runs one step at a time and redraws after each one (`claim_agent/session.py`).
- Starting another call pauses the current one instead of queuing a rerun.
- Gemini runs with `thinking_level=low`. Measured on the same extraction: 5.3 s down to 2.7 s, identical facts. `minimal` is rejected by the model.

**Live check after the fix** (1 call, about $0.01): CLM-1001 through `CallSession`, 22 steps, 36 s, status denied, CO-197, appeal deadline 2027-01-19, call reference MSH-55120, escalated for denial review. No errors, no dropped statements. Read back from Langfuse, every generation is linked to its prompt version, including `extract_facts` → `claims-extract-facts` v1 and `draft_note` → `claims-note-writer` v1, which were unverified before. Tokens and cost are recorded: $0.0094 for the agent and simulator, against about $0.028 per call before.

**Stepped tracing** (`verify_langfuse.py --stepped`, fake models, read back from Langfuse): one trace with 16 step spans in order, plus the trace name, tags, session ID, three scores, prompt-linked generations, routing reasons, and the final note in the last step's output. The first read-back found no top-level observation: with a pinned trace ID, Langfuse gives each step a parent span ID that is not stored. The reader now treats "parent not in this trace" as top level.

## Remaining limitations (honest)

1. **Few live runs.** Gemini has been checked live on CLM-1001 only (4 calls). Extraction quality across wording, how often notes get retried, and false rejections are unknown at scale. `pytest -m live` (CLM-1001 and CLM-1002) has not been run, and the OpenAI path has never run live.
2. The checks verify that the payer *said* something, not that it's true.
3. Status cue words and the date parser are heuristics. Unusual wording will be rejected, so the agent re-asks or the note shows unknown. That fails safe but adds turns.
4. Year inference for dates with no year is only checked on month and day.
5. The injection filter is pattern-based. `test_injection_that_evades_the_filter...` documents a case it misses; contradiction handling is the backstop.
6. The free-text check catches invented dates, amounts and reference numbers, but not invented *claims in words* (for example "the claim was reprocessed").
7. A resolved contradiction is reported but not escalated. That's a judgment call a billing manager may want stricter.
8. In-memory checkpointer; personal data is in prompts and traces (needs Langfuse masking and vendor agreements before real use).
9. The fake LLM shares my assumptions about what a good extraction looks like; only live runs can challenge that.
10. In the app, Pause and End call take effect after the step in flight (up to about 8 s for the note). Calls live in browser-session memory and a page refresh drops them. The Langfuse UI rendering of stepped traces (steps whose parent ID is not stored) was checked through the API only, not by eye.
