import json

from discovery.trace import Tracer, load_pricing

PRICING = {"m": {"in": 2.0, "out": 10.0}}


def test_tracer_writes_jsonl_and_costs(tmp_path):
    t = Tracer(tmp_path / "run1", PRICING)
    t.event("extract_known", "llm", model="m", tokens_in=1_000_000, tokens_out=0, latency_ms=5)
    t.event("find_gaps", "llm", model="m", tokens_in=0, tokens_out=500_000, latency_ms=5)
    lines = [json.loads(l) for l in (tmp_path / "run1" / "trace.jsonl").read_text().splitlines()]
    assert len(lines) == 2 and lines[0]["run_id"] == "run1" and "ts" in lines[0]
    assert lines[0]["cost_usd"] == 2.0
    tot = t.totals()
    assert tot["cost_usd"] == 7.0 and tot["llm_calls"] == 2 and tot["tokens_out"] == 500_000


def test_unknown_model_costs_zero_and_is_flagged(tmp_path):
    t = Tracer(tmp_path / "r", PRICING)
    t.event("s", "llm", model="mystery", tokens_in=10, tokens_out=10, latency_ms=1)
    line = json.loads((tmp_path / "r" / "trace.jsonl").read_text())
    assert line["cost_usd"] == 0.0 and line["price_known"] is False


def test_tool_events_counted(tmp_path):
    t = Tracer(tmp_path / "r", PRICING)
    t.event("research", "tool", tool="web_search", latency_ms=3, ok=True)
    assert t.totals()["tool_calls"] == 1


def test_load_pricing_reads_repo_file():
    p = load_pricing()
    assert p["claude/sonnet"] == {"in": 2.0, "out": 10.0}


def test_transcript_utf8(tmp_path):
    t = Tracer(tmp_path / "r", PRICING)
    t.transcript({"step": "research", "kind": "tool", "tool": "web_search", "args": "{}", "result": "東京 🚀 ünïcode"})
    raw = (tmp_path / "r" / "transcript.jsonl").read_bytes().decode("utf-8")
    assert json.loads(raw)["result"] == "東京 🚀 ünïcode" and "東京" in raw


def test_run_summary_event(tmp_path):
    t = Tracer(tmp_path / "r", PRICING)
    t.event("extract_known", "llm", model="m", tokens_in=1_000_000, tokens_out=0, latency_ms=5)
    t.event("research", "llm", model="m", tokens_in=0, tokens_out=100_000, latency_ms=7)
    t.event("research", "tool", tool="web_search", latency_ms=3, ok=True)
    s = t.run_summary(stopped_reason=None, review="approved")
    assert set(s["by_step"]) == {"extract_known", "research"}
    assert s["by_step"]["research"]["tool_calls"] == 1 and s["by_step"]["research"]["cost_usd"] == 1.0
    assert s["review"] == "approved" and s["totals"]["llm_calls"] == 2
    assert t.events[-1]["kind"] == "run"
