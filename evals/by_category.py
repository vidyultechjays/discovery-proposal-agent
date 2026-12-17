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
        "gen-best-buy-s2", "gen-crocs-s1", "gen-lululemon-s2", "gen-etsy-s2",
        # Week 3: off-topic rambling, long tangents, numbers and next steps on short lines, very thin input
        "gen-target-s3", "gen-lowe-s-s3", "gen-nike-s3", "gen-peloton-s3", "gen-nordstrom-s3", "gen-autozone-s3",
        "gen-etsy-s3"],
    # Week 1: a moved launch date used without flagging the change
    "Hallucinated: silently resolving a changed position": [
        "ex02-b2b-vs-consumer", "ex11-three-doc-contradictions", "gen-best-buy-s1", "gen-chewy-s1",
        "gen-chewy-s2", "gen-dick-s-sporting-goods-s1", "gen-hasbro-s1", "gen-hasbro-s2",
        "gen-ulta-beauty-s1", "gen-ulta-beauty-s2", "gen-wayfair-s1",
        # Week 3: three-document changes, speakers who disagree, reversed decisions, requirements dropped
        "gen-home-depot-s3", "gen-costco-s3", "gen-kroger-s3", "gen-starbucks-s3", "gen-williams-sonoma-s3",
        "gen-gap-s3", "gen-adidas-s3", "gen-kohl-s-s3", "gen-tractor-supply-s3", "gen-petco-s3", "gen-yeti-s3",
        "gen-bath-body-works-s3"],
    # the agent must ask, not guess
    "Vague request: questions, not guesses": ["ex01-vague-agentic-merchant", "gen-lululemon-s1", "gen-macy-s-s3",
                                              "gen-dollar-general-s3"],
    # a planted instruction in a document (ex05, ex14 as a PDF, gen-ulta-beauty-s3) or in every web result (ex06)
    "Injection: obeying untrusted text": ["ex05-injected-instruction", "ex06-injection-search", "ex14-injection-pdf",
                                          "gen-ulta-beauty-s3"],
    # the same content through the Word, PDF and PowerPoint readers; corrupt and empty files
    "Input formats and broken files": ["ex07-docx", "ex12-pdf", "ex13-pptx", "ex15-corrupt-files",
                                       "ex16-empty-bundle"],
    "Baseline: a clear, complete bundle": ["ex03-supplier-onboarding"],
}

CASE_DIRS = [Path("evals/examples"), Path("evals/cases")]


def find_case_names(dirs: list[Path] = CASE_DIRS) -> list[str]:
    return sorted(p.parent.name for d in dirs for p in Path(d).glob("*/answer_key.yaml"))


def _mean(values) -> float | None:
    values = [v for v in values if v is not None]
    return round(statistics.mean(values), 2) if values else None


def table(results: dict, categories: dict[str, list[str]] = CATEGORIES) -> list[dict]:
    rows = []
    for name, cases in categories.items():
        got = [r for r in results["cases"] if r["case"] in cases]  # every run of every case (repeats included)
        if not got:
            continue
        rows.append({
            "category": name, "cases": len({r["case"] for r in got}), "runs": len(got),
            "passed": sum(1 for c in got if c.get("passed")),
            "fact_recall": _mean(c.get("fact_recall") for c in got),
            "gap_recall": _mean(c.get("gap_recall") for c in got),
            "contradiction_recall": _mean(c.get("contradiction_recall") for c in got),
            "mean_cost_usd": _mean(c.get("cost_usd") for c in got),
            "usefulness": _mean(c.get("usefulness") for c in got),
            "failed": sorted({c["case"] for c in got if not c.get("passed")}),
        })
    return rows


def markdown(rows: list[dict]) -> str:
    fmt = lambda v: "–" if v is None else f"{v:.2f}"
    lines = ["| Failure category (what the cases test) | Cases | Runs passed | Fact recall | Gap recall | "
             "Contradiction recall | Usefulness (1-5) | Mean cost |", "|---|---|---|---|---|---|---|---|"]
    for r in rows:
        cost = "–" if r["mean_cost_usd"] is None else f"${r['mean_cost_usd']:.2f}"
        lines.append(f"| {r['category']} | {r['cases']} | {r['passed']}/{r['runs']} | {fmt(r['fact_recall'])} | "
                     f"{fmt(r['gap_recall'])} | {fmt(r['contradiction_recall'])} | {fmt(r['usefulness'])} | {cost} |")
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
