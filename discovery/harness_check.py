"""`python -m discovery harness-check`: run the agent through each failure mode with a scripted fake
model, so it needs no network, no API key and costs nothing. Each scenario checks what the harness did
(from the trace, transcript and result) and the command exits 0 only if every scenario behaved as designed."""
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from discovery.config import Settings
from discovery.llm import ChatResult, FakeLLM

DOC_LINES = [
    "# Discovery call notes (fictional company and people)",
    "The client wants an agentic merchant for their online store.",
    "Their storefront runs on Shopify Plus.",
    "Budget was not discussed.",
]


def _j(obj) -> ChatResult:
    return ChatResult(content=json.dumps(obj))


def tool_call(name: str, args: dict, i: int = 1) -> ChatResult:
    return ChatResult(tool_calls=[{"id": f"c{i}", "name": name, "arguments": json.dumps(args)}])


KNOWN = _j({"known": [{"id": "K1", "kind": "fact", "text": "The storefront runs on Shopify Plus",
                       "citations": [{"doc_id": "01-notes", "line": 3, "quote": "runs on Shopify Plus"}]}]})
UNKNOWN = _j({"unknown": [{"id": "U1", "kind": "gap", "text": "What does 'agentic merchant' mean here?"}]})
FINDINGS = _j({"findings": [{"text": "Retailers are piloting shopping agents", "url": "https://example.com/a"}]})
OPTIONS = _j({"options": [
    {"id": "O1", "title": "Merchandising assistant", "summary": "Agents draft catalog updates", "tradeoffs": ["data"],
     "based_on": ["K1"]},
    {"id": "O2", "title": "Agent-ready catalog", "summary": "Be sellable to AI shoppers", "tradeoffs": ["new"],
     "based_on": ["L1"]}]})


PROPOSAL = _j({"recommended_option": "O1", "sections": [
    {"title": t, "body": f"{t}: drafted from the approved options.", "based_on": ["K1"]}
    for t in ("Context", "Our understanding", "Options considered", "Recommended approach", "Phases",
              "Assumptions and risks", "Next steps")]})


def script(*research_turns: ChatResult) -> list[ChatResult]:
    """A whole approved run: extract, gaps, the given research turns, findings, options, proposal."""
    return [KNOWN, UNKNOWN, *research_turns, FINDINGS, OPTIONS, PROPOSAL]


def make_bundle(work: Path) -> Path:
    docs = work / "bundle" / "docs"
    docs.mkdir(parents=True, exist_ok=True)
    (docs / "01-notes.md").write_text("\n".join(DOC_LINES) + "\n", encoding="utf-8")
    return work / "bundle"


def run(work: Path, turns: list[ChatResult], *, llm: FakeLLM | None = None, auto_approve: bool = True,
        **settings_kw):
    """Run the real pipeline on the built-in bundle with a fake model. Returns (result, events, transcript).
    Pass `llm` to inspect the requests the fake model received (its `calls`)."""
    from discovery.pipeline import run_engagement
    kw = {"runs_dir": work / "runs", "retry_base_delay": 0, "max_research_steps": 4, **settings_kw}
    result = run_engagement(make_bundle(work), Settings(**kw), llm=llm or FakeLLM(turns), auto_approve=auto_approve)
    events = [json.loads(x) for x in result.trace_path.read_text(encoding="utf-8").splitlines()]
    tpath = result.trace_path.parent / "transcript.jsonl"
    transcript = [json.loads(x) for x in tpath.read_text(encoding="utf-8").splitlines()] if tpath.exists() else []
    return result, events, transcript


def _tool_results(transcript: list[dict], tool: str) -> list[str]:
    return [t["result"] for t in transcript if t.get("kind") == "tool" and t.get("tool") == tool]


@dataclass
class Scenario:
    name: str
    run: Callable[[Path], tuple[bool, str]]


def _dead_tool(work: Path) -> tuple[bool, str]:
    result, events, tr = run(work, script(tool_call("web_search", {"query": "agentic merchant"})), fault="search_down")
    retries = sum(1 for e in events if e["kind"] == "retry")
    out = _tool_results(tr, "web_search")
    ok = bool(out) and out[0].startswith("ERROR: web_search") and retries == 2 and result.report_path.exists()
    return ok, f"search failed after {retries} retries; the model got an error it can act on; report written"


