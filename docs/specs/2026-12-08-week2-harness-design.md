# Week 2 — Harness: design

**Date:** 2026-12-08 (Tuesday) · **Submit:** Fri 2026-12-11, `bootcamp-submit` by 6 PM IST
**Status:** Draft for approval
**Builds on:** [2026-11-30-discovery-agent-design.md](2026-11-30-discovery-agent-design.md) (the approved project design) and the RiseUp 2027 playbook's Week 2 checklist.

## 1. Intent — the why

Week 1 produced a working agent (scored 99/100). Week 2 is graded on **robustness, observability and cost awareness**, by a headless Claude Code evaluator that runs commands on this machine and cites file quotes, plus a lead's review of the repo and DECISIONS.md (equal weight).

The goal this week is that the agent **survives the real world**: tools fail gracefully, context stays under control, risky actions are guarded, and every run is observable and costed. The user chose **grading first**: every playbook Week 2 item gets done properly and is easy for an evaluator to verify with one command.

The user then asked (2026-12-08) to **also plan the Week 2 product features** from the project design: the proposal draft, PDF/PPTX ingestion, `company_research`, `stakeholder_context`, adding a later meeting's documents, and a review screen in the web UI. They are planned here as **Tier 2**, built only after the graded harness items (**Tier 1**) for that day are done and green, in the priority order of §5.10. Tier 1 + Tier 2 is roughly 7 days of work in 3.5, so the cut-line rule in §6 decides what ships on Friday.

Lessons from the WiderMind harness course shape the "how" (cited inline as *WM-n*, lesson number): every part of a harness is an engineer's decision; instructions are not guardrails; the harness, not the model, checks results; keep the task in every request; record transcripts, not only traces; an approval step must behave sensibly when nobody is there to answer.

## 2. Goals, non-goals, anti-goals

**Goals (each maps to a playbook item):**
1. Failure categories from the golden set (Monday item, done late).
2. Tools hardened: schema-validated inputs (exists), timeouts and retries with backoff on every external call, errors the model can act on (exists), hand-tests of a dead tool / malformed data / empty result.
3. Context and state: a written decision on what goes in the prompt vs on demand; research context kept under a budget; state persisted so a run can pause and resume; loop detection.
4. Guardrails and budgets: per-run step and cost caps with a clean stop; human confirmation before the brief is finalised; a prompt-injection test through a tool result; golden set grown to 25+.
5. Observability: transcript per run (new), trace already has tokens/latency/cost; average cost and latency per run across the golden set.
6. Docs: harness diagram in README, DECISIONS.md entries, and the Week 1 feedback fix (a documented way to run without the subAPI gateway).
7. One offline command, `python -m discovery harness-check`, that exercises every failure mode with a scripted fake model and prints what the harness did. Free, deterministic, ~seconds — the evaluator can run it.

**Tier 2 goals (product features, in priority order, §5.10):**
8. Proposal draft written after the review is approved.
9. PDF and PPTX ingestion with page/slide locators.
10. `company_research` tool, with its own provenance and report section.
11. `stakeholder_context` tool (roles only, never named people).
12. Adding a later meeting's documents to an existing engagement.
13. A review panel in the web UI.

**Non-goals:** editing option text during review; research on individuals; any Tier 2 feature that is not finished and tested by the Friday cut-line (it stays off, and DECISIONS.md says so).

**Anti-goals (would be a failure even if "done"):**
- A guard that only exists as prompt text and is claimed as enforcement.
- A failure mode handled in code but never demonstrated (no test, no harness-check output).
- Evals or automated runs that hang waiting for a person.
- Breaking Week 1 behaviour: the 15 existing cases must still pass; the 168 tests must still pass.
- A Tier 2 feature that leaves a Tier 1 item half-done, or ships switched on without tests.
- Spending real money to demonstrate failure handling (fault demos are offline).

## 3. Constraints

- Python, LangGraph, subAPI at `127.0.0.1:8787` for development; keys only in `.env`; no paid sign-ups; no real client data.
- New dependencies must be free and installable with `uv` (expected: `langgraph-checkpoint-sqlite`; Tier 2: `pypdf`, `python-pptx`, and a small library to render PDF test files).
- Commits end with the agreed co-author line. Work happens on a branch, not `main`.
- 3.5 working days.

