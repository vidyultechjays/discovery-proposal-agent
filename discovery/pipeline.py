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
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, TypedDict

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command

from discovery.config import Settings
from discovery.context import check_bundle_size, estimate_tokens, trim_tool_results
from discovery.documents import Bundle, load_bundle
from discovery.llm import LLMClient
from discovery.raw_loop import FINAL_ASK, PROMPT as RESEARCH_PROMPT, _context, _parse_findings, to_findings
from discovery.schemas import Brief, Finding, KnownItem, Option, RunResult, UnknownItem
from discovery.stages import extract_known_with_proposed, find_gaps, generate_options, render_report
from discovery.tools import ToolSpec, build_tools, call_tool, openai_tool_defs
from discovery.trace import Tracer, load_pricing


class EngagementState(TypedDict, total=False):
    bundle_dir: str
    auto_approve: bool
    spent_usd: float
    model_calls: int
    review: str | None
    stopped_reason: str | None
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


LOOP_MSG = "ERROR: {name}: you already ran this exact call on turn {turn}. Use that result, or try a different call."
MAX_REPEATS = 3


def _call_key(name: str, arguments: str) -> str:
    """Same tool + same arguments, whatever the key order or spacing."""
    try:
        return name + ":" + json.dumps(json.loads(arguments or "{}"), sort_keys=True)
    except json.JSONDecodeError:
        return name + ":" + (arguments or "")


class _Counter:
    def __init__(self):
        self.n = 0

    def wrap(self, fn):
        def node(state):
            self.n += 1
            return fn(state)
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
        # Turn 1 must call a tool: otherwise the model sometimes "finishes" with no research at all.
        r = llm.chat(messages, step="research", tools=defs,
                     tool_choice="required" if s["steps"] == 0 else None)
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
            if key in seen:  # the same tool with the same arguments: don't run it again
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

    def after_tools(s: ResearchState) -> str:
        return "finalize" if s["steps"] >= max_steps or s.get("repeats", 0) >= MAX_REPEATS else "agent"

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
        return {"findings": findings, "notes": s["notes"] + notes}

    def report(s: EngagementState) -> EngagementState:
        brief = Brief(bundle=bundle.name, known=s["known"], unknown=s["unknown"], findings=s["findings"],
                      options=s["options"], notes=s["notes"])
        text = render_report(brief)
        tracer.event("render_report", "stage", chars=len(text))
        return {"report": text}

    g = StateGraph(EngagementState)
    def _extract(s):
        proposed, kept = extract_known_with_proposed(bundle, llm, tracer)
        return {"proposed_known": proposed, "known": kept}

    g.add_node("extract_known", counter.wrap(_extract))
    g.add_node("find_gaps", counter.wrap(lambda s: {"unknown": find_gaps(bundle, s["known"], llm, tracer)}))
    g.add_node("research", research)  # its inner nodes are counted
    g.add_node("generate_options", counter.wrap(lambda s: {"options": generate_options(
        bundle, s["known"], s["unknown"], s["findings"], llm, tracer)}))
    g.add_node("render_report", counter.wrap(report))
    order = ["extract_known", "find_gaps", "research", "generate_options", "render_report"]
    g.add_edge(START, order[0])
    for a, b in zip(order, order[1:]):
        g.add_edge(a, b)
    g.add_edge(order[-1], END)
    return g.compile(checkpointer=checkpointer)


# Our own types stored in saved state; anything else in a checkpoint is refused when it is loaded.
SAVED_TYPES = [("discovery.schemas", n) for n in
               ("KnownItem", "UnknownItem", "Finding", "Option", "Citation", "Proposal", "ProposalSection")]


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
        conn.execute("PRAGMA journal_mode=WAL")
        yield SqliteSaver(conn, serde=JsonPlusSerializer(allowed_msgpack_modules=SAVED_TYPES))
    finally:
        conn.close()


def _new_run_id(runs_dir: Path, bundle_name: str) -> str:
    base = f"{time.strftime('%Y%m%d-%H%M%S')}-{bundle_name}"
    run_id, n = base, 1
    while (Path(runs_dir) / run_id).exists():  # never reuse a run id: it is also the saved state's key
        n += 1
        run_id = f"{base}-{n}"
    return run_id