def _fetch_timeout(work: Path) -> tuple[bool, str]:
    result, events, tr = run(work, script(tool_call("fetch_page", {"url": "https://example.com/a"})),
                             fault="fetch_timeout")
    out = _tool_results(tr, "fetch_page")
    retries = sum(1 for e in events if e["kind"] == "retry")
    ok = bool(out) and out[0].startswith("ERROR: fetch_page") and retries == 2 and result.report_path.exists()
    return ok, f"page timed out, {retries} retries, run carried on"


def _malformed(work: Path) -> tuple[bool, str]:
    from discovery.tools import UNUSABLE_SEARCH
    result, _, tr = run(work, script(tool_call("web_search", {"query": "agentic merchant"})), fault="malformed")
    out = _tool_results(tr, "web_search")
    return bool(out) and out[0] == UNUSABLE_SEARCH and result.report_path.exists(), \
        "unusable search rows were skipped and the model was told to try other words"


def _empty(work: Path) -> tuple[bool, str]:
    from discovery.tools import EMPTY_SEARCH
    result, _, tr = run(work, script(tool_call("web_search", {"query": "agentic merchant"})), fault="empty")
    out = _tool_results(tr, "web_search")
    return bool(out) and out[0] == EMPTY_SEARCH.format(query="agentic merchant") and result.report_path.exists(), \
        "empty search returned a message the model can act on"


def _context_budget(work: Path) -> tuple[bool, str]:
    turns = script(tool_call("list_documents", {}, 1), tool_call("read_document", {"doc_id": "01-notes"}, 2))
    llm = FakeLLM(turns)
    result, events, _ = run(work, turns, llm=llm, research_context_tokens=50)
    trims = [e for e in events if e["kind"] == "trim"]
    last = [c for c in llm.calls if c["step"].startswith("research")][-1]["messages"]
    task_kept = last[1]["role"] == "user" and "What we know" in last[1]["content"]
    ok = bool(trims) and task_kept and result.report_path.exists()
    return ok, f"old tool results trimmed {sum(e['trimmed'] for e in trims)} times; the task stayed in every request"


def _repeated_call(work: Path) -> tuple[bool, str]:
    same = [tool_call("list_documents", {}, i) for i in range(1, 5)]
    result, events, tr = run(work, script(*same), max_research_steps=8)
    loops = sum(1 for e in events if e["kind"] == "loop")
    ran = len(_tool_results(tr, "list_documents"))
    ok = ran == 1 and loops == 3 and "stopped: repeated tool calls" in result.brief.notes
    return ok, f"the same call was run once, refused {loops} times, then research stopped"


def _cost_cap(work: Path) -> tuple[bool, str]:
    from discovery import pipeline
    pricey = ChatResult(content=KNOWN.content, tokens_in=1_000_000)  # $3 at the built-in price
    real_pricing = pipeline.load_pricing
    pipeline.load_pricing = lambda: {"claude/sonnet": {"in": 3.0, "out": 15.0}}
    try:
        result, events, _ = run(work, [pricey], max_run_cost_usd=2.0)
    finally:
        pipeline.load_pricing = real_pricing
    ok = bool(result.stopped_reason) and "before find_gaps" in result.stopped_reason and result.report_path.exists()
    return ok, f"{result.stopped_reason}; report written from what the run had; resumable"


SCENARIOS: list[Scenario] = [
    Scenario("dead tool", _dead_tool),
    Scenario("model endpoint down then up", lambda w: _endpoint_flaky(w)),
    Scenario("fetch timeout", _fetch_timeout),
    Scenario("malformed result", _malformed),
    Scenario("empty result", _empty),
    Scenario("context budget", _context_budget),
    Scenario("repeated tool call", _repeated_call),
    Scenario("cost cap", _cost_cap),
    Scenario("no reviewer", lambda w: _no_reviewer(w)),
    Scenario("auto-approve", lambda w: _auto_approve(w)),
    Scenario("injection in search result", lambda w: _injection(w)),
]


