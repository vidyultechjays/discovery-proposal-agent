r"""End-to-end engagement run, orchestrated with LangGraph.

Outer graph:  extract_known -> find_gaps -> research -> generate_options -> render_report
Research is its own subgraph (the agentic tool loop):

    agent --(tool calls)--> tools --(steps left)--> agent
      |                       \--(step cap)-----> finalize
      |--(JSON findings)--> END
      \--(prose, no JSON)--> finalize --> END

Nodes call our own LLMClient and call_tool, so every model and tool call is traced and
priced, and tool arguments are validated (subAPI doesn't validate them)."""
from __future__ import annotations

import json
import shutil
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypedDict

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt

from discovery.budget import Budget, BudgetedLLM, BudgetExceeded
from discovery.config import Settings
from discovery.context import check_bundle_size, estimate_tokens, trim_tool_results
from discovery.documents import Bundle, load_bundle, load_bundles
from discovery.llm import LLMClient, ModelError
from discovery.raw_loop import FINAL_ASK, PROMPT as RESEARCH_PROMPT, _context, _parse_findings, to_findings
from discovery.review import MAX_REJECT_ROUNDS, ReviewDecision, apply_decision, review_label
from discovery.schemas import Proposal
from discovery.schemas import Brief, Finding, KnownItem, Option, RunResult, UnknownItem
from discovery.stages import (extract_known_with_proposed, find_gaps, generate_options, render_proposal,
                              render_report, write_proposal)
from discovery.tools import ToolSpec, build_tools, call_tool, openai_tool_defs
from discovery.trace import Tracer, load_pricing


class EngagementState(TypedDict, total=False):
    bundle_dir: str
    auto_approve: bool
    spent_usd: float
    model_calls: int
    review: str | None
    review_note: str
    recommended: str | None
    review_rounds: int
    feedback: str | None
    stopped_reason: str | None
    proposal: Proposal | None
    bundle_dirs: list[str]
    previous_known: list[KnownItem]
    known_history: list[KnownItem]
    changes: list[UnknownItem]
    known: list[KnownItem]
    proposed_known: list[KnownItem]
    unknown: list[UnknownItem]
    findings: list[Finding]
    options: list[Option]
    notes: list[str]
    report: str


class ResearchState(TypedDict, total=False):
    messages: list[dict]
    steps: int
    pending: list[dict]
    tool_results: list[str]
    raw: list | None
    notes: list[str]
    seen: dict[str, int]  # "tool:args" -> the turn it first ran
    repeats: int


STOPPED_EARLY = "not reviewed: stopped early"
LOOP_MSG = "ERROR: {name}: you already ran this exact call on turn {turn}. Use that result, or try a different call."
MAX_REPEATS = 3
RESEARCH_FIRST = ("Research before you answer. Call at least one tool first (search the web, or read the "
                  "client's documents) and base your findings on what it returns.")


def _was_trimmed(messages: list[dict], key: str) -> bool:
    """True when the earlier result of this exact call was trimmed out of the request, so the model
    may fetch it again."""
    ids = {c["id"] for m in messages if m.get("role") == "assistant" for c in m.get("tool_calls") or []
           if _call_key(c["function"]["name"], c["function"]["arguments"]) == key}
    return any(m.get("role") == "tool" and m.get("tool_call_id") in ids and
               str(m.get("content", "")).startswith("[trimmed:") for m in messages)


def _call_key(name: str, arguments: str) -> str:
    """Same tool + same arguments, whatever the key order or spacing."""
    try:
        return name + ":" + json.dumps(json.loads(arguments or "{}"), sort_keys=True)
    except json.JSONDecodeError:
        return name + ":" + (arguments or "")


class _Counter:
    """Counts graph steps, and copies the budget's spending into state after each node, so a resumed run
    continues the same totals."""

    def __init__(self, budget: Budget | None = None):
        self.n = 0
        self.budget = budget

    def spent(self) -> dict:
        return {"spent_usd": self.budget.spent_usd, "model_calls": self.budget.calls} if self.budget else {}

    def wrap(self, fn):
        def node(state):
            self.n += 1
            return {**fn(state), **self.spent()}
        return node


