import json
import sys
from pathlib import Path

import pytest

from discovery import tools as T
from discovery.cli import main
from discovery.config import Settings
from discovery.llm import ChatResult, FakeLLM
from discovery.harness_check import PROPOSAL
from discovery.pipeline import resume_engagement, run_engagement
from discovery.review import ReviewDecision, apply_decision, prompt_review
from discovery.schemas import Option

FIXTURE = Path(__file__).parent / "fixtures" / "bundle_basic"


def j(obj):
    return ChatResult(content=json.dumps(obj))


KNOWN = j({"known": [{"id": "K1", "kind": "fact", "text": "Storefront is Shopify Plus",
                      "citations": [{"doc_id": "01-notes", "line": 5, "quote": "runs on Shopify Plus"}]}]})
UNKNOWN = j({"unknown": [{"id": "U1", "kind": "gap", "text": "Meaning of agentic merchant?"}]})
TOOL = ChatResult(tool_calls=[{"id": "c1", "name": "list_documents", "arguments": "{}"}])
FINDINGS = j({"findings": [{"text": "Agentic checkout exists", "url": "https://x.example/a"}]})


def options(*titles):
    return j({"options": [{"id": f"O{i}", "title": t, "summary": "s", "tradeoffs": ["t"], "based_on": ["K1"]}
                          for i, t in enumerate(titles, 1)]})


OPTIONS = options("Ops agent", "Agent-ready catalog", "Shopper agent")


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "_search_ddgs", lambda query, max_results: [])
    return Settings(runs_dir=tmp_path / "runs", max_research_steps=4, retry_base_delay=0)


def start(settings, *extra):
    return run_engagement(FIXTURE, settings, llm=FakeLLM([KNOWN, UNKNOWN, TOOL, FINDINGS, OPTIONS, *extra]))


def test_auto_approve_no_pause(settings):
    r = run_engagement(FIXTURE, settings, llm=FakeLLM([KNOWN, UNKNOWN, TOOL, FINDINGS, OPTIONS, PROPOSAL]),
                       auto_approve=True)
    assert r.review == "auto-approved (no reviewer)" and not r.awaiting_review
    assert "**Review:** auto-approved (no reviewer)" in r.report_path.read_text(encoding="utf-8")


def test_pause_then_drop(settings):
    r = start(settings)
    assert r.awaiting_review and not r.report_path.exists() and len(r.brief.options) == 3
    done = resume_engagement(r.run_id, settings, llm=FakeLLM([PROPOSAL]),
                             decision=ReviewDecision(action="drop", drop=["O2"], recommended="O1").model_dump())
    assert [o.id for o in done.brief.options] == ["O1", "O3"] and not done.awaiting_review
    report = done.report_path.read_text(encoding="utf-8")
    assert "**Review:** approved (dropped O2) · recommended O1" in report
    events = [json.loads(x) for x in done.trace_path.read_text(encoding="utf-8").splitlines()]
    assert any(e["kind"] == "review" and e["action"] == "drop" for e in events)


def test_reject_feedback_regenerates(settings):
    r = start(settings)
    llm = FakeLLM([options("Cheaper A", "Cheaper B")])
    again = resume_engagement(r.run_id, settings, llm=llm,
                              decision=ReviewDecision(action="reject", feedback="make them cheaper").model_dump())
    assert again.awaiting_review and [o.title for o in again.brief.options] == ["Cheaper A", "Cheaper B"]
    assert "make them cheaper" in llm.calls[0]["messages"][-1]["content"]


def test_two_rejects_end_rejected(settings):
    r = start(settings)
    rej = ReviewDecision(action="reject", feedback="no").model_dump()
    r = resume_engagement(r.run_id, settings, llm=FakeLLM([options("B1", "B2")]), decision=rej)
    done = resume_engagement(r.run_id, settings, llm=FakeLLM([]), decision=rej)
    assert done.review == "rejected" and done.report_path.exists()


def test_apply_decision_rules():
    opts = [Option(id=f"O{i}", title="t", summary="s", tradeoffs=[], based_on=[]) for i in (1, 2)]
    assert [o.id for o in apply_decision(opts, ReviewDecision(action="drop", drop=["O1"]))] == ["O2"]
    with pytest.raises(ValueError):
        apply_decision(opts, ReviewDecision(action="drop", drop=["O1", "O2"]))
    with pytest.raises(ValueError):
        apply_decision(opts, ReviewDecision(action="drop", drop=["O9"]))
    with pytest.raises(ValueError):
        apply_decision(opts, ReviewDecision(action="approve", recommended="O9"))


