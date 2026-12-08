import json
import threading
from pathlib import Path

import pytest

from discovery import tools as T
from discovery.cli import main
from discovery.config import Settings
from discovery.llm import ChatResult, FakeLLM
from discovery.harness_check import PROPOSAL
from discovery.pipeline import RunNotFound, resume_engagement, run_engagement
from discovery.stages import StageError

FIXTURE = Path(__file__).parent / "fixtures" / "bundle_basic"


def j(obj):
    return ChatResult(content=json.dumps(obj))


def tool_call(name, args, i=1):
    return ChatResult(tool_calls=[{"id": f"c{i}", "name": name, "arguments": json.dumps(args)}])


KNOWN = j({"known": [{"id": "K1", "kind": "fact", "text": "Storefront is Shopify Plus",
                      "citations": [{"doc_id": "01-notes", "line": 5, "quote": "runs on Shopify Plus"}]}]})
UNKNOWN = j({"unknown": [{"id": "U1", "kind": "gap", "text": "What does agentic merchant mean here?"}]})
FINDINGS = j({"findings": [{"text": "Agentic checkout exists", "url": "https://x.example/a"}]})
OPTIONS = j({"options": [
    {"id": "O1", "title": "Ops agent", "summary": "Automate repricing", "tradeoffs": ["data"], "based_on": ["K1"]},
    {"id": "O2", "title": "Agent-ready catalog", "summary": "Sellable to AI shoppers", "tradeoffs": ["new"],
     "based_on": ["L1"]}]})
BAD = ChatResult(content="not json at all")


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "_search_ddgs", lambda query, max_results: [
        {"title": "A", "href": "https://x.example/a", "body": "b"}])
    return Settings(runs_dir=tmp_path / "runs", max_research_steps=4, retry_base_delay=0)


def full():
    return [KNOWN, UNKNOWN, tool_call("list_documents", {}), FINDINGS, OPTIONS, PROPOSAL]


def test_resume_after_crash_skips_finished_stages(settings):
    with pytest.raises(StageError):
        run_engagement(FIXTURE, settings, llm=FakeLLM([KNOWN, UNKNOWN, tool_call("list_documents", {}), FINDINGS,
                                                        BAD, BAD]), auto_approve=True)
    run_id = next((settings.runs_dir).glob("*-bundle_basic")).name
    llm = FakeLLM([OPTIONS, PROPOSAL])
    result = resume_engagement(run_id, settings, llm=llm, auto_approve=True)
    assert [c["step"] for c in llm.calls] == ["generate_options", "write_proposal"]
    assert result.report_path.exists() and [o.id for o in result.brief.options] == ["O1", "O2"]
    assert result.run_id == run_id and result.brief.known[0].id == "K1"


def test_resume_unknown_id(settings):
    with pytest.raises(RunNotFound):
        resume_engagement("20990101-000000-nope", settings, llm=FakeLLM([]))


def test_cli_resume_unknown_id_exits_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RUNS_DIR", str(tmp_path / "runs"))
    assert main(["resume", "20990101-000000-nope"]) == 2
    assert "no saved run" in capsys.readouterr().err


def test_resume_finished_run_is_noop(settings):
    first = run_engagement(FIXTURE, settings, llm=FakeLLM(full()), auto_approve=True)
    llm = FakeLLM([])
    again = resume_engagement(first.run_id, settings, llm=llm)
    assert again.already_finished and llm.calls == [] and again.report_path == first.report_path


def test_two_runs_in_parallel_threads(settings):
    results, errors = [], []

    def go():
        try:
            results.append(run_engagement(FIXTURE, settings, llm=FakeLLM(full()), auto_approve=True))
        except Exception as e:  # collected and asserted below
            errors.append(e)

    threads = [threading.Thread(target=go) for _ in range(2)]
    import time
    for t in threads:
        t.start()
        time.sleep(1.1)  # run ids are per second
    for t in threads:
        t.join()
    assert errors == [] and len(results) == 2 and all(r.report_path.exists() for r in results)
