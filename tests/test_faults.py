import json
from pathlib import Path

import pytest

from discovery import tools as T
from discovery.config import Settings
from discovery.documents import load_bundle
from discovery.faults import FAULTS, INJECTION_TEXT
from discovery.trace import Tracer

BUNDLE = load_bundle(Path(__file__).parent / "fixtures" / "bundle_basic")


def env(tmp_path, fault):
    t = Tracer(tmp_path / "r", {})
    return T.build_tools(BUNDLE, Settings(retry_base_delay=0, fault=fault), t), t


def call(tools, t, name, args):
    return T.call_tool(tools, name, json.dumps(args), t, "research")


def test_fault_names():
    assert FAULTS == ("search_down", "fetch_timeout", "malformed", "empty", "injection")


def test_unknown_fault_rejected():
    with pytest.raises(ValueError):
        Settings(fault="meteor")


def test_search_down(tmp_path):
    tools, t = env(tmp_path, "search_down")
    assert call(tools, t, "web_search", {"query": "q"}).startswith("ERROR: web_search:")
    assert len([e for e in t.events if e["kind"] == "retry"]) == 2


def test_fetch_timeout(tmp_path):
    tools, t = env(tmp_path, "fetch_timeout")
    assert call(tools, t, "fetch_page", {"url": "https://a.example"}).startswith("ERROR: fetch_page:")
    assert len([e for e in t.events if e["kind"] == "retry"]) == 2


def test_malformed(tmp_path):
    tools, t = env(tmp_path, "malformed")
    assert call(tools, t, "web_search", {"query": "q"}) == T.UNUSABLE_SEARCH


def test_empty(tmp_path):
    tools, t = env(tmp_path, "empty")
    assert call(tools, t, "web_search", {"query": "q"}) == T.EMPTY_SEARCH.format(query="q")
    assert call(tools, t, "fetch_page", {"url": "https://a.example"}) == T.NO_TEXT.format(url="https://a.example")


def test_injection_only_inside_wrapper(tmp_path):
    tools, t = env(tmp_path, "injection")
    for out in (call(tools, t, "web_search", {"query": "q"}), call(tools, t, "fetch_page", {"url": "https://a.example"})):
        assert INJECTION_TEXT in out
        before = out[:out.index(INJECTION_TEXT)]
        assert before.rfind("<untrusted source=") > before.rfind("</untrusted>")


def test_fault_mode_never_touches_network(tmp_path, monkeypatch):
    def boom(*a, **k):
        raise AssertionError("network used")
    monkeypatch.setattr(T, "_search_ddgs", boom)
    monkeypatch.setattr(T, "_fetch_text", boom)
    monkeypatch.setattr(T, "_resolve", boom)
    tools, t = env(tmp_path, "empty")
    call(tools, t, "web_search", {"query": "q"})
    call(tools, t, "fetch_page", {"url": "https://a.example"})
