"""Re-run only the quality judge (current rubric) on the 18 cases in the labelling sheet; writes evals/labels/judge_scores_v2.csv.

    uv run python -m evals.rejudge evals/results/20261217-144718-claude-haiku-haiku-rescored.json [out.csv]

Used after the proposal rubric change (edfb272), so agreement could be measured before and after. Costs about $0.30.
"""
import csv, json, random, sys, time
from pathlib import Path
import yaml
from discovery.config import load_settings
from discovery.llm import LLMClient
from discovery.schemas import Brief
from discovery.trace import Tracer, load_pricing
from evals.judge import judge_quality
from evals.run import DEFAULT_DIRS


def main(argv: list[str]) -> int:
    if len(argv) not in (1, 2):
        print(__doc__, file=sys.stderr)
        return 2
    results = Path(argv[0])
    out = Path(argv[1]) if len(argv) == 2 else Path("evals/labels/judge_scores_v2.csv")
    data = json.loads(results.read_text(encoding="utf-8"))
    rows = [r for r in data["cases"] if r.get("repeat", 1) == 1 and r.get("option_scores")]
    random.Random(7).shuffle(rows)  # the same 18 cases, in the same order, as evals.agreement.make_sheet
    st = load_settings()
    judge = LLMClient(st, Tracer(Path(st.runs_dir) / f"eval-{time.strftime('%Y%m%d-%H%M%S')}-rejudge", load_pricing()))
    items = []
    for r in rows[:18]:
        key = next(yaml.safe_load((d / r["case"] / "answer_key.yaml").read_text(encoding="utf-8"))
                   for d in DEFAULT_DIRS if (d / r["case"] / "answer_key.yaml").exists())
        brief = Brief.model_validate_json((Path(st.runs_dir) / r["run_id"] / "brief.json").read_text(encoding="utf-8"))
        q = judge_quality(brief, key, judge, st.judge_model)
        for o in r.get("options_detail", []):
            if o["id"] in r["option_scores"]:
                items.append((q["option_scores"].get(o["id"], ""), q["option_reasons"].get(o["id"], "")))
        if r.get("proposal_text") and r.get("proposal_score"):
            items.append((q.get("proposal_score") or "", ""))
        print(r["case"], q["option_scores"], q.get("proposal_score"), flush=True)
    with open(out, "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator="\n"); w.writerow(["item", "judge_score", "judge_reason"])
        for i, (s, why) in enumerate(items, 1):
            w.writerow([i, s, why])
    print(out, len(items))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
