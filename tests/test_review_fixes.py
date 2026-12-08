"""Regression tests for the Week 2 whole-branch review findings."""
import json
import sqlite3
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import openai
import pytest

from discovery import tools as T
from discovery.config import Settings
from discovery.harness_check import KNOWN, OPTIONS, PROPOSAL, UNKNOWN, FINDINGS, script, tool_call
from discovery.llm import ChatResult, FakeLLM
from discovery.pipeline import _new_run_id, awaiting_review, _saved_values, resume_engagement, run_engagement

FIXTURE = Path(__file__).parent / "fixtures" / "bundle_basic"
PRICE = {"claude/sonnet": {"in": 3.0, "out": 15.0}}


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "_search_ddgs", lambda query, max_results: [])
    return Settings(runs_dir=tmp_path / "runs", max_research_steps=4, retry_base_delay=0)


# Important 1: a run stopped by a cap, then resumed, can be reviewed -------------------------

def test_cap_then_resume_then_review(settings, monkeypatch):
    from discovery.cli import main
    monkeypatch.setattr("discovery.pipeline.load_pricing", lambda: PRICE)
    pricey = ChatResult(content=KNOWN.content, tokens_in=1_000_000)
    s = settings.model_copy(update={"max_run_cost_usd": 2.0})
    first = run_engagement(FIXTURE, s, llm=FakeLLM([pricey]))
    assert first.stopped_reason
    paused = resume_engagement(first.run_id, s, llm=FakeLLM([UNKNOWN, tool_call("list_documents", {}), FINDINGS,
                                                              OPTIONS]), max_cost=50.0)
    assert paused.awaiting_review
    assert awaiting_review(_saved_values(s, first.run_id))
    import discovery.pipeline as P
    real = P.resume_engagement
    monkeypatch.setattr(P, "resume_engagement", lambda rid, st, **kw: real(
        rid, s, llm=FakeLLM([PROPOSAL]), **{**kw, "max_cost": 50.0}))
    assert main(["review", first.run_id, "--approve"]) == 0


def test_ui_shows_paused_run_even_with_old_brief(settings, monkeypatch):
    from frontend import server as S
    monkeypatch.setattr("discovery.pipeline.load_pricing", lambda: PRICE)
    s = settings.model_copy(update={"max_run_cost_usd": 2.0})
    first = run_engagement(FIXTURE, s, llm=FakeLLM([ChatResult(content=KNOWN.content, tokens_in=1_000_000)]))
    resume_engagement(first.run_id, s, llm=FakeLLM([UNKNOWN, tool_call("list_documents", {}), FINDINGS, OPTIONS]),
                      max_cost=50.0)
    assert (s.runs_dir / first.run_id / "brief.json").exists()  # from the stopped run
    assert {r["id"]: r["status"] for r in S.list_runs(s.runs_dir)}[first.run_id] == "awaiting_review"
    assert S.load_run(s.runs_dir, first.run_id, [])["review"] is not None


# Important 2: truly overlapping runs on a fresh database ------------------------------------

class SlowFake(FakeLLM):
    def chat(self, messages, **kw):
        time.sleep(0.05)
        return super().chat(messages, **kw)


def test_overlapping_runs_on_fresh_database(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "_search_ddgs", lambda query, max_results: [])
    errors, results = [], []
    barrier = threading.Barrier(3)

    def go(i):
        s = Settings(runs_dir=tmp_path / "runs", retry_base_delay=0)
        b = tmp_path / f"b{i}"
        (b / "docs").mkdir(parents=True)
        (b / "docs" / "01-notes.md").write_text((FIXTURE / "docs" / "01-notes.md").read_text(encoding="utf-8"),
                                                encoding="utf-8")
        barrier.wait()
        try:
            results.append(run_engagement(b, s, llm=SlowFake(script(tool_call("list_documents", {}))),
                                          auto_approve=True))
        except Exception as e:  # collected below
            errors.append(e)

    threads = [threading.Thread(target=go, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == [] and len(results) == 3


# Important 3: same bundle, same second -> distinct run ids -----------------------------------

def test_run_ids_claimed_atomically(tmp_path):
    ids = [_new_run_id(tmp_path, "b0") for _ in range(3)]
    assert len(set(ids)) == 3 and all((tmp_path / i).is_dir() for i in ids)


# Important 4: stakeholder_context guard -----------------------------------------------------

@pytest.mark.parametrize("role", ["Chief Financial Officer", "Supply Chain Director", "Product Manager",
                                  "Head of Procurement"])
def test_title_case_roles_allowed_even_when_in_documents(role):
    names = T.known_names_from_text([f"Attendees: {role} (client), our team"])
    T.check_role(role, names)


@pytest.mark.parametrize("role", ["José García CFO", "CFO Dana Whitfield", "Ana Lima, Head of Sales"])
def test_personal_names_refused(role):
    with pytest.raises(T.ToolError, match="no research on individuals"):
        T.check_role(role, set())


def test_accented_name_from_documents_found():
    assert "josé garcía" in T.known_names_from_text(["Call with José García about the pilot"])


# Important 5: harness-check has the model-endpoint scenario ---------------------------------

def test_harness_check_has_model_endpoint_scenario():
    from discovery.harness_check import SCENARIOS
    assert "model endpoint down then up" in [s.name for s in SCENARIOS]


# Re-graded: lone surrogate, partial trace line, reserve, proposal header, trimmed repeat -----

def test_lone_surrogate_does_not_crash_transcript(tmp_path):
    from discovery.trace import Tracer
    t = Tracer(tmp_path / "r", {})
    t.transcript({"step": "research", "kind": "tool", "result": "broken \ud83d emoji"})
    assert (tmp_path / "r" / "transcript.jsonl").read_bytes().decode("utf-8")


def test_tracer_skips_partial_last_line(tmp_path):
    from discovery.trace import Tracer
    (tmp_path / "r").mkdir()
    (tmp_path / "r" / "trace.jsonl").write_text('{"kind": "llm", "step": "s", "cost_usd": 0.1}\n{"kind": "ll',
                                                encoding="utf-8")
    assert len(Tracer(tmp_path / "r", {}).events) == 1


def test_reserve_covers_three_closing_calls():
    from discovery.budget import Budget
    b = Budget(10.0, 10, calls=7)
    assert b.in_reserve()


def test_auto_approved_proposal_does_not_claim_a_reviewer(tmp_path):
    from discovery.harness_check import run
    r, _, _ = run(tmp_path, script(tool_call("list_documents", {})), auto_approve=True)
    text = (r.report_path.parent / "proposal.md").read_text(encoding="utf-8")
    assert "approved by a reviewer" not in text and "not reviewed by a person" in text
    assert "Recommended option: O1. Merchandising assistant" in text and "Sources: K1" in text


def test_trimmed_result_can_be_fetched_again(settings):
    turns = script(tool_call("read_document", {"doc_id": "01-notes"}, 1),
                   tool_call("read_document", {"doc_id": "01-notes"}, 2))
    llm = FakeLLM(turns)
    r = run_engagement(FIXTURE, settings.model_copy(update={"research_context_tokens": 50}), llm=llm,
                       auto_approve=True)
    events = [json.loads(x) for x in r.trace_path.read_text(encoding="utf-8").splitlines()]
    assert not any(e["kind"] == "loop" for e in events)
    assert sum(1 for e in events if e["kind"] == "tool" and e["tool"] == "read_document") == 2