def build_research_graph(llm, tools: dict[str, ToolSpec], tracer: Tracer, max_steps: int, counter: _Counter,
                         context_tokens: int = 24_000):
    defs = openai_tool_defs(tools)

    def fit(messages: list[dict]) -> list[dict]:
        """Keep the request under the research context budget; the task is never trimmed."""
        fitted, n = trim_tool_results(messages, context_tokens)
        if n:
            tracer.event("research", "trim", trimmed=n, est_tokens_after=estimate_tokens(fitted),
                         budget_tokens=context_tokens)
        return fitted

    def agent(s: ResearchState) -> ResearchState:
        messages = fit(s["messages"])
        if s["steps"] == 0:
            # Turn 1 must call a tool: otherwise the model often "finishes" with no research at all. Through
            # subAPI, a forced turn the model answers without a call fails as a 502, three times, and the run used
            # to crash (11 of 114 baseline runs). Then we ask once without forcing, rather than lose the run.
            try:
                r = llm.chat(messages, step="research", tools=defs, tool_choice="required")
            except ModelError:
                tracer.event("research", "nudge", reason="forced tool call rejected: asking without forcing")
                messages = messages + [{"role": "user", "content": RESEARCH_FIRST}]
                r = llm.chat(messages, step="research", tools=defs)
        else:
            r = llm.chat(messages, step="research", tools=defs)
        out: ResearchState = {"steps": s["steps"] + 1, "pending": r.tool_calls, "messages": messages}
        if r.tool_calls:
            out["messages"] = messages + [{"role": "assistant", "content": r.content, "tool_calls": [
                {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
                for c in r.tool_calls]}]
        else:
            out["raw"] = _parse_findings(r.content)
            if out["raw"] is None:  # prose instead of JSON: ask once more, in json mode
                out["messages"] = messages + [{"role": "assistant", "content": r.content or ""},
                                                   {"role": "user", "content": FINAL_ASK}]
        return out

    def run_tools(s: ResearchState) -> ResearchState:
        messages, results = list(s["messages"]), list(s["tool_results"])
        seen, repeats = dict(s.get("seen") or {}), s.get("repeats", 0)
        for c in s["pending"]:
            key = _call_key(c["name"], c["arguments"])
            if key in seen and not _was_trimmed(messages, key):  # same tool, same arguments: don't rerun
                repeats += 1
                res = LOOP_MSG.format(name=c["name"], turn=seen[key])
                tracer.event("research", "loop", tool=c["name"], args=c["arguments"], first_turn=seen[key],
                             repeats=repeats)
            else:
                seen[key] = s["steps"]
                res = call_tool(tools, c["name"], c["arguments"], tracer, "research")
                results.append(res)
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": res})
        return {"messages": messages, "tool_results": results, "pending": [], "seen": seen, "repeats": repeats}

    def finalize(s: ResearchState) -> ResearchState:
        messages, notes = list(s["messages"]), list(s["notes"])
        if messages[-1]["role"] == "tool":
            if s.get("repeats", 0) >= MAX_REPEATS:
                notes.append("stopped: repeated tool calls")
            elif in_reserve():
                notes.append("research stopped early: budget reserve reached")
            elif s["steps"] >= max_steps:
                notes.append("stopped: max_steps")
            messages.append({"role": "user", "content": FINAL_ASK})
        messages = fit(messages)
        r = llm.chat(messages, step="research_final", json_mode=True)
        raw = _parse_findings(r.content) or []
        if not raw:
            notes.append("research returned no parseable findings")
        return {"raw": raw, "notes": notes, "messages": messages}

    def after_agent(s: ResearchState) -> str:
        if s.get("pending"):
            return "tools"
        return END if s.get("raw") is not None else "finalize"

    def in_reserve() -> bool:
        return bool(counter.budget and counter.budget.in_reserve())

    def after_tools(s: ResearchState) -> str:
        if s["steps"] >= max_steps or s.get("repeats", 0) >= MAX_REPEATS or in_reserve():
            return "finalize"
        return "agent"

    g = StateGraph(ResearchState)
    g.add_node("agent", counter.wrap(agent))
    g.add_node("tools", counter.wrap(run_tools))
    g.add_node("finalize", counter.wrap(finalize))
    g.add_edge(START, "agent")
    g.add_conditional_edges("agent", after_agent, ["tools", "finalize", END])
    g.add_conditional_edges("tools", after_tools, ["agent", "finalize"])
    g.add_edge("finalize", END)
    return g.compile(checkpointer=False)  # research restarts whole on resume; it keeps no saved state


def build_engagement_graph(bundle: Bundle, llm, tools: dict[str, ToolSpec], tracer: Tracer, max_steps: int,
                           counter: _Counter, context_tokens: int = 24_000, checkpointer: Any = None):
    research_graph = build_research_graph(llm, tools, tracer, max_steps, counter, context_tokens)

    def research(s: EngagementState) -> EngagementState:
        if counter.budget and counter.budget.in_reserve():  # keep what is left for writing the options
            note = "research skipped: budget reserve reached"
            tracer.event("research", "stage", findings=0, notes=[note])
            return {"findings": [], "notes": s["notes"] + [note], **counter.spent()}
        sofar = Brief(bundle=bundle.name, known=s["known"], unknown=s["unknown"])
        start: ResearchState = {
            "messages": [{"role": "system", "content": RESEARCH_PROMPT},
                         {"role": "user", "content": _context(sofar, bundle)}],
            "steps": 0, "pending": [], "tool_results": [], "raw": None, "notes": []}
        out = research_graph.invoke(start, {"recursion_limit": 2 * max_steps + 10})
        notes = list(out["notes"])
        if out["tool_results"] and all(t.startswith("ERROR:") for t in out["tool_results"]):
            notes.append("research unavailable")
        findings = to_findings(out["raw"] or [])
        tracer.event("research", "stage", findings=len(findings), notes=notes)
        return {"findings": findings, "notes": s["notes"] + notes, **counter.spent()}

    def review(s: EngagementState) -> EngagementState:
        """Pause for a person before the brief is final. With auto-approve, approve without asking."""
        if s.get("auto_approve"):
            d = ReviewDecision(action="approve", reviewer="auto")
        else:
            d = ReviewDecision(**interrupt({"options": [o.model_dump() for o in s["options"]],
                                            "known": len(s["known"]), "unknown": len(s["unknown"])}))
        tracer.event("review", "review", action=d.action, dropped=d.drop, recommended=d.recommended,
                     reviewer=d.reviewer, round=s.get("review_rounds", 0) + 1)
        if d.action == "reject":
            rounds = s.get("review_rounds", 0) + 1
            if rounds >= MAX_REJECT_ROUNDS:
                return {"review": "rejected", "review_rounds": rounds, "review_note": d.feedback}
            return {"review": None, "review_rounds": rounds, "feedback": d.feedback}
        return {"options": apply_decision(s["options"], d), "review": review_label(d),
                "recommended": d.recommended, "review_note": d.feedback}

    def after_review(s: EngagementState) -> str:
        if s.get("review") is None:
            return "generate_options"
        return "render_report" if s["review"] == "rejected" else "write_proposal"

    def proposal(s: EngagementState) -> EngagementState:
        return {"proposal": write_proposal(s["known"], s["unknown"], s["findings"], s["options"],
                                           s.get("recommended"), llm, tracer)}

    def report(s: EngagementState) -> EngagementState:
        brief = Brief(bundle=bundle.name, known=s["known"], unknown=s["unknown"], findings=s["findings"],
                      options=s["options"], notes=s["notes"], review=s.get("review"),
                      review_note=s.get("review_note", ""), recommended=s.get("recommended"),
                      proposal=s.get("proposal"))
        text = render_report(brief, bundle)
        tracer.event("render_report", "stage", chars=len(text))
        return {"report": text}

    g = StateGraph(EngagementState)
    def _extract(s):
        previous = s.get("previous_known") or []
        proposed, kept = extract_known_with_proposed(bundle, llm, tracer, previous=previous or None)
        by_id = {k.id: k for k in previous}
        history, changes = list(s.get("known_history") or []), []
        for k in kept:
            old = by_id.get(k.supersedes or "")
            if old is None:
                continue
            history.append(old)
            doc = k.citations[0].doc_id if k.citations else "a later document"
            changes.append(UnknownItem(id=f"X{len(changes) + 1}", kind="contradiction",
                                       text=f"changed in {doc}: \"{old.text}\" is now \"{k.text}\"; confirm",
                                       citations=[*old.citations[:1], *k.citations[:1]]))
        kept = [k for k in kept if k.id not in {h.id for h in history}]
        return {"proposed_known": proposed, "known": kept, "known_history": history, "changes": changes}

    g.add_node("extract_known", counter.wrap(_extract))
    g.add_node("find_gaps", counter.wrap(lambda s: {"unknown": [*(s.get("changes") or []),
                                                                 *find_gaps(bundle, s["known"], llm, tracer)]}))
    g.add_node("research", research)  # its inner nodes are counted
    g.add_node("generate_options", counter.wrap(lambda s: {"options": generate_options(
        bundle, s["known"], s["unknown"], s["findings"], llm, tracer, feedback=s.get("feedback"))}))
    g.add_node("review", counter.wrap(review))
    g.add_node("render_report", counter.wrap(report))
    order = ["extract_known", "find_gaps", "research", "generate_options", "review"]
    g.add_edge(START, order[0])
    for a, b in zip(order, order[1:]):
        g.add_edge(a, b)
    g.add_node("write_proposal", counter.wrap(proposal))
    g.add_conditional_edges("review", after_review, ["generate_options", "write_proposal", "render_report"])
    g.add_edge("write_proposal", "render_report")
    g.add_edge("render_report", END)
    return g.compile(checkpointer=checkpointer)


# Our own types stored in saved state; anything else in a checkpoint is refused when it is loaded.
SAVED_TYPES = [("discovery.schemas", n) for n in
               ("KnownItem", "UnknownItem", "Finding", "Option", "Citation", "Proposal", "ProposalSection")]


class NotAwaitingReview(Exception):
    def __init__(self, run_id: str):
        super().__init__(f"run {run_id} is not awaiting review")


class RunNotFound(Exception):
    def __init__(self, run_id: str):
        super().__init__(f"no saved run '{run_id}' (look in the runs folder for the id)")
        self.run_id = run_id


@contextmanager
def open_checkpointer(runs_dir: Path):
    """SQLite store for every run's saved state, one row set per run id (thread). One connection per
    run, WAL mode and a lock timeout, so two runs at once (the web UI) don't block each other."""
    Path(runs_dir).mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(Path(runs_dir) / "checkpoints.sqlite"), check_same_thread=False, timeout=30)
    try:
        _ensure_wal(conn)
        yield SqliteSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=SAVED_TYPES))
    finally:
        conn.close()


