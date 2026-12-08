"""Command line: `python -m discovery run <bundle_dir>`."""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from discovery.config import load_settings
from discovery.documents import BundleError
from discovery.faults import FAULTS
from discovery.llm import ModelError, ModelUnavailable
from discovery.stages import StageError


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles: never crash on a non-ASCII character
        stream.reconfigure(errors="replace")
    parser = argparse.ArgumentParser(prog="python -m discovery")
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="run the agent on a bundle folder (with a docs/ subfolder)")
    run.add_argument("bundle_dir", type=Path)
    run.add_argument("--fault", choices=FAULTS, help="simulate a tool failure (offline; for demos and tests)")
    sub.add_parser("harness-check", help="run every failure scenario offline with a fake model and report")
    res = sub.add_parser("resume", help="carry on a saved run (after a crash, a cap, or a review pause)")
    res.add_argument("run_id")
    res.add_argument("--max-cost", type=float, help="raise the run's cost cap (US$, whole run)")
    res.add_argument("--max-calls", type=int, help="raise the run's model-call cap (whole run)")
    gen = sub.add_parser("gen", help="generate a synthetic eval case (documents + answer key)")
    gen.add_argument("--company", required=True, help="a real public company that is not a Techjays client")
    gen.add_argument("--scenario", required=True)
    gen.add_argument("--seed", type=int, default=1)
    gen.add_argument("--out", type=Path, default=Path("evals/cases"))
    ev = sub.add_parser("eval", help="run the agent on every eval case and score it against the answer keys")
    ev.add_argument("--cases", type=Path, action="append",
                    help="folder of cases (repeatable; default: evals/examples and evals/cases)")
    ev.add_argument("--results", type=Path, default=Path("evals/results"), help="where to write the results JSON")
    ev.add_argument("--model", help="model to evaluate (default: MODEL from .env); the judge stays JUDGE_MODEL")
    args = parser.parse_args(argv)
    if args.command == "gen":
        return _gen(args)
    if args.command == "eval":
        return _eval(args)
    if args.command == "harness-check":
        return _harness_check()

    from discovery.pipeline import RunNotFound, resume_engagement, run_engagement  # keep `--help` fast
    settings = load_settings()
    if getattr(args, "fault", None):
        settings = settings.model_copy(update={"fault": args.fault})
    try:
        if args.command == "resume":
            result = resume_engagement(args.run_id, settings, max_cost=args.max_cost, max_calls=args.max_calls)
        else:
            result = run_engagement(args.bundle_dir, settings)
    except (ModelUnavailable, BundleError, RunNotFound) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except (StageError, ModelError) as e:
        print(f"error: a step failed: {e}", file=sys.stderr)
        return 1
    if result.already_finished:
        print(f"run {result.run_id} already finished: {result.report_path}")
        return 0
    print(result.report_path)
    print(f"steps={result.steps} tokens={result.total_tokens} cost=${result.cost_usd:.4f} "
          f"latency={result.latency_ms / 1000:.1f}s")
    _print_by_step(result.trace_path)
    if result.stopped_reason:
        print(f"{result.stopped_reason}. Carry on with a higher cap: "
              f"python -m discovery resume {result.run_id} --max-cost <US$>")
        return 3
    return 0


def _harness_check() -> int:
    import tempfile

    from discovery.harness_check import format_results, run_all
    with tempfile.TemporaryDirectory(prefix="harness-check-") as work:
        rows = run_all(Path(work))
    print(format_results(rows))
    return 0 if all(ok for _, ok, _ in rows) else 1


def _print_by_step(trace_path: Path) -> None:
    """One line per stage from the run's closing summary event: calls, tokens, cost, time."""
    import json
    summary = None
    for line in Path(trace_path).read_text(encoding="utf-8").splitlines():
        ev = json.loads(line)
        if ev.get("kind") == "run":
            summary = ev
    for step, s in (summary or {}).get("by_step", {}).items():
        print(f"  {step:<17} llm={s['llm_calls']} tools={s['tool_calls']} tokens={s['tokens_in'] + s['tokens_out']} "
              f"cost=${s['cost_usd']:.4f} time={s['latency_ms'] / 1000:.1f}s")


def _gen(args) -> int:
    import time

    from discovery.llm import LLMClient
    from discovery.trace import Tracer, load_pricing
    from evals.generate import GenerationError, make_bundle

    settings = load_settings()
    tracer = Tracer(Path(settings.runs_dir) / f"gen-{time.strftime('%Y%m%d-%H%M%S')}", load_pricing())
    try:
        case = make_bundle(args.company, args.scenario, args.seed, LLMClient(settings, tracer), args.out)
    except ModelUnavailable as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except GenerationError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    t = tracer.totals()
    print(case)
    print(f"tokens={t['tokens_in'] + t['tokens_out']} cost=${t['cost_usd']:.4f}")
    return 0


def _eval(args) -> int:
    import json

    from evals.run import DEFAULT_DIRS, format_table, run_eval

    settings = load_settings()
    if args.model:
        settings = settings.model_copy(update={"model": args.model})
    try:
        out = run_eval(args.cases or DEFAULT_DIRS, settings, results_dir=args.results)
    except ModelUnavailable as e:
        print(f"error: {e}", file=sys.stderr)
        if getattr(e, "partial_results", None):
            print(f"partial results saved: {e.partial_results}", file=sys.stderr)
        return 2
    data = json.loads(out.read_text(encoding="utf-8"))
    print(format_table(data))
    print(out)
    s = data["summary"]
    return 0 if s["passed"] == s["cases"] else 1  # non-zero when any case fails, so scripts and CI can gate on it
