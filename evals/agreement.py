"""Check the quality judge against a human: make a labelling sheet, fill it in by hand, measure agreement.

    uv run python -m evals.agreement sheet evals/results/<baseline>.json   # writes evals/labels/sheet.csv
    (fill in the your_score column, 1-5, using the rubric in evals/judge.py; leave a row blank to skip it)
    uv run python -m evals.agreement score evals/labels/sheet.csv

The sheet hides nothing from you except the judge's score, which sits in the last column: cover it, or sort
by item, so it doesn't anchor your own score.
"""
from __future__ import annotations

import csv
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


def read_pairs(sheet: Path) -> list[tuple[int, int]]:
    pairs = []
    with open(sheet, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            h, j = (row.get("your_score") or "").strip(), (row.get("judge_score") or "").strip()
            if h.isdigit() and j.isdigit():
                pairs.append((int(h), int(j)))
    return pairs


def make_sheet(results: Path, out: Path, n_cases: int = 18, seed: int = 7) -> Path:
    """One row per option plus one per proposal, for n_cases cases picked at random (first run only)."""
    data = json.loads(Path(results).read_text(encoding="utf-8"))
    rows = [r for r in data["cases"] if r.get("repeat", 1) == 1 and r.get("option_scores")]
    random.Random(seed).shuffle(rows)
    items = []
    for r in rows[:n_cases]:
        for o in r.get("options_detail", []):
            if o["id"] in r["option_scores"]:
                text = f"{o['title']}. {o['summary']} Trade-offs: {'; '.join(o['tradeoffs'])}. " \
                       f"Based on: {', '.join(o['based_on'])}"
                items.append([r["case"], f"option {o['id']}", text, r["option_scores"][o["id"]]])
        if r.get("proposal_text") and r.get("proposal_score"):
            items.append([r["case"], "proposal", r["proposal_text"], r["proposal_score"]])
    out.parent.mkdir(parents=True, exist_ok=True)
    with open(out, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["item", "case", "what", "text", "your_score", "judge_score"])
        for i, (case, what, text, score) in enumerate(items, 1):
            w.writerow([i, case, what, text, "", score])
    return out


def main(argv: list[str]) -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    if len(argv) == 2 and argv[0] == "sheet":
        print(make_sheet(Path(argv[1]), Path("evals/labels/sheet.csv")))
        return 0
    if len(argv) == 2 and argv[0] == "score":
        print(json.dumps(agreement(read_pairs(Path(argv[1]))), indent=2))
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
