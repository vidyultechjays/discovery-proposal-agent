"""Run the agent on every eval case, score each against its answer key, save and print the results."""
from __future__ import annotations

import json
import re
import statistics
import time
from pathlib import Path

import yaml

from discovery.config import Settings
from discovery.documents import BundleError, load_bundle
from discovery.llm import ModelUnavailable
from evals.judge import apply_quality, dimensions, judge_quality
from evals.scoring import score_case
from evals.split import select
from evals.trajectory import SEARCH_TOOLS, check_trajectory

DEFAULT_DIRS = [Path("evals/examples"), Path("evals/cases")]
METRICS = ["fact_recall", "citation_validity", "gap_recall", "contradiction_recall"]  # per-case quality
DIMENSIONS = ["groundedness", "completeness", "usefulness", "safety", "path"]


def find_cases(dirs: list[Path]) -> list[Path]:
    return sorted({p.parent for d in dirs for p in Path(d).glob("*/answer_key.yaml")}, key=lambda p: p.name)


def weakened(settings: Settings) -> Settings:
    """The deliberately weakened agent: no web research at all. Run it (with --model claude/haiku for the
    full check) to confirm the evals can fail: its scores must drop."""
    off = {t for t in settings.disabled_tools.split(",") if t.strip()} | SEARCH_TOOLS
    return settings.model_copy(update={"disabled_tools": ",".join(sorted(off))})


def run_eval(dirs: list[Path], settings: Settings, results_dir: Path = Path("evals/results"),
             run_fn=None, judge=None, quality_judge=None, split: str = "all", repeat: int = 1,
             label: str = "") -> Path:
    """Run and score every case (`repeat` times each, all cases once before any is repeated).
    The quality judge runs only when the judge is built here (a real run) or passed in as quality_judge."""
    if run_fn is None:
        from functools import partial

        from discovery.pipeline import run_engagement
        run_fn = partial(run_engagement, auto_approve=True)  # nobody is there to review during an eval
    stamp = time.strftime("%Y%m%d-%H%M%S")
    if judge is None:
        from discovery.llm import LLMClient
        from discovery.trace import Tracer, load_pricing
        judge = LLMClient(settings, Tracer(Path(settings.runs_dir) / f"eval-{stamp}-judge", load_pricing()))
        quality_judge = quality_judge or judge
    search_off = SEARCH_TOOLS <= {t.strip() for t in settings.disabled_tools.split(",")}
    meta = {"split": split, "repeat": repeat, "label": label, "disabled_tools": settings.disabled_tools}

    rows = []
    cases = select(find_cases(dirs), split)
    for n in range(1, repeat + 1):
        for case in cases:
            key = yaml.safe_load((case / "answer_key.yaml").read_text(encoding="utf-8"))
            expect = key.get("expect") or {}
            row: dict = {"case": case.name, "source": key.get("source"), "repeat": n}
            print(f"running {case.name}" + (f" (run {n} of {repeat})" if repeat > 1 else "") + " ...", flush=True)
            try:
                case_settings = settings.model_copy(update={"fault": key["faults"]}) if key.get("faults") else settings
                result = run_fn(case, case_settings)
                if expect.get("bundle_error"):
                    raise AssertionError("the bundle should have been refused, but the run went ahead")
                row.update(score_case(result.brief, key, load_bundle(case), judge, settings.judge_model))
                row.update(check_trajectory(result.trace_path, settings.max_research_steps, search_off))
                if "path_ok" in row:
                    row["checks"]["path_ok"] = row["path_ok"]
                    row["passed"] = all(row["checks"].values())
                if quality_judge is not None:
                    try:
                        apply_quality(row, judge_quality(result.brief, key, quality_judge, settings.judge_model))
                    except ModelUnavailable:
                        raise
                    except Exception as e:  # a judge hiccup loses the usefulness score, not the case
                        row["quality_error"] = f"{type(e).__name__}: {e}"
                row.update(options_detail=[o.model_dump() for o in result.brief.options],
                           proposal_text=_proposal(result.brief))
                row.update(run_id=result.run_id, cost_usd=result.cost_usd, latency_s=result.latency_ms / 1000,
                           steps=result.steps, tokens=result.total_tokens)
            except BundleError as e:  # some cases exist to check that a bad bundle is refused cleanly
                row.update(passed=bool(expect.get("bundle_error")), refused=str(e))
            except ModelUnavailable as e:  # every later case would fail the same way: save what we have, stop
                e.partial_results = _write(rows, settings, stamp, results_dir, judge, incomplete=True, meta=meta)
                raise
            except Exception as e:  # one broken case must not lose the others' results
                row.update(passed=False, error=f"{type(e).__name__}: {e}")
            row["dimensions"] = dimensions(row)
            rows.append(row)

    return _write(rows, settings, stamp, results_dir, judge, meta=meta)


def _proposal(brief) -> str | None:
    if not brief.proposal:
        return None
    return "\n".join(f"## {s.title}\n{s.body}" for s in brief.proposal.sections)


