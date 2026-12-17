"""Check the quality judge against a human: make a blind labelling sheet, fill it in by hand, measure agreement.

    uv run python -m evals.agreement sheet evals/results/<results>.json   # writes evals/labels/
    open evals/labels/labelling.html, read each case, and put your 1-5 score in the your_score column of
    evals/labels/sheet.csv (leave a row blank to skip it)
    uv run python -m evals.agreement score evals/labels

The judge's scores go to a separate file, judge_scores.csv, so they can't anchor yours. Don't open it until
you're done.
"""
from __future__ import annotations

import csv
from html import escape as esc
import json
import random
import sys
from pathlib import Path

GOOD = 4  # a score of 4 or 5 counts as "good" for the good/bad agreement


def agreement(pairs: list[tuple[int, int]]) -> dict:
    """pairs = (human score, judge score). Exact and within-one agreement on the 1-5 scale, plus good/bad
    agreement and Cohen's kappa on good/bad (agreement corrected for chance)."""
    n = len(pairs)
    if not n:
        return {"items": 0}
    exact = sum(h == j for h, j in pairs) / n
    within = sum(abs(h - j) <= 1 for h, j in pairs) / n
    hb = [h >= GOOD for h, _ in pairs]
    jb = [j >= GOOD for _, j in pairs]
    po = sum(a == b for a, b in zip(hb, jb)) / n
    ph, pj = sum(hb) / n, sum(jb) / n
    pe = ph * pj + (1 - ph) * (1 - pj)
    kappa = (po - pe) / (1 - pe) if pe < 1 else 1.0
    return {"items": n, "exact": round(exact, 3), "within_one": round(within, 3),
            "good_bad_agreement": round(po, 3), "cohen_kappa": round(kappa, 3)}


def read_pairs(sheet: Path, judge_file: Path) -> list[tuple[int, int]]:
    """(your score, judge score) for every item you scored, matched by item number."""
    with open(judge_file, encoding="utf-8", newline="") as f:
        judge = {r["item"]: (r.get("judge_score") or "").strip() for r in csv.DictReader(f)}
    pairs = []
    with open(sheet, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            h, j = (row.get("your_score") or "").strip(), judge.get(row.get("item", ""), "")
            if h.isdigit() and j.isdigit():
                pairs.append((int(h), int(j)))
    return pairs


def _brief(runs_dir: Path, run_id: str) -> dict:
    path = Path(runs_dir) / run_id / "brief.json" if run_id else None
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path else {}
    except (OSError, json.JSONDecodeError):
        return {}


def make_sheet(results: Path, out_dir: Path, n_cases: int = 18, seed: int = 7, runs_dir: Path = Path("runs")) -> Path:
    """For n_cases cases picked at random (first run only), one item per option plus one per proposal.
    Writes sheet.csv (blank scores for you), judge_scores.csv (kept apart) and labelling.html (what to read:
    the client's facts and open questions, then each item with its number)."""
    from evals.judge import RUBRIC
    data = json.loads(Path(results).read_text(encoding="utf-8"))
    rows = [r for r in data["cases"] if r.get("repeat", 1) == 1 and r.get("option_scores")]
    random.Random(seed).shuffle(rows)
    items, sections = [], []
    for r in rows[:n_cases]:
        brief = _brief(runs_dir, r.get("run_id", ""))
        known = "".join(f"<li><b>{esc(k.get('id', ''))}</b> {esc(k.get('text', ''))}</li>" for k in brief.get("known", []))
        unknown = "".join(f"<li><b>{esc(u.get('id', ''))}</b> {esc(u.get('text', ''))}</li>"
                          for u in brief.get("unknown", []))
        parts = [f"<h2>{esc(r['case'])}</h2>",
                 f"<details open><summary>What the client's documents say</summary><ul>{known or '<li>(not available)</li>'}</ul></details>",
                 f"<details><summary>Open questions</summary><ul>{unknown or '<li>(none)</li>'}</ul></details>"]
        for o in r.get("options_detail", []):
            if o["id"] in r["option_scores"]:
                items.append((r["case"], f"option {o['id']}", r["option_scores"][o["id"]],
                              r.get("option_reasons", {}).get(o["id"], "")))
                tradeoffs = "".join(f"<li>{esc(t)}</li>" for t in o.get("tradeoffs", []))
                parts.append(f"<div class=item><h3>Item {len(items)}: option {esc(o['id'])}: {esc(o['title'])}</h3>"
                             f"<p>{esc(o['summary'])}</p><p>Trade-offs:</p><ul>{tradeoffs}</ul>"
                             f"<p class=cite>Based on: {esc(', '.join(o.get('based_on', [])))}</p></div>")
        if r.get("proposal_text") and r.get("proposal_score"):
            items.append((r["case"], "proposal", r["proposal_score"], ""))
            parts.append(f"<div class=item><h3>Item {len(items)}: proposal</h3>"
                         f"<pre>{esc(r['proposal_text'])}</pre></div>")
        sections.append("\n".join(parts))
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / "sheet.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["item", "case", "what", "your_score"])
        for i, (case, what, _, _) in enumerate(items, 1):
            w.writerow([i, case, what, ""])
    with open(out_dir / "judge_scores.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["item", "judge_score", "judge_reason"])
        for i, (_, _, score, reason) in enumerate(items, 1):
            w.writerow([i, score, reason])
    page = (f"<!DOCTYPE html><html><head><meta charset=utf-8><title>Labelling: {len(items)} items</title><style>"
            "body{font:15px/1.5 system-ui,sans-serif;max-width:900px;margin:2em auto;padding:0 1em;color:#222}"
            "h2{margin-top:2.5em;border-top:2px solid #ccc;padding-top:1em}.item{background:#f6f6f4;padding:.5em 1em;"
            "margin:1em 0;border-radius:6px}pre{white-space:pre-wrap;font:inherit}.cite{color:#666;font-size:13px}"
            ".rubric{background:#fff8e6;padding:1em;border-radius:6px;white-space:pre-wrap}</style></head><body>"
            f"<h1>Hand labels: {len(items)} items from {len(sections)} cases</h1>"
            "<p>Read each case's facts, then score every item 1-5 in the <code>your_score</code> column of "
            "<code>sheet.csv</code>, matching by item number. Options and proposals use the scales below.</p>"
            f"<div class=rubric>{esc(RUBRIC)}</div>" + "\n".join(sections) + "</body></html>")
    (out_dir / "labelling.html").write_text(page, encoding="utf-8")
    return out_dir


def main(argv: list[str]) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    if len(argv) == 2 and argv[0] == "sheet":
        print(make_sheet(Path(argv[1]), Path("evals/labels")))
        return 0
    if len(argv) == 2 and argv[0] == "score":
        d = Path(argv[1])
        print(json.dumps(agreement(read_pairs(d / "sheet.csv", d / "judge_scores.csv")), indent=2))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
