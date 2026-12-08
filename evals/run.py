"""Run the agent on every eval case, score each against its answer key, save and print the results."""
from __future__ import annotations

import json
import re
import statistics
import time
from pathlib import Path

import yaml

from discovery.config import Settings
from discovery.documents import load_bundle
from discovery.llm import ModelUnavailable
from evals.scoring import score_case

DEFAULT_DIRS = [Path("evals/examples"), Path("evals/cases")]
METRICS = ["fact_recall", "citation_validity", "gap_recall", "contradiction_recall"]  # per-case quality


def find_cases(dirs: list[Path]) -> list[Path]:
    return sorted({p.parent for d in dirs for p in Path(d).glob("*/answer_key.yaml")}, key=lambda p: p.name)


def run_eval(dirs: list[Path], settings: Settings, results_dir: Path = Path("evals/results"),
             run_fn=None, judge=None) -> Path:
    if run_fn is None:
        from functools import partial

        from discovery.pipeline import run_engagement
        run_fn = partial(run_engagement, auto_approve=True)  # nobody is there to review during an eval
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if judge is None:
        from discovery.llm import LLMClient
        from discovery.trace import Tracer, load_pricing
        judge = LLMClient(settings, Tracer(Path(settings.runs_dir) / f"eval-{stamp}-judge", load_pricing()))

    rows = []
    for case in find_cases(dirs):
        key = yaml.safe_load((case / "answer_key.yaml").read_text(encoding="utf-8"))
        row: dict = {"case": case.name, "source": key.get("source")}
        print(f"running {case.name} ...", flush=True)
        try:
            case_settings = settings.model_copy(update={"fault": key["faults"]}) if key.get("faults") else settings
            result = run_fn(case, case_settings)
            row.update(score_case(result.brief, key, load_bundle(case), judge, settings.judge_model))
            row.update(run_id=result.run_id, cost_usd=result.cost_usd, latency_s=result.latency_ms / 1000,
                       steps=result.steps, tokens=result.total_tokens)
        except ModelUnavailable as e:  # every later case would fail the same way: save what we have, stop
            e.partial_results = _write(rows, settings, stamp, results_dir, judge, incomplete=True)
            raise
        except Exception as e:  # one broken case must not lose the others' results
            row.update(passed=False, error=f"{type(e).__name__}: {e}")
        rows.append(row)

    return _write(rows, settings, stamp, results_dir, judge)


def _write(rows, settings, stamp, results_dir, judge, incomplete=False) -> Path:
    data = {"model": settings.model, "judge_model": settings.judge_model, "timestamp": stamp,
            "incomplete": incomplete, "cases": rows, "summary": summarize(rows)}
    tracer = getattr(judge, "tracer", None)
    data["summary"]["judge_cost_usd"] = round(tracer.totals()["cost_usd"], 4) if tracer else None
    results_dir.mkdir(parents=True, exist_ok=True)
    out = results_dir / f"{stamp}-{re.sub(r'[^A-Za-z0-9.]+', '-', settings.model)}.json"
    out.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return out


def summarize(rows: list[dict]) -> dict:
    def mean(k):
        vals = [r[k] for r in rows if isinstance(r.get(k), (int, float)) and not isinstance(r.get(k), bool)]
        return round(statistics.mean(vals), 3) if vals else None

    return {"cases": len(rows), "passed": sum(r.get("passed") is True for r in rows),
            "errors": sum("error" in r for r in rows),
            "guard_dropped": sum(r.get("guard_dropped", 0) for r in rows), **{f"mean_{m}": mean(m) for m in METRICS},
            "total_cost_usd": round(sum(r.get("cost_usd", 0) for r in rows), 4),
            "mean_cost_usd": mean("cost_usd"), "mean_latency_s": mean("latency_s")}


def format_table(data: dict) -> str:
    def cell(v):
        return "-" if v is None else f"{v:.2f}" if isinstance(v, float) else str(v)

    head = ["case", "facts", "cites", "gaps", "contra", "uncited", "dropped", "opts", "pass"]
    lines = [" | ".join(head)]
    for r in data["cases"]:
        if "error" in r:
            lines.append(f"{r['case']} | ERROR: {r['error'][:80]}")
            continue
        lines.append(" | ".join([r["case"], *(cell(r.get(m)) for m in METRICS), str(r["uncited_known"]),
                                 str(r.get("guard_dropped", 0)),
                                 str(r["options"]), "PASS" if r["passed"] else "fail"]))
    s = data["summary"]
    lines.append(f"\npassed {s['passed']}/{s['cases']} (errors: {s['errors']})  model={data['model']}  "
                 f"judge={data['judge_model']}  guard dropped {s.get('guard_dropped', 0)} Known items")
    lines.append("means: " + "  ".join(f"{m}={cell(s[f'mean_{m}'])}" for m in METRICS))
    lines.append(f"total cost=${s['total_cost_usd']:.4f}  mean cost per run=${cell(s.get('mean_cost_usd'))}  "
                 f"mean latency={cell(s['mean_latency_s'])}s")
    return "\n".join(lines)
