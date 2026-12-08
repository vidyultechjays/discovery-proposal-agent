"""Hand-rolled research loop (Week 1 Tuesday baseline, no framework).

model -> tool calls -> tool results -> repeat, capped at max_steps model calls."""
from __future__ import annotations

import json
import re
from pathlib import Path

from discovery.documents import Bundle
from discovery.schemas import Brief, Finding
from discovery.tools import ToolSpec, call_tool, openai_tool_defs
from discovery.trace import Tracer

PROMPT = (Path(__file__).parent / "prompts" / "research.md").read_text(encoding="utf-8")
FINAL_ASK = 'Stop researching now. Reply with ONLY the JSON: {"findings": [{"text": "...", "url": "..."}]}'


def _context(brief: Brief, bundle: Bundle) -> str:
    known = "\n".join(f"- {k.text}" for k in brief.known) or "- (none extracted yet)"
    unknown = "\n".join(f"- [{u.kind}] {u.text}" for u in brief.unknown) or "- (none)"
    docs = ", ".join(f"{d.doc_id} ({d.doc_type})" for d in bundle.docs.values())
    client = f"Client company: {bundle.client}\n" if bundle.client else ""
    return f"{client}Client documents: {docs}\n\nWhat we know:\n{known}\n\nOpen questions to research:\n{unknown}"


def _parse_findings(content: str | None) -> list[dict] | None:
    if not content:
        return None
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", content.strip())
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    items = data.get("findings") if isinstance(data, dict) else None
    return items if isinstance(items, list) else None


def run_research(brief_so_far: Brief, bundle: Bundle, llm, tools: dict[str, ToolSpec], tracer: Tracer,
                 max_steps: int) -> tuple[list[Finding], list[str]]:
    notes: list[str] = []
    messages = [{"role": "system", "content": PROMPT}, {"role": "user", "content": _context(brief_so_far, bundle)}]
    defs = openai_tool_defs(tools)
    tool_results: list[str] = []
    raw = None
    for _ in range(max_steps):
        r = llm.chat(messages, step="research", tools=defs)
        if not r.tool_calls:
            raw = _parse_findings(r.content)
            if raw is None:
                messages += [{"role": "assistant", "content": r.content or ""}, {"role": "user", "content": FINAL_ASK}]
            break
        messages.append({"role": "assistant", "content": r.content, "tool_calls": [
            {"id": c["id"], "type": "function", "function": {"name": c["name"], "arguments": c["arguments"]}}
            for c in r.tool_calls]})
        for c in r.tool_calls:
            out = call_tool(tools, c["name"], c["arguments"], tracer, "research")
            tool_results.append(out)
            messages.append({"role": "tool", "tool_call_id": c["id"], "content": out})
    else:
        notes.append("stopped: max_steps")
        messages.append({"role": "user", "content": FINAL_ASK})
    if raw is None:
        r = llm.chat(messages, step="research_final", json_mode=True)
        raw = _parse_findings(r.content) or []
        if not raw:
            notes.append("research returned no parseable findings")
    if tool_results and all(t.startswith("ERROR:") for t in tool_results):
        notes.append("research unavailable")
    findings = to_findings(raw)
    tracer.event("research", "stage", findings=len(findings), notes=notes)
    return findings, notes


def to_findings(raw: list) -> list[Finding]:
    """Keep only findings with an http(s) source URL, numbered L1, L2, ..."""
    sourced = (f for f in raw if isinstance(f, dict) and str(f.get("url", "")).startswith("http"))
    return [Finding(id=f"L{i}", text=str(f.get("text", "")).strip(), url=str(f.get("url", "")).strip(),
                    provenance=f.get("provenance") if f.get("provenance") in ("company_research", "inferred")
                    else "landscape")
            for i, f in enumerate(sourced, 1)]
