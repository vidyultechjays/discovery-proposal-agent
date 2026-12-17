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
    add = sub.add_parser("add", help="add a later meeting's documents (a folder with docs/) to a finished run")
    add.add_argument("run_id")
    add.add_argument("folder", type=Path)
    for p in (run, res, add):
        p.add_argument("--auto-approve", action="store_true",
                       help="approve the options without asking (for automated runs; the report says so)")
    rv = sub.add_parser("review", help="approve, drop or reject the options of a run that is awaiting review")
    rv.add_argument("run_id")
    act = rv.add_mutually_exclusive_group()
    act.add_argument("--approve", action="store_true")
    act.add_argument("--drop", nargs="+", metavar="ID", help="option ids to drop, e.g. O2 O3")
    act.add_argument("--reject", metavar="FEEDBACK", help="reject the options and say what should change")
    rv.add_argument("--recommend", metavar="ID", help="the option to recommend in the proposal")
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
    ev.add_argument("--split", choices=["all", "dev", "held-out"], default="all",
                    help="dev: the cases we tune on; held-out: run once at the end (evals/split.py)")
    ev.add_argument("--repeat", type=int, default=1, help="run every case N times to see the variance")
    ev.add_argument("--weaken", action="store_true",
                    help="weakened agent (no web research tools): a check that the evals can fail")
    ev.add_argument("--label", default="", help="a word added to the results file name, e.g. baseline")
    args = parser.parse_args(argv)
    if args.command == "gen":
        return _gen(args)
    if args.command == "eval":
        return _eval(args)
    if args.command == "harness-check":
        return _harness_check()

    from discovery import pipeline as P  # keep `--help` fast
    from discovery.review import prompt_review
    settings = load_settings()
    if getattr(args, "fault", None):
        settings = settings.model_copy(update={"fault": args.fault})
    auto = getattr(args, "auto_approve", False)
    continued = args.command in ("resume", "review", "add")  # carries on a run started by an earlier command
    try:
        if args.command == "resume":
            result = P.resume_engagement(args.run_id, settings, auto_approve=auto, max_cost=args.max_cost,
                                         max_calls=args.max_calls)
        elif args.command == "add":
            result = P.add_meeting(args.run_id, args.folder, settings, auto_approve=auto)
        elif args.command == "review":
            decision = _flag_decision(args)
            result = P.resume_engagement(args.run_id, settings, require_awaiting=True,
                                         decision=decision.model_dump() if decision else None)
        else:
            result = P.run_engagement(args.bundle_dir, settings, auto_approve=auto)
        while result.awaiting_review:  # ask in the terminal; with nobody there, save and say how to carry on
            d = prompt_review(result.brief.options, len(result.brief.known), len(result.brief.unknown)) \
                if sys.stdin.isatty() else None
            if d is None:
                print(f"awaiting review: python -m discovery review {result.run_id}")
                return 4
            result = P.resume_engagement(result.run_id, settings, decision=d.model_dump())
            continued = True
    except (ModelUnavailable, BundleError, P.RunNotFound, P.NotAwaitingReview, ValueError) as e:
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
          f"latency={result.latency_ms / 1000:.1f}s"
          + ("  (steps and latency: this command; tokens and cost: the whole run)" if continued else ""))
    _print_by_step(result.trace_path)
    if result.stopped_reason:
        print(f"{result.stopped_reason}. Carry on with a higher cap: "
              f"python -m discovery resume {result.run_id} --max-cost <US$>")
        return 3
    return 0


def _flag_decision(args):
    """A review decision from command-line flags, or None to ask in the terminal."""
    from discovery.review import ReviewDecision
    if args.reject is not None:
        return ReviewDecision(action="reject", feedback=args.reject)
    if args.drop:
        return ReviewDecision(action="drop", drop=args.drop, recommended=args.recommend)
    if args.approve or args.recommend:
        return ReviewDecision(action="approve", recommended=args.recommend)
    return None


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

    import evals.run as R

    settings = load_settings()
    if args.model:
        settings = settings.model_copy(update={"model": args.model})
    if args.weaken:
        settings = R.weakened(settings)
    if args.repeat < 1:
        print("error: --repeat must be 1 or more", file=sys.stderr)
        return 2
    try:
        out = R.run_eval(args.cases or R.DEFAULT_DIRS, settings, results_dir=args.results, split=args.split,
                         repeat=args.repeat, label=args.label or ("weakened" if args.weaken else ""))
    except ModelUnavailable as e:
        print(f"error: {e}", file=sys.stderr)
        if getattr(e, "partial_results", None):
            print(f"partial results saved: {e.partial_results}", file=sys.stderr)
        return 2
    data = json.loads(out.read_text(encoding="utf-8"))
    print(R.format_table(data))
    print(out)
    s = data["summary"]
    return 0 if s["passed"] == s["cases"] else 1  # non-zero when any case fails, so scripts and CI can gate on it
