import json
from pathlib import Path

import pytest

from discovery.config import Settings
from discovery.context import TRIM_STUB, check_bundle_size, estimate_tokens, trim_tool_results
from discovery.documents import BundleError, load_bundle
from discovery.harness_check import run, script, tool_call
from discovery.llm import FakeLLM

FIXTURE = Path(__file__).parent / "fixtures" / "bundle_basic"


def msgs(*tool_sizes):
    out = [{"role": "system", "content": "s" * 400}, {"role": "user", "content": "task " * 100}]
    for i, n in enumerate(tool_sizes):
        out.append({"role": "assistant", "content": None,
                    "tool_calls": [{"id": f"c{i}", "type": "function",
                                    "function": {"name": "fetch_page", "arguments": "{}"}}]})
        out.append({"role": "tool", "tool_call_id": f"c{i}", "content": "x" * n})
    return out


def test_estimate_tokens_counts_chars_over_four():
    assert estimate_tokens([{"role": "user", "content": "a" * 400}]) == 100


def test_trim_keeps_system_and_task():
    m = msgs(4000, 4000)
    out, n = trim_tool_results(m, budget_tokens=1)
    assert out[0] == m[0] and out[1] == m[1] and n == 2
    assert all(x["content"] == TRIM_STUB.format(n=4000) for x in out if x["role"] == "tool")


def test_trim_oldest_first():
    m = msgs(4000, 4000, 4000)
    budget = estimate_tokens(m) - 500  # removing one result is enough
    out, n = trim_tool_results(m, budget_tokens=budget)
    tools = [x for x in out if x["role"] == "tool"]
    assert n == 1 and tools[0]["content"].startswith("[trimmed") and tools[1]["content"] == "x" * 4000


def test_no_trim_under_budget():
    m = msgs(4000)
    out, n = trim_tool_results(m, budget_tokens=10_000)
    assert n == 0 and out == m


def test_trim_does_not_change_input_list():
    m = msgs(4000)
    trim_tool_results(m, budget_tokens=1)
    assert m[-1]["content"] == "x" * 4000


def test_research_trims_and_traces(tmp_path):
    turns = script(tool_call("list_documents", {}, 1), tool_call("read_document", {"doc_id": "01-notes"}, 2))
    llm = FakeLLM(turns)
    _, events, _ = run(tmp_path, turns, llm=llm, research_context_tokens=50)
    research = [c for c in llm.calls if c["step"] in ("research", "research_final")]
    tool_msgs = [m for m in research[-1]["messages"] if m["role"] == "tool"]
    assert tool_msgs and all(m["content"].startswith("[trimmed") for m in tool_msgs)
    assert any(e["kind"] == "trim" for e in events)


def test_bundle_too_large():
    with pytest.raises(BundleError, match="over the limit"):
        check_bundle_size(load_bundle(FIXTURE), max_tokens=10)


def test_cli_bundle_too_large_exits_2(tmp_path, monkeypatch, capsys):
    from discovery.cli import main
    monkeypatch.setenv("MAX_BUNDLE_TOKENS", "10")
    monkeypatch.setenv("RUNS_DIR", str(tmp_path / "runs"))
    assert main(["run", str(FIXTURE)]) == 2
    assert "over the limit" in capsys.readouterr().err