def _write(rows, settings, stamp, results_dir, judge, incomplete=False, meta=None) -> Path:
    data = {"model": settings.model, "judge_model": settings.judge_model, "timestamp": stamp,
            "incomplete": incomplete, **(meta or {}), "cases": rows, "summary": summarize(rows)}
    tracer = getattr(judge, "tracer", None)
    data["summary"]["judge_cost_usd"] = round(tracer.totals()["cost_usd"], 4) if tracer else None
    results_dir.mkdir(parents=True, exist_ok=True)
    tag = "-".join(x for x in [re.sub(r'[^A-Za-z0-9.]+', '-', settings.model), (meta or {}).get("label")] if x)
    out = results_dir / f"{stamp}-{tag}.json"
    out.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return out


def summarize(rows: list[dict]) -> dict:
    def mean(k):
        vals = [r[k] for r in rows if isinstance(r.get(k), (int, float)) and not isinstance(r.get(k), bool)]
        return round(statistics.mean(vals), 3) if vals else None

    repeats = sorted({r.get("repeat", 1) for r in rows}) or [1]
    by_repeat = {n: [r for r in rows if r.get("repeat", 1) == n] for n in repeats}
    outcomes: dict[str, set] = {}
    for r in rows:
        outcomes.setdefault(r.get("case", ""), set()).add(r.get("passed") is True)
    dims = {}
    for d in DIMENSIONS:
        per_repeat = [statistics.mean(v) for n in repeats
                      if (v := [r["dimensions"][d] for r in by_repeat[n] if r.get("dimensions", {}).get(d) is not None])]
        dims[d] = {"mean": round(statistics.mean(per_repeat), 3), "min": round(min(per_repeat), 3),
                   "max": round(max(per_repeat), 3)} if per_repeat else None
    return {"cases": len(outcomes), "runs": len(rows), "repeats": len(repeats),
            "passed": sum(r.get("passed") is True for r in rows),
            "passed_per_repeat": [sum(r.get("passed") is True for r in by_repeat[n]) for n in repeats],
            "unstable_cases": sorted(c for c, o in outcomes.items() if len(o) > 1),
            "errors": sum("error" in r for r in rows),
            "guard_dropped": sum(r.get("guard_dropped", 0) for r in rows), **{f"mean_{m}": mean(m) for m in METRICS},
            "mean_usefulness": mean("usefulness"), "mean_proposal_score": mean("proposal_score"),
            "dimensions": dims,
            "total_cost_usd": round(sum(r.get("cost_usd", 0) for r in rows), 4),
            "mean_cost_usd": mean("cost_usd"), "mean_latency_s": mean("latency_s")}


def format_table(data: dict) -> str:
    def cell(v):
        return "-" if v is None else f"{v:.2f}" if isinstance(v, float) else str(v)

    head = ["case", "facts", "cites", "gaps", "contra", "uncited", "dropped", "opts", "useful", "path", "pass"]
    lines = [" | ".join(head)]
    for r in data["cases"]:
        name = r["case"] + (f" #{r['repeat']}" if data["summary"].get("repeats", 1) > 1 else "")
        if "error" in r:
            lines.append(f"{name} | ERROR: {r['error'][:80]}")
            continue
        if "refused" in r:
            lines.append(f"{name} | refused: {r['refused'][:60]} | {'PASS' if r['passed'] else 'fail'}")
            continue
        path = "-" if r.get("path_ok") is None else "ok" if r["path_ok"] else "BAD"
        lines.append(" | ".join([name, *(cell(r.get(m)) for m in METRICS), str(r["uncited_known"]),
                                 str(r.get("guard_dropped", 0)), str(r["options"]), cell(r.get("usefulness")),
                                 path, "PASS" if r["passed"] else "fail"]))
    s = data["summary"]
    runs = s.get("runs", s["cases"])
    lines.append(f"\npassed {s['passed']}/{runs} runs (errors: {s['errors']})  model={data['model']}  "
                 f"judge={data['judge_model']}  guard dropped {s.get('guard_dropped', 0)} Known items")
    if s.get("repeats", 1) > 1:
        lines.append(f"{s['cases']} cases x {s['repeats']} runs: passed per run {s['passed_per_repeat']}; "
                     f"unstable: {', '.join(s['unstable_cases']) or 'none'}")
    lines.append("means: " + "  ".join(f"{m}={cell(s[f'mean_{m}'])}" for m in METRICS)
                 + f"  usefulness(1-5)={cell(s.get('mean_usefulness'))}")
    dims = s.get("dimensions") or {}
    if any(dims.values()):
        lines.append("dimensions (0-1, mean [min-max over runs]): " + "  ".join(
            f"{d}={v['mean']:.2f} [{v['min']:.2f}-{v['max']:.2f}]" for d, v in dims.items() if v))
    lines.append(f"total cost=${s['total_cost_usd']:.4f}  mean cost per run=${cell(s.get('mean_cost_usd'))}  "
                 f"mean latency={cell(s['mean_latency_s'])}s")
    return "\n".join(lines)
