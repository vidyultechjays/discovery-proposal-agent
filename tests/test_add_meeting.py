import json
from pathlib import Path

import pytest

from discovery import tools as T
from discovery.cli import main
from discovery.config import Settings
from discovery.documents import BundleError, load_bundles
from discovery.harness_check import PROPOSAL
from discovery.llm import ChatResult, FakeLLM
from discovery.pipeline import add_meeting, run_engagement

FIXTURE = Path(__file__).parent / "fixtures" / "bundle_basic"


def j(obj):
    return ChatResult(content=json.dumps(obj))


def known(items):
    return j({"known": items})


SHOPIFY = {"id": "K1", "kind": "fact", "text": "Storefront is Shopify Plus",
           "citations": [{"doc_id": "01-notes", "line": 5, "quote": "runs on Shopify Plus"}]}
SUMMER = {"id": "K2", "kind": "constraint", "text": "Launch before the summer season",
          "citations": [{"doc_id": "01-notes", "line": 8, "quote": "before the summer season"}]}
UNKNOWN = j({"unknown": [{"id": "U1", "kind": "gap", "text": "Budget?"}]})
TOOL = ChatResult(tool_calls=[{"id": "c1", "name": "list_documents", "arguments": "{}"}])
FINDINGS = j({"findings": []})
OPTIONS = j({"options": [
    {"id": "O1", "title": "A", "summary": "s", "tradeoffs": ["t"], "based_on": ["K1"]},
    {"id": "O2", "title": "B", "summary": "s", "tradeoffs": ["t"], "based_on": ["K1"]}]})
MEETING2 = ["# Second meeting notes (fictional people)",
            "- Priya confirmed the store runs on Shopify Plus.",
            "- New date: launch moves to the autumn season."]


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(T, "_search_ddgs", lambda query, max_results: [])
    return Settings(runs_dir=tmp_path / "runs", max_research_steps=4, retry_base_delay=0)


def second_meeting(tmp_path, name="03-meeting2.md"):
    folder = tmp_path / "meeting2"
    (folder / "docs").mkdir(parents=True)
    (folder / "docs" / name).write_text("\n".join(MEETING2) + "\n", encoding="utf-8")
    return folder


def first_run(settings):
    return run_engagement(FIXTURE, settings, llm=FakeLLM([known([SHOPIFY, SUMMER]), UNKNOWN, TOOL, FINDINGS,
                                                          OPTIONS, PROPOSAL]), auto_approve=True)


def test_restated_fact_gains_citation_and_changed_fact_is_superseded(settings, tmp_path):
    r = first_run(settings)
    restated = {**SHOPIFY, "citations": SHOPIFY["citations"] + [
        {"doc_id": "03-meeting2", "line": 2, "quote": "runs on Shopify Plus"}]}
    autumn = {"id": "K3", "kind": "constraint", "text": "Launch moves to the autumn season", "supersedes": "K2",
              "citations": [{"doc_id": "03-meeting2", "line": 3, "quote": "launch moves to the autumn season"}]}
    llm = FakeLLM([known([restated, autumn]), UNKNOWN, TOOL, FINDINGS, OPTIONS, PROPOSAL])
    done = add_meeting(r.run_id, second_meeting(tmp_path), settings, llm=llm, auto_approve=True)
    k1 = next(k for k in done.brief.known if k.id == "K1")
    assert len(k1.citations) == 2 and {c.doc_id for c in k1.citations} == {"01-notes", "03-meeting2"}
    assert "K2" not in {k.id for k in done.brief.known}
    assert any(u.kind == "contradiction" and "changed in 03-meeting2" in u.text for u in done.brief.unknown)
    assert "Previously known" in llm.calls[0]["messages"][-1]["content"] and "K2" in llm.calls[0]["messages"][-1]["content"]
    assert done.run_id == r.run_id and (done.report_path.parent / "added").exists()
    history = json.loads((done.report_path.parent / "brief.json").read_text(encoding="utf-8"))["known_history"]
    assert [k["id"] for k in history] == ["K2"]


def test_duplicate_doc_id_refused(settings, tmp_path):
    r = first_run(settings)
    with pytest.raises(BundleError, match="already in this engagement"):
        add_meeting(r.run_id, second_meeting(tmp_path, name="01-notes.md"), settings, llm=FakeLLM([]))


def test_load_bundles_merges(tmp_path):
    b = load_bundles([FIXTURE, second_meeting(tmp_path)], "bundle_basic")
    assert set(b.docs) == {"01-notes", "02-email", "03-meeting2"} and b.name == "bundle_basic"


def test_cli_add_duplicate_exits_2(settings, tmp_path, monkeypatch, capsys):
    r = first_run(settings)
    monkeypatch.setenv("RUNS_DIR", str(settings.runs_dir))
    assert main(["add", r.run_id, str(second_meeting(tmp_path, name="01-notes.md")), "--auto-approve"]) == 2
    assert "already in this engagement" in capsys.readouterr().err