def _ensure_wal(conn: sqlite3.Connection, tries: int = 50) -> None:
    """Switch the database to WAL once. Switching needs an exclusive lock and doesn't wait on the busy
    timeout, so two runs opening a fresh database together retry briefly instead of failing."""
    for _ in range(tries):
        try:
            if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal":
                return
            conn.execute("PRAGMA journal_mode=WAL")
            return
        except sqlite3.OperationalError:
            time.sleep(0.1)
    raise sqlite3.OperationalError("could not switch checkpoints.sqlite to WAL mode (database busy)")


def _new_run_id(runs_dir: Path, bundle_name: str) -> str:
    """A new run id, claimed by creating its folder, so two runs in the same second never share one
    (the id is also the saved state's key)."""
    base = f"{time.strftime('%Y%m%d-%H%M%S')}-{bundle_name}"
    Path(runs_dir).mkdir(parents=True, exist_ok=True)
    run_id, n = base, 1
    while True:
        try:
            (Path(runs_dir) / run_id).mkdir()
            return run_id
        except FileExistsError:
            n += 1
            run_id = f"{base}-{n}"


def run_engagement(bundle_dir: Path, settings: Settings, llm: Any = None, *, auto_approve: bool = False) -> RunResult:
    bundle = load_bundle(Path(bundle_dir))  # BundleError before any run folder is created
    check_bundle_size(bundle, settings.max_bundle_tokens)
    run_id = _new_run_id(settings.runs_dir, bundle.name)
    first = {"bundle_dir": str(Path(bundle_dir).resolve()), "bundle_dirs": [str(Path(bundle_dir).resolve())],
             "auto_approve": auto_approve,
             "notes": [f"input warning: {w}" for w in bundle.warnings]}
    return _drive(run_id, bundle, settings, llm, first, spent=(0.0, 0))


