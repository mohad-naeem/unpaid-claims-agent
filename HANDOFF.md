# Handoff: unpaid claim follow-up agent

**Run it**
```bash
uv venv .venv && uv pip install --python .venv/bin/python -r requirements.txt
cp .env.example .env                      # GOOGLE_API_KEY required (LLM_PROVIDER=openai needs OPENAI_API_KEY); Langfuse keys optional
.venv/bin/python -m pytest                # 108 offline tests (incl. the Streamlit app, headless), no API calls, ~17s
.venv/bin/python -m claim_agent.cli CLM-1001            # simulated payer; add --behavior contradictory|prompt_injection|unresponsive
.venv/bin/python -m claim_agent.cli CLM-1002 --payer human   # you type the payer's replies
.venv/bin/streamlit run app.py
.venv/bin/python scripts/sync_prompts.py               # save local prompt files to Langfuse as new versions (only if changed)
.venv/bin/python scripts/verify_langfuse.py             # proves traces are recorded and linked to prompt versions; no LLM cost
.venv/bin/python scripts/verify_langfuse.py --stepped   # same, for a call run step by step the way the app runs it
```

**Where things live.** `claim_agent/graph.py` is the topology and edge functions. `nodes.py` has one function per node. `rules.py` holds every business rule: required fields per status, routing, escalation, standard next steps. `evidence.py` checks facts against the payer's words and tracks contradictions. `verification.py` checks the note draft and builds the final note. `screening.py` has the injection and sensitive-request patterns. `prompts/*_v1.txt` are the versioned prompts. `payer_sim/` is the simulator; the agent never imports it, and a test enforces that. `session.py` is the step-by-step controller the app uses: pause, step, take over the payer, end early. `runner.py` runs a call in one go (CLI, tests).

**Where to fix things**
- *Good facts rejected:* look at `rejected_facts` in the state or the Langfuse `extract_facts` output, then `evidence.verify_fact` (`_STATUS_CUES`, the date parser).
- *Note keeps falling back:* look at `note_validation_errors` (or the `validate_note` spans), then `prompts/note_writer_v1.txt` and `verification.verify_draft`.
- *Escalation too noisy or too quiet:* `rules.escalations` and the thresholds in `config.Settings`.
- *False injection flags:* `screening.py`. Add the sentence to the benign list in `tests/test_units.py` first.
- *Changing a prompt:* edit it in Langfuse and move the `production` label to the new version, or edit the file in `claim_agent/prompts/` and run `scripts/sync_prompts.py` (`--label staging` to try it first). Runs pick it up within 60s (client cache). Every generation links to the version it used, and the note records it (`prompt_versions`). If Langfuse is down or the prompt is missing, the local file is used and recorded as `local:v1`.

**Gotchas**
- Tests use `tests/fakes.FakeLLM`. They prove the deterministic logic, not real-model quality. `pytest -m live` calls the configured provider and costs money.
- The deadline rules use today's date. Tests pin 2026-12-17; the CLI has `--as-of`.
- `InMemorySaver` loses state on restart and grows with each call. That's fine for a demo; swap in a persistent checkpointer for production.
- Langfuse Cloud removed the old trace REST endpoints. Read traces through v2 observations with `fields=core,basic,io,metadata`.
- **Provider switch.** `LLM_PROVIDER=gemini` (default) or `openai`, in `config.py`. `llm.make_chat` builds the LangChain model for both the agent and the simulator, and `llm.classify_error` maps both providers' errors onto the agent's two error types. Gemini 3+ models keep their default temperature; Google recommends against changing it.
- **The app runs one graph node per Streamlit rerun.** Pause takes effect after the step in flight finishes (at most a few seconds). "End call" sets `stop_requested`. If the agent is about to speak or listen, it jumps straight to `end_call`. If it is still reading a reply, that reply is finished first, so nothing the payer said is lost. Calls live in the browser session's memory: refreshing the page drops them.
- **Stepped traces.** Each step is its own graph invocation, with the trace ID pinned to the call's thread ID (`Tracing.start(trace_seed=...)`). Langfuse then gives each step a parent span ID that is not stored. This is how its `trace_context` works; the steps show at the top level of the one trace.
- **Gemini thinking.** `GEMINI_THINKING_LEVEL` defaults to `low`. `minimal` is rejected by `gemini-3.8-flash`. Set it empty to use the model's own default (slower: about 47s against 36s per call).
- **Verified live on Gemini (2026-12-17):** CLM-1001 end to end, from the app and step by step, with the right status, facts and escalation. Every generation is linked to its prompt version (extraction and note included), and tokens and cost are recorded. Recorded sample calls (`scripts/record_sample_calls.py`, shown in the app on open) also ran live: CLM-1002 in typed-reply mode and CLM-1004 with the simulator, both with the expected status and escalation. `pytest -m live` (CLM-1001 and CLM-1002) has not been run. The OpenAI path has never run live (that key was rejected).
