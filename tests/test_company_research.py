import json
from pathlib import Path

from discovery import tools as T
from discovery.config import Settings
from discovery.documents import load_bundle
from discovery.raw_loop import to_findings
from discovery.schemas import Brief, Finding
from discovery.stages import render_report
from discovery.trace import Tracer

FIXTURE = Path(__file__).parent / "fixtures" / "bundle_basic"


def tools(tmp_path, **kw):
    t = Tracer(tmp_path / "r", {})
    return T.build_tools(load_bundle(FIXTURE), Settings(retry_base_delay=0, **kw), t), t


def test_company_research_runs_three_searches(tmp_path, monkeypatch):
    queries = []
    monkeypatch.setattr(T, "_search_ddgs", lambda query, max_results: queries.append(query) or [
        {"title": "t", "href": f"https://x.example/{len(queries)}", "body": "b"}])
    ts, t = tools(tmp_path)
    out = T.call_tool(ts, "company_research", json.dumps({"company": "Acme Outdoor", "focus": "ecommerce"}), t, "research")
    assert len(queries) == 3 and all("Acme Outdoor" in q for q in queries)
    assert any("ecommerce" in q for q in queries)
    assert out.startswith("Company research for Acme Outdoor") and out.count("<untrusted") == 3


def test_company_research_inherits_retries(tmp_path):
    ts, t = tools(tmp_path, fault="search_down")
    out = T.call_tool(ts, "company_research", json.dumps({"company": "Acme"}), t, "research")
    assert out.startswith("ERROR: company_research")


def test_disabled_tools_removed(tmp_path):
    ts, _ = tools(tmp_path, disabled_tools="company_research")
    assert "company_research" not in ts and "web_search" in ts


def test_client_read_from_manifest(tmp_path):
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("hello\n", encoding="utf-8")
    (tmp_path / "manifest.yaml").write_text("client: Acme Outdoor\na.md:\n  type: email\n", encoding="utf-8")
    b = load_bundle(tmp_path)
    assert b.client == "Acme Outdoor" and b.docs["a"].doc_type == "email"


def test_company_findings_get_their_own_section():
    fs = to_findings([{"text": "Acme sells tents", "url": "https://a.example", "provenance": "company_research"},
                      {"text": "Agentic checkout exists", "url": "https://b.example"}])
    assert [f.provenance for f in fs] == ["company_research", "landscape"]
    text = render_report(Brief(bundle="x", findings=fs))
    company = text[text.index("## Company context"):text.index("## Landscape")]
    landscape = text[text.index("## Landscape"):]
    assert "Acme sells tents" in company and "Acme sells tents" not in landscape
    assert "Agentic checkout exists" in landscape


def test_unknown_provenance_becomes_landscape():
    assert to_findings([{"text": "x", "url": "https://a.example", "provenance": "client_docs"}])[0].provenance == "landscape"


def test_disabling_web_search_also_removes_the_tools_that_search_through_it(tmp_path):
    # Week 3: DISABLED_TOOLS=web_search must mean no web search anywhere, or a weakened agent keeps searching
    # through company_research / stakeholder_context and the evals can't see the difference.
    ts, _ = tools(tmp_path, disabled_tools="web_search")
    assert not {"web_search", "company_research", "stakeholder_context"} & set(ts)
    assert "fetch_page" in ts and "read_document" in ts
