"""Re-score saved eval results with checks added after they ran, without re-running the agent.

    uv run python -m evals.rescore evals/results/<results>.json   # writes <results>-rescored.json

Reads each run's saved brief (runs/<run_id>/brief.json), adds the research check (evals/scoring.py), and
recomputes pass/fail, the dimensions and the summary. Everything else, judge scores included, is kept as is.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import yaml

from discovery.schemas import Brief
from evals.judge import dimensions
from evals.run import DEFAULT_DIRS, summarize
from evals.scoring import research_fields


def _expect(case: str, case_dirs) -> dict:
    for d in case_dirs:
        key = Path(d) / case / "answer_key.yaml"
        if key.exists():
            return (yaml.safe_load(key.read_text(encoding="utf-8")) or {}).get("expect") or {}
    return {}


def rescore(results: Path, runs_dir: Path = Path("runs"), case_dirs=DEFAULT_DIRS) -> Path:
    results = Path(results)
    data = json.loads(results.read_text(encoding="utf-8"))
    for row in data["cases"]:
        if "error" in row or "refused" in row or not row.get("run_id"):
            continue
        brief = Brief.model_validate_json((Path(runs_dir) / row["run_id"] / "brief.json").read_text(encoding="utf-8"))
        row.update(research_fields(brief))
        if not _expect(row.get("case", ""), case_dirs).get("research_optional"):
            row.setdefault("checks", {})["research_ok"] = row["research_ok"]
        row["passed"] = all(row["checks"].values())
        row["dimensions"] = dimensions(row)
    data["summary"] = summarize(data["cases"])
    data["rescored"] = "research check added"
    out = results.with_name(results.stem + "-rescored.json")
    out.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return out


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    if len(sys.argv) != 2:
        print(__doc__, file=sys.stderr)
        raise SystemExit(2)
    print(rescore(Path(sys.argv[1])))
