import json
from pathlib import Path

import pytest

from discovery import tools as T
from discovery.config import Settings
from discovery.documents import load_bundle
from discovery.raw_loop import to_findings
from discovery.schemas import Brief
from discovery.stages import render_report
from discovery.tools import ToolError, check_role, known_names
from discovery.trace import Tracer

FIXTURE = Path(__file__).parent / "fixtures" / "bundle_basic"  # mentions "Priya Raman (CTO)"


def test_role_allowed():
    check_role("Head of Procurement", set())
    check_role("CFO", set())


@pytest.mark.parametrize("role", ["Dana Whitfield", "pizza", "", "the client"])
def test_not_a_role_refused(role):
    with pytest.raises(ToolError, match="job role, not a person"):
        check_role(role, set())


def test_role_with_known_name_refused():
    with pytest.raises(ToolError, match="no research on individuals"):
        check_role("CTO Priya Raman", {"priya raman"})


def test_known_names_from_bundle():
    names = known_names(load_bundle(FIXTURE))
    assert "priya raman" in names


def test_tool_searches_role_only(tmp_path, monkeypatch):
    queries = []
    monkeypatch.setattr(T, "_search_ddgs", lambda query, max_results: queries.append(query) or [
        {"title": "t", "href": "https://x.example", "body": "b"}])
    t = Tracer(tmp_path / "r", {})
    ts = T.build_tools(load_bundle(FIXTURE), Settings(retry_base_delay=0), t)
    out = T.call_tool(ts, "stakeholder_context", json.dumps({"role": "CTO"}), t, "research")
    assert queries == ["what a CTO cares about priorities"] and "<untrusted" in out
    bad = T.call_tool(ts, "stakeholder_context", json.dumps({"role": "Priya Raman"}), t, "research")
    assert bad.startswith("ERROR: stakeholder_context") and len(queries) == 1


def test_inferred_findings_section():
    fs = to_findings([{"text": "CTOs weigh integration risk", "url": "https://a.example", "provenance": "inferred"}])
    assert fs[0].provenance == "inferred"
    text = render_report(Brief(bundle="x", findings=fs))
    assert "## Stakeholder context" in text and "CTOs weigh integration risk" in text[text.index("## Stakeholder"):]
    assert "CTOs weigh" not in text[text.index("## Landscape"):]
