from discovery.cli import main
from discovery.harness_check import SCENARIOS, format_results, run_all


def test_harness_check_all_pass(tmp_path):
    rows = run_all(tmp_path)
    assert len(rows) == len(SCENARIOS) >= 4
    assert all(ok for _, ok, _ in rows), rows


def test_format_results_lists_every_scenario(tmp_path):
    rows = [("dead tool", True, "ok"), ("cost cap", False, "no stop")]
    text = format_results(rows)
    assert "dead tool" in text and "pass" in text and "FAIL" in text


def test_cli_harness_check_exit_0(capsys):
    assert main(["harness-check"]) == 0
    assert "dead tool" in capsys.readouterr().out
