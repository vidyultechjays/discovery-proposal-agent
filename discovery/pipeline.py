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
import time
from pathlib import Path
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph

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
    return g.compile()


def build_engagement_graph(bundle: Bundle, llm, tools: dict[str, ToolSpec], tracer: Tracer, max_steps: int,
                           counter: _Counter, context_tokens: int = 24_000):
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
    return g.compile()


def run_engagement(bundle_dir: Path, settings: Settings, llm: Any = None) -> RunResult:
    started = time.perf_counter()
    bundle = load_bundle(Path(bundle_dir))  # BundleError before any run folder is created
    check_bundle_size(bundle, settings.max_bundle_tokens)
    run_id = f"{time.strftime('%Y%m%d-%H%M%S')}-{bundle.name}"
    run_dir = Path(settings.runs_dir) / run_id
    tracer = Tracer(run_dir, load_pricing())
    llm = llm or LLMClient(settings, tracer)
    counter = _Counter()
    graph = build_engagement_graph(bundle, llm, build_tools(bundle, settings, tracer), tracer, settings.max_research_steps,
                                   counter, settings.research_context_tokens)
    state = graph.invoke({"notes": [f"input warning: {w}" for w in bundle.warnings]})

    brief = Brief(bundle=bundle.name, known=state["known"], proposed_known=state["proposed_known"],
                  unknown=state["unknown"], findings=state["findings"],
                  options=state["options"], notes=state["notes"])
    report_path = run_dir / "report.md"
    report_path.write_text(state["report"], encoding="utf-8")
    (run_dir / "brief.json").write_text(brief.model_dump_json(indent=2), encoding="utf-8")
    tracer.run_summary(stopped_reason=None, review=None)
    t = tracer.totals()
    return RunResult(run_id=run_id, brief=brief, trace_path=tracer.path, report_path=report_path,
                     total_tokens=t["tokens_in"] + t["tokens_out"], cost_usd=t["cost_usd"],
                     latency_ms=int((time.perf_counter() - started) * 1000), steps=counter.n)