def run_engagement(bundle_dir: Path, settings: Settings, llm: Any = None, *, auto_approve: bool = False) -> RunResult:
    bundle = load_bundle(Path(bundle_dir))  # BundleError before any run folder is created
    check_bundle_size(bundle, settings.max_bundle_tokens)
    run_id = _new_run_id(settings.runs_dir, bundle.name)
    first = {"bundle_dir": str(Path(bundle_dir).resolve()), "auto_approve": auto_approve,
             "notes": [f"input warning: {w}" for w in bundle.warnings]}
    return _drive(run_id, bundle, settings, llm, first)


def _saved_values(settings: Settings, run_id: str) -> dict:
    with open_checkpointer(settings.runs_dir) as saver:
        saved = saver.get_tuple({"configurable": {"thread_id": run_id}})
    if saved is None:
        raise RunNotFound(run_id)
    return saved.checkpoint["channel_values"]


def resume_engagement(run_id: str, settings: Settings, llm: Any = None, *, auto_approve: bool = False,
                      decision: Any = None, max_cost: float | None = None,
                      max_calls: int | None = None) -> RunResult:
    """Carry on a saved run from its last finished stage: after a crash, a cap, or a review pause."""
    values = _saved_values(settings, run_id)
    bundle = load_bundle(Path(values["bundle_dir"]))
    run_dir = Path(settings.runs_dir) / run_id
    if "report" in values and (run_dir / "report.md").exists():
        return _result(run_id, bundle, values, Tracer(run_dir, load_pricing()), steps=0, latency_ms=0,
                       already_finished=True)
    graph_input = Command(resume=decision) if decision is not None else None
    update = {"auto_approve": True} if auto_approve else {}
    return _drive(run_id, bundle, settings, llm, graph_input, update=update)


def _drive(run_id: str, bundle: Bundle, settings: Settings, llm: Any, graph_input: Any, *,
           update: dict | None = None) -> RunResult:
    started = time.perf_counter()
    run_dir = Path(settings.runs_dir) / run_id
    tracer = Tracer(run_dir, load_pricing())
    llm = llm or LLMClient(settings, tracer)
    counter = _Counter()
    config = {"configurable": {"thread_id": run_id}}
    with open_checkpointer(settings.runs_dir) as saver:
        graph = build_engagement_graph(bundle, llm, build_tools(bundle, settings, tracer), tracer,
                                       settings.max_research_steps, counter, settings.research_context_tokens,
                                       checkpointer=saver)
        if update:
            graph.update_state(config, update)
        graph.invoke(graph_input, config)
        values = graph.get_state(config).values
    return _finish(run_id, bundle, values, tracer, counter.n, int((time.perf_counter() - started) * 1000))


def _finish(run_id: str, bundle: Bundle, values: dict, tracer: Tracer, steps: int, latency_ms: int) -> RunResult:
    run_dir = tracer.run_dir
    result = _result(run_id, bundle, values, tracer, steps, latency_ms)
    result.report_path.write_text(values["report"], encoding="utf-8")
    (run_dir / "brief.json").write_text(result.brief.model_dump_json(indent=2), encoding="utf-8")
    tracer.run_summary(stopped_reason=values.get("stopped_reason"), review=values.get("review"))
    return result


def _result(run_id: str, bundle: Bundle, values: dict, tracer: Tracer, steps: int, latency_ms: int,
            **flags) -> RunResult:
    brief = Brief(bundle=bundle.name, known=values.get("known", []), proposed_known=values.get("proposed_known", []),
                  unknown=values.get("unknown", []), findings=values.get("findings", []),
                  options=values.get("options", []), notes=values.get("notes", []))
    t = tracer.totals()
    return RunResult(run_id=run_id, brief=brief, trace_path=tracer.path, report_path=tracer.run_dir / "report.md",
                     total_tokens=t["tokens_in"] + t["tokens_out"], cost_usd=t["cost_usd"], latency_ms=latency_ms,
                     steps=steps, stopped_reason=values.get("stopped_reason"), review=values.get("review"),
                     **flags)

