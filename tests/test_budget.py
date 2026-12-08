import json
from pathlib import Path

import pytest

from discovery import tools as T
from discovery.budget import Budget, BudgetedLLM, BudgetExceeded
from discovery.cli import main
from discovery.config import Settings
from discovery.llm import ChatResult, FakeLLM
from discovery.harness_check import PROPOSAL
from discovery.pipeline import resume_engagement, run_engagement

FIXTURE = Path(__file__).parent / "fixtures" / "bundle_basic"
PRICE = {"claude/sonnet": {"in": 3.0, "out": 15.0}}  # $ per million tokens


def j(obj, tin=0):
    return ChatResult(content=json.dumps(obj), tokens_in=tin)


def tool_call(name, args, i=1, tin=0):
    return ChatResult(tool_calls=[{"id": f"c{i}", "name": name, "arguments": json.dumps(args)}], tokens_in=tin)


def known(tin=0):
    return j({"known": [{"id": "K1", "kind": "fact", "text": "Storefront is Shopify Plus",
                         "citations": [{"doc_id": "01-notes", "line": 5, "quote": "runs on Shopify Plus"}]}]}, tin)


def unknown(tin=0):
    return j({"unknown": [{"id": "U1", "kind": "gap", "text": "Meaning of agentic merchant?"}]}, tin)


FINDINGS = j({"findings": [{"text": "Agentic checkout exists", "url": "https://x.example/a"}]})
OPTIONS = j({"options": [
    {"id": "O1", "title": "Ops agent", "summary": "s", "tradeoffs": ["t"], "based_on": ["K1"]},
    {"id": "O2", "title": "Catalog", "summary": "s", "tradeoffs": ["t"], "based_on": ["L1"]}]})


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "_search_ddgs", lambda query, max_results: [
        {"title": "A", "href": "https://x.example/a", "body": "b"}])
    monkeypatch.setattr("discovery.pipeline.load_pricing", lambda: PRICE)
    return Settings(runs_dir=tmp_path / "runs", max_research_steps=4, retry_base_delay=0)


def test_budget_check_and_reserve():
    b = Budget(1.0, 10)
    b.check()
    assert not b.in_reserve()
    b.record(0.8)
    assert b.in_reserve() and b.calls == 1
    b.check()  # in the reserve, but not over the cap
    b.record(0.2)
    with pytest.raises(BudgetExceeded, match=r"cost cap \(\$1\.00\)"):
        b.check()
    c = Budget(5.0, 3, calls=1)
    assert c.in_reserve()  # 3 - 2 reserved calls
    c.calls = 3
    with pytest.raises(BudgetExceeded, match=r"model-call cap \(3\)"):
        c.check()


def test_budgeted_llm_records_cost():
    b = Budget(10.0, 10)
    llm = BudgetedLLM(FakeLLM([ChatResult(content="x", tokens_in=1_000_000, tokens_out=0)]), b, PRICE, "claude/sonnet")
    llm.chat([], step="s")
    assert b.spent_usd == pytest.approx(3.0) and b.calls == 1


def test_cost_cap_clean_stop(settings):
    # extract costs $3 against a $2 cap: find_gaps is refused before it is sent
    settings = settings.model_copy(update={"max_run_cost_usd": 2.0})
    result = run_engagement(FIXTURE, settings, llm=FakeLLM([known(1_000_000)]), auto_approve=True)
    assert result.stopped_reason and "cost cap ($2.00)" in result.stopped_reason
    assert "before find_gaps" in result.stopped_reason
    assert result.report_path.exists() and "cost cap" in result.report_path.read_text(encoding="utf-8")
    saved = json.loads((result.report_path.parent / "brief.json").read_text(encoding="utf-8"))
    assert saved["known"][0]["id"] == "K1"


def test_cli_cost_cap_exits_3(settings, monkeypatch, capsys):
    import discovery.pipeline as P
    real = P.run_engagement
    monkeypatch.setattr(P, "run_engagement", lambda b, s, **kw: real(
        b, s.model_copy(update={"runs_dir": settings.runs_dir, "max_run_cost_usd": 2.0}),
        llm=FakeLLM([known(1_000_000)]), **kw))
    assert main(["run", str(FIXTURE)]) == 3
    assert "cost cap" in capsys.readouterr().out


def test_reserve_lets_options_run(settings):
    # $10 cap, reserve from $8. extract+gaps cost $9, so research skips its tool loop but options still run.
    settings = settings.model_copy(update={"max_run_cost_usd": 10.0})
    llm = FakeLLM([known(1_500_000), unknown(1_500_000), OPTIONS, PROPOSAL])
    result = run_engagement(FIXTURE, settings, llm=llm, auto_approve=True)
    assert result.stopped_reason is None and [o.id for o in result.brief.options] == ["O1", "O2"]
    assert any("budget reserve" in n for n in result.brief.notes)
    assert not [c for c in llm.calls if c["step"] == "research"]


def test_resume_raises_cap(settings):
    settings = settings.model_copy(update={"max_run_cost_usd": 2.0})
    first = run_engagement(FIXTURE, settings, llm=FakeLLM([known(1_000_000)]), auto_approve=True)
    assert first.stopped_reason
    llm = FakeLLM([unknown(), tool_call("list_documents", {}), FINDINGS, OPTIONS, PROPOSAL])
    done = resume_engagement(first.run_id, settings, llm=llm, max_cost=50.0)
    assert done.stopped_reason is None and done.brief.options
    assert [c["step"] for c in llm.calls][0] == "find_gaps"


def test_call_cap(settings):
    settings = settings.model_copy(update={"max_run_model_calls": 2})
    result = run_engagement(FIXTURE, settings, llm=FakeLLM([known(), unknown()]), auto_approve=True)
    assert result.stopped_reason and "model-call cap (2)" in result.stopped_reason


def test_unknown_price_warns_once(settings, monkeypatch, capsys):
    monkeypatch.setattr("discovery.pipeline.load_pricing", lambda: {})
    settings = settings.model_copy(update={"max_run_model_calls": 3})
    result = run_engagement(FIXTURE, settings, llm=FakeLLM([known(), unknown(), tool_call("list_documents", {})]),
                            auto_approve=True)
    err = capsys.readouterr().err
    assert err.count("no price for model 'claude/sonnet'") == 1
    assert result.stopped_reason and "model-call cap" in result.stopped_reason
