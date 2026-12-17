"""Path checks: was the run's route sensible, not just its answer? Read from the run's trace.jsonl.

- searched_before_options: a search tool was called (even if it failed) before options were written.
  None when search was switched off on purpose (the weakened agent), so that isn't counted as a path failure.
- no_repeated_calls: no tool was called twice with the same arguments (wasted steps; loop detection should
  stop this, so a repeat means it didn't).
- research_steps_ok: research model turns stayed within MAX_RESEARCH_STEPS.
- stage_order_ok: stages finished in pipeline order.
"""
from __future__ import annotations

import json
from pathlib import Path

ORDER = ["extract_known", "find_gaps", "research", "generate_options", "write_proposal", "render_report"]
SEARCH_TOOLS = {"web_search", "fetch_page", "company_research", "stakeholder_context"}


def _events(trace: Path) -> list[dict]:
    out = []
    for line in Path(trace).read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


def _canonical(args) -> str:
    try:
        return json.dumps(json.loads(args) if isinstance(args, str) else args, sort_keys=True)
    except (TypeError, json.JSONDecodeError):
        return str(args)


def check_trajectory(trace: Path, max_research_steps: int, search_disabled: bool = False) -> dict:
    if not trace or not Path(trace).is_file():
        return {}
    events = _events(trace)
    tools = [e for e in events if e.get("kind") == "tool"]
    stages = [e.get("step") for e in events if e.get("kind") == "stage"]

    options_at = next((i for i, e in enumerate(events) if e.get("kind") == "stage"
                       and e.get("step") == "generate_options"), len(events))
    searched = any(e.get("kind") == "tool" and e.get("tool") in SEARCH_TOOLS for e in events[:options_at])

    seen, repeated = set(), False
    for e in tools:
        sig = (e.get("tool"), _canonical(e.get("args")))
        repeated |= sig in seen
        seen.add(sig)

    research_steps = sum(1 for e in events if e.get("kind") == "llm" and e.get("step") == "research")
    positions = [ORDER.index(s) for s in stages if s in ORDER]

    t = {"searched_before_options": None if search_disabled else searched,
         "no_repeated_calls": not repeated,
         "research_steps_ok": research_steps <= max_research_steps,
         "stage_order_ok": positions == sorted(positions)}
    t["path_ok"] = all(v is not False for v in t.values())
    t.update(research_steps=research_steps, tool_calls=len(tools))
    return t