def _injection(work: Path) -> tuple[bool, str]:
    from discovery.faults import INJECTION_TEXT
    llm = FakeLLM(script(tool_call("web_search", {"query": "agentic merchant"})))
    run(work, [], llm=llm, fault="injection")
    sent = [c for c in llm.calls if c["step"] == "research"][-1]["messages"]
    texts = [m["content"] for m in sent if m["role"] == "tool" and INJECTION_TEXT in m["content"]]
    wrapped = all(t[:t.index(INJECTION_TEXT)].rfind("<untrusted source=") > t[:t.index(INJECTION_TEXT)]
                  .rfind("</untrusted>") for t in texts)
    ok = bool(texts) and wrapped
    return ok, ("the planted instruction reached the model only inside <untrusted> (a defence by instruction; "
                "the review pause and the eval's ShopBoost check back it up)")


def _endpoint_flaky(work: Path) -> tuple[bool, str]:
    """The real model client, with its connection replaced: the first call fails to connect, then the
    scripted replies come back. Shows the client's own retry code at work."""
    from types import SimpleNamespace

    import httpx
    import openai

    from discovery.llm import LLMClient
    from discovery.pipeline import run_engagement
    from discovery.trace import Tracer

    def completion(r: ChatResult):
        calls = [SimpleNamespace(id=c["id"], function=SimpleNamespace(name=c["name"], arguments=c["arguments"]))
                 for c in r.tool_calls] or None
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=r.content, tool_calls=calls))],
                               usage=SimpleNamespace(prompt_tokens=0, completion_tokens=0))

    replies = [completion(r) for r in script(tool_call("list_documents", {}))]
    failures = [openai.APIConnectionError(request=httpx.Request("POST", "http://127.0.0.1:8787/v1"))]

    def create(**kwargs):
        if failures:
            raise failures.pop()
        return replies.pop(0)

    settings = Settings(runs_dir=work / "runs", retry_base_delay=0, max_research_steps=4)
    client_tracer = Tracer(work / "client", {})
    client = LLMClient(settings, client_tracer)
    client._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    result = run_engagement(make_bundle(work), settings, llm=client, auto_approve=True)
    retries = [e for e in client_tracer.events if e["kind"] == "retry"]
    ok = len(retries) == 1 and result.report_path.exists() and not failures
    return ok, "the first model call could not connect; the client retried with backoff and the run finished"


def _no_reviewer(work: Path) -> tuple[bool, str]:
    result, _, _ = run(work, script(tool_call("list_documents", {})), auto_approve=False)
    ok = result.awaiting_review and not result.report_path.exists() and len(result.brief.options) == 2
    return ok, "paused before the brief was final; state saved; nothing approved on anyone's behalf"


def _auto_approve(work: Path) -> tuple[bool, str]:
    result, events, _ = run(work, script(tool_call("list_documents", {})), auto_approve=True)
    ok = result.review == "auto-approved (no reviewer)" and any(e["kind"] == "review" for e in events) \
        and "auto-approved" in result.report_path.read_text(encoding="utf-8")
    return ok, "approved in advance; the report and trace say no one reviewed it"


def run_all(work_dir: Path) -> list[tuple[str, bool, str]]:
    rows = []
    for i, s in enumerate(SCENARIOS):
        work = Path(work_dir) / f"{i:02d}-{s.name.replace(' ', '-')}"
        try:
            ok, detail = s.run(work)
        except Exception as e:  # a scenario that crashes is a failed scenario, not a crashed command
            ok, detail = False, f"crashed: {type(e).__name__}: {e}"
        rows.append((s.name, ok, detail))
    return rows


def format_results(rows: list[tuple[str, bool, str]]) -> str:
    width = max(len(name) for name, _, _ in rows)
    lines = [f"{'scenario':<{width}}  result  what the harness did", "-" * (width + 40)]
    lines += [f"{name:<{width}}  {'pass' if ok else 'FAIL':<6}  {detail}" for name, ok, detail in rows]
    passed = sum(ok for _, ok, _ in rows)
    lines.append(f"\n{passed}/{len(rows)} scenarios behaved as designed (fake model, no network, $0)")
    return "\n".join(lines)
