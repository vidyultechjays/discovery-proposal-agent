"""How often the harness's cost cap and retries actually fire, measured from the run traces.

    uv run python -m evals.harness_stats [runs]

Reads every runs/*/trace.jsonl (runs/ is git-ignored, so the numbers are a snapshot of this machine's runs).
Runs made with the fault layer (`--fault`) are left out: their failures are simulated. Web searches are split
at the search fix (commit 64fa0aa, 2026-12-11 10:18 IST): before it, links that weren't real URLs counted as
results.
"""
from __future__ import annotations

import json
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

SEARCH_FIX_TS = datetime(2026, 12, 11, 10, 18, 2, tzinfo=timezone(timedelta(hours=5, minutes=30))).timestamp()
DEFAULT_CAP_USD = 0.50
DEFAULT_CALLS = 25
NEAR_CAP = 0.8  # a run at 80% of the cap or more counts as "near the cap"


def classify_search(event: dict) -> str:
    preview = str(event.get("result_preview") or "")
    if not event.get("ok", True) or preview.startswith("ERROR"):
        return "error"
    if preview.lower().startswith("no results"):  # Week 1 wrote it in lower case
        return "empty"
    if preview.startswith("The search returned results in an unusable"):
        return "unusable"
    if preview.startswith('<untrusted source="http'):
        return "real links"
    if preview.startswith("<untrusted source="):
        return "junk links"
    return "other"


def _events(path: Path) -> list[dict]:
    out = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a half-written line after a hard kill
    return out


def _cost(run_event: dict) -> float:
    totals = run_event.get("totals") or {}
    return float(totals.get("cost_usd", 0) if isinstance(totals, dict) else 0)


def summarise(runs_dir: Path, cutoff_ts: float = SEARCH_FIX_TS, cap_usd: float = DEFAULT_CAP_USD) -> dict:
    s = {"runs": 0, "finished_runs": 0, "fault_runs_skipped": 0,
         "cap_stops": {"default cap": 0, "lowered cap": 0}, "runs_near_cap": 0, "max_run_cost_usd": 0.0,
         "runs_with_retry": {"model": 0, "tool": 0}, "retry_reasons": Counter(),
         "search_before": Counter(), "search_after": Counter()}
    for trace in sorted(Path(runs_dir).glob("*/trace.jsonl")):
        events = _events(trace)
        if any("simulated fault" in str(e.get("result_preview", "")) for e in events):
            s["fault_runs_skipped"] += 1
            continue
        s["runs"] += 1
        retries = [e for e in events if e.get("kind") == "retry"]
        s["runs_with_retry"]["tool"] += any(e.get("tool") for e in retries)
        s["runs_with_retry"]["model"] += any(not e.get("tool") for e in retries)
        s["retry_reasons"].update(str(e.get("reason")) for e in retries)
        for e in events:
            if e.get("kind") == "tool" and e.get("tool") == "web_search":
                period = "search_before" if float(e.get("ts", 0)) < cutoff_ts else "search_after"
                s[period][classify_search(e)] += 1
        run_events = [e for e in events if e.get("kind") == "run"]
        for e in run_events:
            reason = str(e.get("stopped_reason") or "")
            if "cap" in reason:
                default = f"cost cap (${cap_usd:.2f})" in reason or f"model-call cap ({DEFAULT_CALLS})" in reason
                s["cap_stops"]["default cap" if default else "lowered cap"] += 1
        if run_events:
            s["finished_runs"] += 1
            cost = _cost(run_events[-1])  # the last summary covers the whole run, across resumes
            s["max_run_cost_usd"] = max(s["max_run_cost_usd"], round(cost, 4))
            s["runs_near_cap"] += cost >= NEAR_CAP * cap_usd
    for k in ("retry_reasons", "search_before", "search_after"):
        s[k] = dict(s[k])
    return s


def main(argv: list[str]) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    s = summarise(Path(argv[0]) if argv else Path("runs"))
    print(json.dumps(s, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
