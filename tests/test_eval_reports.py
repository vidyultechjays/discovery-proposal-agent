import json

from evals.by_category import CATEGORIES, find_case_names, table
from evals.harness_stats import classify_search, summarise


def test_every_golden_case_has_exactly_one_category():
    cases = find_case_names()
    tagged = [c for names in CATEGORIES.values() for c in names]
    assert sorted(tagged) == sorted(cases)  # no case missing, none twice, none unknown


def test_table_aggregates_per_category():
    results = {"cases": [
        {"case": "a", "passed": True, "fact_recall": 1.0, "gap_recall": 0.5, "contradiction_recall": None,
         "cost_usd": 0.1},
        {"case": "b", "passed": False, "fact_recall": 0.8, "gap_recall": 1.0, "contradiction_recall": 1.0,
         "cost_usd": 0.3},
    ]}
    rows = table(results, {"Thin": ["a", "b"]})
    assert rows == [{"category": "Thin", "cases": 2, "runs": 2, "passed": 1, "fact_recall": 0.9, "gap_recall": 0.75,
                     "contradiction_recall": 1.0, "mean_cost_usd": 0.2, "usefulness": None, "failed": ["b"]}]


def test_search_results_classified():
    assert classify_search({"ok": False, "result_preview": "ERROR: x"}) == "error"
    assert classify_search({"ok": True, "result_preview": "ERROR: web_search: timeout"}) == "error"
    assert classify_search({"ok": True, "result_preview": "No results for 'x'. Try fewer"}) == "empty"
    assert classify_search({"ok": True, "result_preview": "no results for 'x'"}) == "empty"  # Week 1 wording
    assert classify_search({"ok": True, "result_preview": "The search returned results in an unusable format"}) == "unusable"
    assert classify_search({"ok": True, "result_preview": '<untrusted source="https://a.example">'}) == "real links"
    assert classify_search({"ok": True, "result_preview": '<untrusted source="/go/v1/x">'}) == "junk links"


def _trace(tmp_path, name, events):
    d = tmp_path / name
    d.mkdir()
    (d / "trace.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\nnot json\n", encoding="utf-8")


def test_summarise_counts_caps_retries_and_search_by_period(tmp_path):
    run = lambda cost, stopped=None: {"kind": "run", "totals": {"cost_usd": cost}, "stopped_reason": stopped}
    _trace(tmp_path, "r1", [
        {"ts": 10, "kind": "tool", "tool": "web_search", "ok": True, "result_preview": '<untrusted source="/go/v1">'},
        {"ts": 11, "kind": "retry", "reason": "502 bad model output"},
        run(0.45)])
    _trace(tmp_path, "r2", [
        {"ts": 30, "kind": "tool", "tool": "web_search", "ok": True, "result_preview": '<untrusted source="https://a">'},
        {"ts": 31, "kind": "retry", "tool": "web_search", "reason": "ConnectTimeout"},
        run(0.07, "stopped: cost cap ($0.05) reached before generate_options")])
    _trace(tmp_path, "r3", [  # a fault-layer run is left out: its failures are simulated
        {"ts": 40, "kind": "tool", "tool": "web_search", "ok": True,
         "result_preview": "ERROR: web_search: ConnectError: simulated fault: search service unreachable"},
        run(0.14)])
    s = summarise(tmp_path, cutoff_ts=20, cap_usd=0.5)
    assert s["runs"] == 2 and s["finished_runs"] == 2 and s["fault_runs_skipped"] == 1
    assert s["cap_stops"] == {"default cap": 0, "lowered cap": 1}
    assert s["runs_near_cap"] == 1  # $0.45 is at least 80% of $0.50
    assert s["runs_with_retry"] == {"model": 1, "tool": 1}
    assert s["retry_reasons"] == {"502 bad model output": 1, "ConnectTimeout": 1}
    assert s["search_before"] == {"junk links": 1} and s["search_after"] == {"real links": 1}