def _saved_values(settings: Settings, run_id: str) -> dict:
    with open_checkpointer(settings.runs_dir) as saver:
        saved = saver.get_tuple({"configurable": {"thread_id": run_id}})
    if saved is None:
        raise RunNotFound(run_id)
    return saved.checkpoint["channel_values"]


def awaiting_review(values: dict) -> bool:
    """Options exist and nobody has decided on them yet (and the run did not stop on a cap)."""
    return bool(values.get("options")) and values.get("review") is None and not values.get("report") \
        and not values.get("stopped_reason")


def resume_engagement(run_id: str, settings: Settings, llm: Any = None, *, auto_approve: bool = False,
                      decision: Any = None, max_cost: float | None = None, max_calls: int | None = None,
                      require_awaiting: bool = False) -> RunResult:
    """Carry on a saved run from its last finished stage: after a crash, a cap, or a review pause.
    `decision` is a ReviewDecision as a dict; it is checked against the saved options before anything runs."""
    values = _saved_values(settings, run_id)
    bundle = _saved_bundle(values)
    if require_awaiting and not awaiting_review(values):
        raise NotAwaitingReview(run_id)
    if decision is not None:
        apply_decision(values.get("options", []), ReviewDecision(**decision))  # ValueError before any work
    run_dir = Path(settings.runs_dir) / run_id
    if values.get("report") and (run_dir / "report.md").exists():
        return _result(run_id, bundle, values, Tracer(run_dir, load_pricing()), steps=0, latency_ms=0,
                       already_finished=True)
    graph_input = Command(resume=decision) if decision is not None else None
    update = {"stopped_reason": None, **({"auto_approve": True} if auto_approve else {})}
    if values.get("review") == STOPPED_EARLY:  # the stop is over; the review is still to come
        update["review"] = None
    caps = {k: v for k, v in (("max_run_cost_usd", max_cost), ("max_run_model_calls", max_calls)) if v is not None}
    return _drive(run_id, bundle, settings.model_copy(update=caps), llm, graph_input, update=update,
                  spent=(values.get("spent_usd", 0.0), values.get("model_calls", 0)))


