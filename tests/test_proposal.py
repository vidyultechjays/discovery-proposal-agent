import json
from pathlib import Path

import pytest

from discovery import tools as T
from discovery.config import Settings
from discovery.llm import ChatResult, FakeLLM
from discovery.pipeline import resume_engagement, run_engagement
from discovery.review import ReviewDecision
from discovery.schemas import PROPOSAL_SECTIONS, Proposal
from discovery.stages import _prompt, render_proposal

FIXTURE = Path(__file__).parent / "fixtures" / "bundle_basic"


def j(obj):
    return ChatResult(content=json.dumps(obj))


KNOWN = j({"known": [{"id": "K1", "kind": "fact", "text": "Storefront is Shopify Plus",
                      "citations": [{"doc_id": "01-notes", "line": 5, "quote": "runs on Shopify Plus"}]}]})
UNKNOWN = j({"unknown": [{"id": "U1", "kind": "gap", "text": "Budget was not discussed"}]})
TOOL = ChatResult(tool_calls=[{"id": "c1", "name": "list_documents", "arguments": "{}"}])
FINDINGS = j({"findings": [{"text": "Agentic checkout exists", "url": "https://x.example/a"}]})
OPTIONS = j({"options": [
    {"id": "O1", "title": "Ops agent", "summary": "s", "tradeoffs": ["t"], "based_on": ["K1"]},
    {"id": "O2", "title": "Agent-ready catalog", "summary": "s", "tradeoffs": ["t"], "based_on": ["L1"]}]})


def proposal(recommended="O1", based_on=("K1",), titles=PROPOSAL_SECTIONS):
    return j({"recommended_option": recommended, "sections": [
        {"title": t, "body": f"Text for {t}.", "based_on": list(based_on)} for t in titles]})


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "_search_ddgs", lambda query, max_results: [])
    return Settings(runs_dir=tmp_path / "runs", max_research_steps=4, retry_base_delay=0)


def test_proposal_written_after_approve(settings):
    r = run_engagement(FIXTURE, settings, llm=FakeLLM([KNOWN, UNKNOWN, TOOL, FINDINGS, OPTIONS, proposal()]),
                       auto_approve=True)
    path = r.report_path.parent / "proposal.md"
    text = path.read_text(encoding="utf-8")
    positions = [text.index(f"## {t}") for t in PROPOSAL_SECTIONS]
    assert positions == sorted(positions)
    assert r.brief.proposal and r.brief.proposal.recommended_option == "O1"
    assert "Draft for discussion" in text


def test_no_proposal_when_rejected(settings):
    r = run_engagement(FIXTURE, settings, llm=FakeLLM([KNOWN, UNKNOWN, TOOL, FINDINGS, OPTIONS]))
    rej = ReviewDecision(action="reject", feedback="no").model_dump()
    r = resume_engagement(r.run_id, settings, llm=FakeLLM([OPTIONS]), decision=rej)
    done = resume_engagement(r.run_id, settings, llm=FakeLLM([]), decision=rej)
    assert done.review == "rejected" and not (done.report_path.parent / "proposal.md").exists()
    assert done.brief.proposal is None


def test_no_proposal_when_stopped(settings, monkeypatch):
    monkeypatch.setattr("discovery.pipeline.load_pricing", lambda: {"claude/sonnet": {"in": 3.0, "out": 15.0}})
    pricey = ChatResult(content=KNOWN.content, tokens_in=1_000_000)
    s = settings.model_copy(update={"max_run_cost_usd": 2.0})
    r = run_engagement(FIXTURE, s, llm=FakeLLM([pricey]), auto_approve=True)
    assert r.stopped_reason and not (r.report_path.parent / "proposal.md").exists()


def test_unknown_ids_dropped(settings):
    r = run_engagement(FIXTURE, settings, llm=FakeLLM([KNOWN, UNKNOWN, TOOL, FINDINGS, OPTIONS,
                                                       proposal(based_on=("K1", "K99", "O2"))]), auto_approve=True)
    assert all(s.based_on == ["K1", "O2"] for s in r.brief.proposal.sections)


def test_reviewer_recommendation_wins(settings):
    r = run_engagement(FIXTURE, settings, llm=FakeLLM([KNOWN, UNKNOWN, TOOL, FINDINGS, OPTIONS]))
    done = resume_engagement(r.run_id, settings, llm=FakeLLM([proposal(recommended="O1")]),
                             decision=ReviewDecision(action="approve", recommended="O2").model_dump())
    assert done.brief.proposal.recommended_option == "O2"
    assert "Recommended option: O2" in (done.report_path.parent / "proposal.md").read_text(encoding="utf-8")


def test_sections_must_be_in_order():
    with pytest.raises(ValueError):
        Proposal.model_validate({"recommended_option": "O1", "sections": [
            {"title": t, "body": "x", "based_on": []} for t in reversed(PROPOSAL_SECTIONS)]})


def test_wrong_sections_repaired_once(settings):
    bad = proposal(titles=PROPOSAL_SECTIONS[:3])
    r = run_engagement(FIXTURE, settings, llm=FakeLLM([KNOWN, UNKNOWN, TOOL, FINDINGS, OPTIONS, bad, proposal()]),
                       auto_approve=True)
    assert r.brief.proposal is not None


def test_audience_rule_in_prompt():
    p = _prompt("proposal").lower()
    assert "client-facing" in p and "assumptions to confirm" in p and "never" in p


def test_render_proposal_lists_sources():
    p = Proposal.model_validate({"recommended_option": "O1", "sections": [
        {"title": t, "body": "Body.", "based_on": ["K1"]} for t in PROPOSAL_SECTIONS]})
    text = render_proposal(p, "acme")
    assert text.startswith("# Proposal draft: acme") and "Recommended option: O1" in text