def test_prompt_eof_returns_none():
    def eof(_=""):
        raise EOFError
    opts = [Option(id="O1", title="t", summary="s", tradeoffs=[], based_on=[])]
    assert prompt_review(opts, 1, 1, input_fn=eof, print_fn=lambda *a: None) is None


def test_prompt_drop_and_recommend():
    answers = iter(["d", "O2", "O1"])
    opts = [Option(id=f"O{i}", title="t", summary="s", tradeoffs=[], based_on=[]) for i in (1, 2)]
    d = prompt_review(opts, 1, 1, input_fn=lambda _="": next(answers), print_fn=lambda *a: None)
    assert d.action == "drop" and d.drop == ["O2"] and d.recommended == "O1"


def _patch_run(monkeypatch, settings, script):
    import discovery.pipeline as P
    real_run, real_resume = P.run_engagement, P.resume_engagement
    monkeypatch.setattr(P, "run_engagement", lambda b, s, **kw: real_run(
        b, s.model_copy(update={"runs_dir": settings.runs_dir}), llm=FakeLLM(script), **kw))
    monkeypatch.setattr(P, "resume_engagement", lambda rid, s, **kw: real_resume(
        rid, s.model_copy(update={"runs_dir": settings.runs_dir}), llm=FakeLLM([PROPOSAL]), **kw))


def test_cli_no_tty_exits_4(settings, monkeypatch, capsys):
    _patch_run(monkeypatch, settings, [KNOWN, UNKNOWN, TOOL, FINDINGS, OPTIONS])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(["run", str(FIXTURE)]) == 4
    assert "awaiting review: python -m discovery review" in capsys.readouterr().out


def test_cli_tty_eof_exits_4_no_traceback(settings, monkeypatch, capsys):
    _patch_run(monkeypatch, settings, [KNOWN, UNKNOWN, TOOL, FINDINGS, OPTIONS])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _="": (_ for _ in ()).throw(KeyboardInterrupt))
    assert main(["run", str(FIXTURE)]) == 4
    out = capsys.readouterr()
    assert "awaiting review" in out.out and "Traceback" not in out.err


def test_cli_auto_approve_exits_0(settings, monkeypatch):
    _patch_run(monkeypatch, settings, [KNOWN, UNKNOWN, TOOL, FINDINGS, OPTIONS, PROPOSAL])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(["run", str(FIXTURE), "--auto-approve"]) == 0


def test_cli_review_with_flags(settings, monkeypatch):
    r = start(settings)
    _patch_run(monkeypatch, settings, [])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(["review", r.run_id, "--drop", "O3", "--recommend", "O1"]) == 0
    assert "approved (dropped O3)" in (settings.runs_dir / r.run_id / "report.md").read_text(encoding="utf-8")


def test_review_not_awaiting_exits_2(settings, monkeypatch, capsys):
    r = run_engagement(FIXTURE, settings, llm=FakeLLM([KNOWN, UNKNOWN, TOOL, FINDINGS, OPTIONS, PROPOSAL]),
                       auto_approve=True)
    _patch_run(monkeypatch, settings, [])
    assert main(["review", r.run_id, "--approve"]) == 2
    assert "is not awaiting review" in capsys.readouterr().err


def test_cli_summary_line_says_which_numbers_cover_the_whole_run(settings, monkeypatch, capsys):
    # tokens and cost come from the whole run's trace; steps and latency only from this command
    r = start(settings)
    _patch_run(monkeypatch, settings, [])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(["review", r.run_id, "--approve"]) == 0
    line = next(l for l in capsys.readouterr().out.splitlines() if l.startswith("steps="))
    assert "this command" in line and "whole run" in line


def test_cli_summary_line_plain_for_a_run_in_one_go(settings, monkeypatch, capsys):
    _patch_run(monkeypatch, settings, [KNOWN, UNKNOWN, TOOL, FINDINGS, OPTIONS, PROPOSAL])
    monkeypatch.setattr(sys.stdin, "isatty", lambda: False)
    assert main(["run", str(FIXTURE), "--auto-approve"]) == 0
    line = next(l for l in capsys.readouterr().out.splitlines() if l.startswith("steps="))
    assert "this command" not in line