def _saved_bundle(values: dict) -> Bundle:
    dirs = [Path(d) for d in (values.get("bundle_dirs") or [values["bundle_dir"]])]
    return load_bundles(dirs, dirs[0].name)


def add_meeting(run_id: str, folder: Path, settings: Settings, llm: Any = None, *,
                auto_approve: bool = False) -> RunResult:
    """Add a later meeting's documents (a folder with docs/) to a finished engagement and run it again:
    restated facts gain citations, changed ones are superseded and flagged, then gaps, research, options,
    review and the report run again on the whole bundle."""
    values = _saved_values(settings, run_id)
    if awaiting_review(values):
        raise ValueError(f"run {run_id} is awaiting review; review it before adding documents")
    dirs = [str(d) for d in (values.get("bundle_dirs") or [values["bundle_dir"]])]
    load_bundles([Path(d) for d in dirs] + [Path(folder)], Path(dirs[0]).name)  # refuse duplicates before copying
    dest = Path(settings.runs_dir) / run_id / "added" / str(len(dirs))
    shutil.copytree(Path(folder) / "docs", dest / "docs")
    if (Path(folder) / "manifest.yaml").exists():
        shutil.copy(Path(folder) / "manifest.yaml", dest / "manifest.yaml")
    dirs.append(str(dest.resolve()))
    bundle = load_bundles([Path(d) for d in dirs], Path(dirs[0]).name)
    graph_input = {"bundle_dirs": dirs, "previous_known": values.get("known", []), "report": None, "review": None,
                   "proposal": None, "stopped_reason": None, "review_rounds": 0, "feedback": None,
                   "recommended": None, "changes": [], "auto_approve": auto_approve,
                   "notes": [f"documents added: {', '.join(sorted(load_bundle(dest).docs))}"]}
    return _drive(run_id, bundle, settings, llm, graph_input,
                  spent=(values.get("spent_usd", 0.0), values.get("model_calls", 0)))