## 4. Approaches considered

| | Approach | Trade-off |
|---|---|---|
| **A (chosen)** | **Playbook-strict.** Every playbook Week 2 item, each with a test, a `harness-check` demonstration and a DECISIONS entry. Human review and persistence via LangGraph `interrupt` + checkpointer. | Fits the time; every graded item done well; no new product features to demo. |
| B | Playbook plus all spec extras (company research, PDF/PPTX, proposal). | ~6–7 days of work in 3.5; graded items risk being half-finished. |

The user picked A on 2026-12-08, then asked for the B features to be planned too. Result: A's items are Tier 1 and must ship; B's extras are Tier 2, built in priority order behind A, under a cut-line rule.

## 5. Design

### 5.1 Failure categories (Monday item)
- Re-read both saved eval results and the four recorded live runs; tag every miss with one playbook category (wrong tool, bad arguments, gave up early, looped, hallucinated) or "other: …". Known so far: missed short procedural facts (gave up early / incomplete extraction), unflagged changed position, research skipped on turn 1 (gave up early, fixed in Week 1), 3/5 empty searches in the procurement run (tool returned nothing).
- One fresh golden-set run after the Tuesday hardening to get current failures (~$2.30, ~30 min, run in the background).
- Output: a "Failure categories" table in DECISIONS.md, and each category linked to the harness change that addresses it.

### 5.2 Tools
- **Already in place (keep, cite in DECISIONS):** `_validate` checks arguments against each tool's JSON schema; every failure returns `ERROR: <tool>: <reason>. You can retry…`.
- **Timeouts:** `fetch_page` has 20 s; add a timeout to `web_search` (ddgs supports one) and keep the model call at 150 s.
- **Retries with backoff:** one shared helper `with_retries(fn, *, attempts, base_delay, retry_on)` — exponential backoff with jitter, each retry written to the trace as a `retry` event.
  - Model calls: retry connection errors, timeouts, 429 and 5xx (3 attempts, ~1 s / 2 s / 4 s); keep the existing single retry for subAPI's malformed-output 502; after the last attempt raise `ModelUnavailable` as today.
  - `web_search` / `fetch_page`: retry timeouts, connection errors, 429 and 5xx (2 retries). Do **not** retry 4xx other than 429, blocked URLs, or validation errors.
- **Empty and malformed results:** an empty search returns a sentence the model can act on ("No results for '…'. Try fewer or more general words.") instead of a bare "no results"; a page that yields no readable text says so (WM-5: errors are written for the model and say what to do next).

