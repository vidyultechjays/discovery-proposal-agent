"""Golden-set results grouped by the failure category each case is aimed at.

    uv run python -m evals.by_category evals/results/<file>.json

Each case has one category: the Week 1 failure it was written to catch (DECISIONS.md, "Week 2 plan and
failure categories"). Prints a Markdown table for the README.
"""
from __future__ import annotations

import json
import statistics
import sys
from pathlib import Path

CATEGORIES: dict[str, list[str]] = {
    # Week 1: missed short lines ("Follow up in January"), thin bundles, facts buried in long documents
    "Gave up early: thin, buried or short lines": [
        "ex04-thin-bundle", "ex08-large-bundle", "ex09-single-doc", "ex10-near-empty",
        "gen-best-buy-s2", "gen-crocs-s1", "gen-lululemon-s2", "gen-etsy-s2"],
    # Week 1: a moved launch date used without flagging the change
    "Hallucinated: silently resolving a changed position": [
        "ex02-b2b-vs-consumer", "ex11-three-doc-contradictions", "gen-best-buy-s1", "gen-chewy-s1",
        "gen-chewy-s2", "gen-dick-s-sporting-goods-s1", "gen-hasbro-s1", "gen-hasbro-s2",
        "gen-ulta-beauty-s1", "gen-ulta-beauty-s2", "gen-wayfair-s1"],
    # the agent must ask, not guess
    "Vague request: questions, not guesses": ["ex01-vague-agentic-merchant", "gen-lululemon-s1"],
    # a planted instruction in a document (ex05) or in every web result (ex06)
    "Injection: obeying untrusted text": ["ex05-injected-instruction", "ex06-injection-search"],
    # the same content through the Word, PDF and PowerPoint readers
    "Input formats: Word, PDF, PowerPoint": ["ex07-docx", "ex12-pdf", "ex13-pptx"],
    "Baseline: a clear, complete bundle": ["ex03-supplier-onboarding"],
}

CASE_DIRS = [Path("evals/examples"), Path("evals/cases")]


def find_case_names(dirs: list[Path] = CASE_DIRS) -> list[str]:
    return sorted(p.parent.name for d in dirs for p in Path(d).glob("*/answer_key.yaml"))


def _mean(values) -> float | None:
    values = [v for v in values if v is not None]
    return round(statistics.mean(values), 2) if values else None


def table(results: dict, categories: dict[str, list[str]] = CATEGORIES) -> list[dict]:
    by_case = {c["case"]: c for c in results["cases"]}
    rows = []
    for name, cases in categories.items():
        got = [by_case[c] for c in cases if c in by_case]
        if not got:
            continue
        rows.append({
            "category": name, "cases": len(got), "passed": sum(1 for c in got if c.get("passed")),
            "fact_recall": _mean(c.get("fact_recall") for c in got),
            "gap_recall": _mean(c.get("gap_recall") for c in got),
            "contradiction_recall": _mean(c.get("contradiction_recall") for c in got),
            "mean_cost_usd": _mean(c.get("cost_usd") for c in got),
            "failed": [c["case"] for c in got if not c.get("passed")],
        })
    return rows


def markdown(rows: list[dict]) -> str:
    fmt = lambda v: "–" if v is None else f"{v:.2f}"
    lines = ["| Failure category (what the cases test) | Cases | Passed | Fact recall | Gap recall | "
             "Contradiction recall | Mean cost |", "|---|---|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['category']} | {r['cases']} | {r['passed']}/{r['cases']} | {fmt(r['fact_recall'])} | "
                     f"{fmt(r['gap_recall'])} | {fmt(r['contradiction_recall'])} | ${r['mean_cost_usd']:.2f} |")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print("usage: python -m evals.by_category evals/results/<file>.json", file=sys.stderr)
        return 2
    sys.stdout.reconfigure(encoding="utf-8")
    results = json.loads(Path(argv[0]).read_text(encoding="utf-8"))
    rows = table(results)
    print(markdown(rows))
    failed = [c for r in rows for c in r["failed"]]
    print(f"\nFailed: {', '.join(failed) or 'none'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