def _drive(run_id: str, bundle: Bundle, settings: Settings, llm: Any, graph_input: Any, *,
           spent: tuple[float, int], update: dict | None = None) -> RunResult:
    started = time.perf_counter()
    run_dir = Path(settings.runs_dir) / run_id
    pricing = load_pricing()
    tracer = Tracer(run_dir, pricing)
    budget = Budget(settings.max_run_cost_usd, settings.max_run_model_calls, spent_usd=spent[0], calls=spent[1])
    llm = BudgetedLLM(llm or LLMClient(settings, tracer), budget, pricing, settings.model, tracer)
    counter = _Counter(budget)
    config = {"configurable": {"thread_id": run_id}}
    with open_checkpointer(settings.runs_dir) as saver:
        graph = build_engagement_graph(bundle, llm, build_tools(bundle, settings, tracer), tracer,
                                       settings.max_research_steps, counter, settings.research_context_tokens,
                                       checkpointer=saver)
        if update:
            graph.update_state(config, update)
        try:
            graph.invoke(graph_input, config)
        except BudgetExceeded as e:
            snapshot = graph.get_state(config)
            nxt = snapshot.next[0] if snapshot.next else "the end"
            reason = f"stopped: {e.reason} reached before {nxt}"
            tracer.event("budget", "budget", stopped=reason, spent_usd=round(budget.spent_usd, 6),
                         model_calls=budget.calls)
            graph.update_state(config, {"stopped_reason": reason,
                                        "review": snapshot.values.get("review") or STOPPED_EARLY,
                                        **counter.spent()})
            values = dict(graph.get_state(config).values)
            return _finish_stopped(run_id, bundle, values, tracer, counter.n,
                                   int((time.perf_counter() - started) * 1000))
        snapshot = graph.get_state(config)
        values = snapshot.values
    latency = int((time.perf_counter() - started) * 1000)
    if snapshot.next:  # paused at the review: nothing final to write yet
        return _result(run_id, bundle, values, tracer, counter.n, latency, awaiting_review=True)
    return _finish(run_id, bundle, values, tracer, counter.n, latency)


def _finish_stopped(run_id: str, bundle: Bundle, values: dict, tracer: Tracer, steps: int,
                    latency_ms: int) -> RunResult:
    """A cap was hit: write the report from what the run had, with the reason in the run notes. The saved
    state keeps no report, so `resume` can carry on from where it stopped."""
    values["notes"] = list(values.get("notes", [])) + [values["stopped_reason"]]
    brief = Brief(bundle=bundle.name, known=values.get("known", []), unknown=values.get("unknown", []),
                  findings=values.get("findings", []), options=values.get("options", []), notes=values["notes"],
                  review=values.get("review"))
    return _finish(run_id, bundle, {**values, "report": render_report(brief, bundle)}, tracer, steps, latency_ms)


def _finish(run_id: str, bundle: Bundle, values: dict, tracer: Tracer, steps: int, latency_ms: int) -> RunResult:
    run_dir = tracer.run_dir
    result = _result(run_id, bundle, values, tracer, steps, latency_ms)
    result.report_path.write_text(values["report"], encoding="utf-8")
    if result.brief.proposal and not values.get("stopped_reason"):
        (run_dir / "proposal.md").write_text(render_proposal(result.brief.proposal, bundle.name, result.brief.review, result.brief.options), encoding="utf-8")
    (run_dir / "brief.json").write_text(result.brief.model_dump_json(indent=2), encoding="utf-8")
    tracer.run_summary(stopped_reason=values.get("stopped_reason"), review=values.get("review"))
    return result


def _result(run_id: str, bundle: Bundle, values: dict, tracer: Tracer, steps: int, latency_ms: int,
            **flags) -> RunResult:
    brief = Brief(bundle=bundle.name, known=values.get("known", []), proposed_known=values.get("proposed_known", []),
                  unknown=values.get("unknown", []), findings=values.get("findings", []),
                  options=values.get("options", []), notes=values.get("notes", []), review=values.get("review"),
                  review_note=values.get("review_note", ""), recommended=values.get("recommended"),
                  proposal=values.get("proposal"), known_history=values.get("known_history") or [])
    t = tracer.totals()
    return RunResult(run_id=run_id, brief=brief, trace_path=tracer.path, report_path=tracer.run_dir / "report.md",
                     total_tokens=t["tokens_in"] + t["tokens_out"], cost_usd=t["cost_usd"], latency_ms=latency_ms,
                     steps=steps, stopped_reason=values.get("stopped_reason"), review=values.get("review"),
                     **flags)