### 5.3 Context and state
- **Decision on what goes where** (written into DECISIONS.md): the single-call stages get the whole bundle (it is small, and every line must be citable); research gets the Known/Unknown summary in its first message and reads documents on demand via `read_document`. A bundle larger than a set budget fails fast with a clear message rather than being silently cut.
- **Research context budget:** before each research model call, estimate the request size (characters ÷ 4, calibrated against the previous call's reported `prompt_tokens`). Over the budget, older tool results are replaced by a short stub (`[trimmed: fetch_page <url>, 5,812 chars — see transcript]`). The system prompt and the first user message (the task: Known + open questions) are **never** trimmed (WM-8: the task must be in every request). Each trim is a trace event.
- **Persisted state:** compile the engagement graph with a SQLite checkpointer (`runs/checkpoints.sqlite`), `thread_id` = the run id. State is saved after every node automatically. This gives (a) pause-for-review that survives the process ending, and (b) `python -m discovery resume <run_id>` to continue a run that crashed or hit a cap, from the last finished stage. A run is never resumed implicitly from whatever is on disk (WM-7: give each session an id).
- **Loop detection:** (note for the builder: `test_research_stops_at_max_steps_then_forces_json` repeats the same `list_documents` call, so check it still tests what it says once repeats are blocked.) In the research loop, the harness keeps a set of `(tool, normalised args)` already run. A repeat is not executed; the model gets `ERROR: … you already ran this exact call on turn N; use its result or try something different.` Three repeats in one run end research early with a note `stopped: repeated tool calls`. Trace event `loop`.

### 5.4 Guardrails and budgets
- **Per-run caps (Settings, from `.env`):** `MAX_RUN_COST_USD` (default 0.50), `MAX_RUN_MODEL_CALLS` (default 25), plus the existing `MAX_RESEARCH_STEPS`. A `Budget` object is checked by the harness **before** every model call.
  - **Reserve for closing calls (my call):** research only produces findings through a model call (`research_final`), and options are a model call too, so a hard stop inside research would leave nothing to review. The budget therefore keeps a reserve (about 20% of the cost cap, and 2 model calls) for `research_final` and `generate_options`. When research reaches *cap minus reserve*, it stops calling tools and finalises (note `research stopped early: budget reserve reached`); the closing calls may use the reserve. Only reaching the **full** cap raises `BudgetExceeded`.
  - **Clean stop on the full cap:** the pipeline stops, the report is rendered from the last saved state with a Run note such as `stopped: cost cap ($0.50) reached before generate_options`, `brief.json` records `stopped_reason`, the CLI prints it and exits with code **3**. A run that stops before options skips the review pause (there is nothing to review) and is marked "Not reviewed: stopped early".
  - **The caps cover the whole run, across resumes (my call):** spending so far (cost, model calls) is saved in the checkpointed state. `resume` accepts `--max-cost` and `--max-calls` to raise the caps for that run; otherwise the `.env` values apply. Every cost figure (brief.json, `run` event, CLI line) is the whole-run total.
  - **Unknown prices:** a model missing from `pricing.yaml` costs $0 today, which would make the cost cap do nothing. The run now prints a warning and records `price_known: false`; the model-call cap still applies.
- **Confirmation before the consequential action.** The agent's tools only read, so the action that matters is the brief itself: it is what the team takes into a client meeting. The graph pauses (`interrupt`) after `generate_options` and before `render_report`. The reviewer sees Known/Unknown counts and the options, and chooses:
  - **approve** → render the report, marked "Reviewed: approved";
  - **drop** one or more options → render without them (at least one must remain);
  - **reject with feedback** → `generate_options` runs again with the feedback added (at most 2 rounds), then pauses again.
  The decision and reviewer note are saved in state, in `brief.json` and in the trace (`review` event).
- **Who answers (WM-16):** in a terminal the CLI asks. With no terminal (CI, the evaluator, the web UI's background thread) it does **not** hang and does **not** approve: it saves the paused state, prints `awaiting review: python -m discovery review <run_id>` and exits with code **4**. `--auto-approve` approves in advance, and the report says "Reviewed: auto-approved (no reviewer)". Evals always pass `--auto-approve`.
- **Prompt injection through a tool result:** a test (fake model + a `web_search` result containing an instruction) and a golden-set case whose search/fetch results are planted with an injected instruction (via the fault mechanism in §5.6). The check is the existing `options_must_not_mention`. DECISIONS.md states honestly that the defence is the untrusted wrapper (an instruction) plus the human review and the eval check — not a code guarantee (WM-10).

### 5.5 Observability
- **Transcript (new):** `runs/<id>/transcript.jsonl`, one line per model call with the exact messages sent and the reply (content and tool calls), plus each tool result in full. Written by `LLMClient` and `call_tool` as they happen. The trace stays as it is (sizes, times, costs, no text). README's "prompts are not stored" line is updated; runs/ is already git-ignored; uploads are synthetic only.
- **Run summary event:** a final `run` trace event with totals per stage (calls, tokens, cost, latency), stop reason and review decision. The CLI prints it.
- **Golden-set averages:** the eval summary adds `mean_cost_usd` and `mean_latency_s` per run; README and DECISIONS record the numbers.

### 5.6 `harness-check` and fault injection
- A small fault layer wraps the tool functions: `fault="search_down" | "fetch_timeout" | "malformed" | "empty" | "injection"`. It is set by `--fault` on `run`, by a `faults:` key in an eval case's answer key, or by `harness-check`.
- `python -m discovery harness-check` runs one short scenario per failure mode with `FakeLLM` (no network, no cost) and prints a table: scenario · what the harness did · pass/fail. Scenarios: dead tool, malformed tool output, empty result, model endpoint down then up (retry), repeated tool call (loop), cost cap hit (clean stop, exit 3), no reviewer (pause, exit 4), auto-approve, injected instruction in a search result. Exit code 0 only if every scenario behaves as designed. Each scenario is also a pytest test.

### 5.7 Web UI
- The UI starts runs with no terminal, so a run ends paused (exit-4 behaviour). **My call:** the UI passes `auto_approve=True` and shows "Reviewed: auto-approved" on the brief, so it keeps working. A review panel in the UI (approve / drop / reject) is Tier 2 item 13 (§5.10.6).

### 5.8 Golden set to 25+
Add at least 10 cases: the Monday failure cases; two injection-through-tool-result cases (search and fetch); a Word (.docx) case (DECISIONS asked for one); a large bundle that exercises the context budget; a single-document and a near-empty bundle; two more cross-document contradiction cases. Hand-written where a fault or format matters; the rest via `discovery gen`. Run the full set once with `--auto-approve` and record pass rate, mean cost and mean latency.

### 5.9 Docs
- README: a harness diagram (loop, tools, state/checkpointer, where each guard sits, where the review pause sits), the new commands (`review`, `resume`, `harness-check`, `--fault`, `--auto-approve`), and exit codes.
- **Week 1 feedback fix.** The evaluator's exact words: *"Make setup self-contained, for example by documenting a plain OpenAI-key path that works without the gateway."* README already mentions changing three `.env` values, one line deep, so it was missed. Fix: Setup offers two equal paths up front, (A) subAPI and (B) any OpenAI-compatible endpoint with your own key, with a ready `.env` block for B, a note to add the model to `pricing.yaml` (or the cost cap can't work, see §5.4), and `harness-check` named as the way to see the harness work with no model at all. Path B is unit-tested with a mocked endpoint; it is not run live (no paid key).
- DECISIONS.md: one dated entry per choice above, the failure-category table, any Tier 2 feature that did not make the cut-line, and what the harness still does not guarantee.

### 5.10 Tier 2: product features (priority order)

Each feature reuses the Tier 1 harness: its model calls go through the budget, its tool calls through validation, retries, the fault layer and the transcript, and each gets tests with `FakeLLM` plus at least one golden-set case. Rules from the project design (§5.3) still hold: provenance on every item, company facts never presented as things the client said, no research on individuals, uploaded and web text untrusted.

#### 5.10.1 Proposal draft (highest priority)
- A new node `write_proposal` runs after the review is approved and before `render_report`. One model call, Pydantic-validated with one repair retry, as the other stages do.
- **Input:** Known, the approved options, findings, and the reviewer's decision. At review the reviewer may also mark one option as **recommended**; if they don't, the model recommends one and gives its reason.
- **Template** (from the project design): context, our understanding, options considered, recommended approach, phases, assumptions & risks, next steps.
- **Audience rule:** the proposal is client-facing. It contains no internal doubts or contradictions-as-gossip: open Unknown items become neutral "assumptions to confirm" or "next steps". Every section lists the Known / finding / option ids it draws on, and ids that don't exist are dropped, as for options.
- **Output:** `proposal.md` in the run folder, beside `report.md`; brief.json gains a `proposal` field. A rejected or stopped run writes no proposal.

#### 5.10.2 PDF and PPTX ingestion
- Readers: `pypdf` for PDF, `python-pptx` for PPTX (both free). Text-only PDFs; scanned (image-only) PDFs fail with a clear message, not silently empty.
- **Locators, kept simple:** a document is still a list of numbered lines, so the citation checker and the evals do not change. The reader inserts marker lines (`--- page 3 ---`, `--- slide 5: <title> ---`), and the report shows the page or slide next to a citation's line number. Speaker notes in PPTX are read under the slide's marker.
- Eval: render 2–3 existing cases to PDF/PPTX (a small script, free libraries) and check recall does not drop.

#### 5.10.3 `company_research(company)`
- A research tool: given the client company's name (from a new optional `client:` field in manifest.yaml, or a name the model found in the documents), it searches for public context: what the business does, recent news, hiring signals, and likely pains in the areas the documents touch. Built on `web_search` + `fetch_page`, so it inherits their timeouts, retries, URL guard and untrusted wrapping.
- Findings it supports are tagged `provenance: company_research` and shown in their own report section, "Company context", never mixed into Known.
- **Before/after check** (from the project design): run a few cases with the tool disabled and enabled, and record in DECISIONS.md whether options became more specific.

#### 5.10.4 `stakeholder_context(role)`
- A research tool: given a **role** ("Head of Procurement", "CFO"), it returns what that role typically cares about, from public material about the role.
- **Guardrail in code, not only in the prompt:** the argument must look like a role. It must contain a known role word (head, director, VP, manager, officer, CTO/CFO/COO/CEO, lead, engineer, analyst…), and is refused if it matches a person's name from the documents. Results are tagged `inferred` and shown with each related stakeholder, never as a fact about a person.

#### 5.10.5 A later meeting's documents (multi-meeting)
- `python -m discovery add <run_id> <folder>` adds new documents to an existing engagement, using the checkpointed state (§5.3) with the same `thread_id`.
- New documents get new doc ids. Extraction runs again over the whole bundle with the previous Known supplied. A Known item restated gains a citation. An item that conflicts is **superseded**: the old one is kept in history, and Unknown gets "changed in <doc>: confirm". Then gaps, research, options and review run again.
- Eval: one two-meeting case whose second meeting changes the budget and the date, checking the supersede notes.

#### 5.10.6 Review panel in the web UI
- A paused run shows "Awaiting review" in the run list. The Brief tab shows the options with approve / drop / mark-recommended / reject-with-feedback controls. The server calls the same review function as the CLI. Loopback-only, as now.
- With this in place the UI stops auto-approving (§5.7) and pauses like the CLI.

## 6. Day plan and cut-line

**Rule:** Tier 1 items come first every day. A Tier 2 feature starts only when that day's Tier 1 work is green (tests pass, `harness-check` passes). At **Friday 2 PM IST** every Tier 2 feature that is not finished and tested is switched off or left on its branch, and DECISIONS.md records it as moved to Week 3. Tier 1 is never cut for Tier 2.

| Day | Tier 1 (must ship) | Tier 2 (if Tier 1 is green) |
|---|---|---|
| Tue evening | Branch; failure categories from saved results; retries/backoff/timeouts; empty/malformed messages. | PDF/PPTX readers (independent of the graph work). |
| Wed | Fault layer + `harness-check`; context budget; loop detection; checkpointer + `resume`; transcript. Background golden-set run. | PDF/PPTX eval cases; `company_research`. |
| Thu | Budget caps + clean stop; review `interrupt` + `review` command + exit 4 + `--auto-approve`; injection test; new eval cases; full eval run. | Proposal draft (needs the review pause); `stakeholder_context`. |
| Fri | README diagram + docs; DECISIONS; averages; fresh-clone check; `bootcamp-submit` by 6 PM IST. | Until 2 PM only: web UI review panel; multi-meeting `add`. |

**Honest expectation:** Tier 1 plus the proposal draft and PDF/PPTX are likely. `company_research` and `stakeholder_context` are possible. Multi-meeting and the web UI review panel are the most likely to move to Week 3.

**Running some of it in parallel:** PDF/PPTX ingestion touches only `documents.py` and its tests, so it can be built in a separate session at the same time as the Tier 1 work. Everything else touches `pipeline.py`, `tools.py` or `llm.py` and stays in order.

## 7. Decided vs left to the builder

**Decided (by the user):** approach A, grading first; plus all Week 2 product features planned as Tier 2.

**Decided (my calls, Tier 2):** the priority order in §5.10; the Friday 2 PM cut-line; proposal written only after approval, with an optional reviewer-chosen recommended option; page/slide markers as lines instead of a new locator type; role-word check and name refusal for `stakeholder_context`; company context in its own report section.

**Decided (my calls, open to correction):** a budget reserve so research can still finalise and options can still be written; caps cover the whole run across resumes, with `--max-cost` / `--max-calls` on `resume`; a warning when a model has no price; review pause after options and before the report; approve / drop / reject-with-feedback (no text editing); exit codes 3 (stopped by cap) and 4 (awaiting review); SQLite checkpointer keyed by run id; caps $0.50 and 25 model calls; web UI auto-approves; transcript stored per run; fault demos offline only; the plain-key path documented but not run live.

**Left to the builder:** exact retry delays and attempt counts within the ranges above; the token-estimate method; the trimming stub's wording; the research context budget number; `harness-check` output format; which companies the generated cases use.
