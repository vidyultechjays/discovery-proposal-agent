"""Server additions for the revamped UI: run titles and statuses, client name, review evidence,
downloads, resume, and documents added from a later meeting."""
import json
import threading
import time
from pathlib import Path

import pytest

from frontend import server as S

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests" / "fixtures" / "bundle_basic"


@pytest.fixture
def env(tmp_path, monkeypatch):
    from discovery import tools as T
    from discovery.config import Settings
    monkeypatch.setattr(T, "_search_ddgs", lambda query, max_results: [])
    return Settings(runs_dir=tmp_path / "runs", retry_base_delay=0, max_research_steps=4)


def _paused(settings):
    from discovery.harness_check import script, tool_call
    from discovery.llm import FakeLLM
    from discovery.pipeline import run_engagement
    return run_engagement(FIXTURE, settings, llm=FakeLLM(script(tool_call("list_documents", {}))[:-1]))


def _done(settings):
    from discovery.harness_check import script, tool_call
    from discovery.llm import FakeLLM
    from discovery.pipeline import run_engagement
    return run_engagement(FIXTURE, settings, llm=FakeLLM(script(tool_call("list_documents", {}))), auto_approve=True)


def _stopped(settings, monkeypatch):
    from discovery.harness_check import KNOWN
    from discovery.llm import ChatResult, FakeLLM
    from discovery.pipeline import run_engagement
    monkeypatch.setattr("discovery.pipeline.load_pricing", lambda: {"claude/sonnet": {"in": 3.0, "out": 15.0}})
    s = settings.model_copy(update={"max_run_cost_usd": 2.0})
    return run_engagement(FIXTURE, s, llm=FakeLLM([ChatResult(content=KNOWN.content, tokens_in=1_000_000)]))


# --- run list ---------------------------------------------------------------------------

def test_list_has_title_created_and_documents(env):
    r = _done(env)
    row = {x["id"]: x for x in S.list_runs(env.runs_dir)}[r.run_id]
    assert row["title"] == "bundle_basic" and row["documents"] == ["01-notes.md", "02-email.txt"]
    assert row["created"].startswith("20") and row["status"] == "done"


def test_upload_title_is_client_or_first_document(tmp_path):
    files = [{"name": "Kickoff notes.md", "content": "Hello", "type": "meeting_notes"}]
    bundle = S.save_upload(files, tmp_path / "up", name="upload-20261211-100000-ab12", client="Acme Outdoor")
    assert "client: Acme Outdoor" in (bundle / "manifest.yaml").read_text(encoding="utf-8")
    assert S.bundle_title(bundle) == "Acme Outdoor"
    bundle2 = S.save_upload(files, tmp_path / "up", name="upload-20261211-100001-cd34")
    assert S.bundle_title(bundle2) == "Kickoff notes"


def test_client_name_is_trimmed_and_limited(tmp_path):
    files = [{"name": "a.md", "content": "Hello"}]
    b = S.save_upload(files, tmp_path / "up", name="u1", client="  " + "x" * 300 + "  ")
    import yaml
    assert len(yaml.safe_load((b / "manifest.yaml").read_text(encoding="utf-8"))["client"]) == 120


def test_stopped_run_has_stopped_status_and_reason(env, monkeypatch):
    r = _stopped(env, monkeypatch)
    row = {x["id"]: x for x in S.list_runs(env.runs_dir)}[r.run_id]
    assert row["status"] == "stopped"
    run = S.load_run(env.runs_dir, r.run_id, [])
    assert run["status"] == "stopped" and "cost cap" in run["stopped_reason"]


def test_running_job_marks_run_running(env):
    app = S.App(runs_dir=env.runs_dir, uploads_dir=env.runs_dir / "up", bundle_roots=[], settings=env)
    r = _done(env)
    app._jobs["j1"] = {"job_id": "j1", "bundle": "bundle_basic", "status": "running", "run_id": r.run_id,
                       "error": None, "started": time.time()}
    assert {x["id"]: x["status"] for x in app.list_runs()}[r.run_id] == "running"


# --- review evidence ----------------------------------------------------------------------

def test_review_state_includes_the_evidence(env):
    r = _paused(env)
    st = S.review_state(env.runs_dir, r.run_id)
    assert [o["id"] for o in st["options"]] == ["O1", "O2"]
    assert isinstance(st["known_items"], list) and isinstance(st["unknown_items"], list)
    assert isinstance(st["findings"], list) and st["unknown"] == len(st["unknown_items"])


# --- downloads ----------------------------------------------------------------------------

def test_download_report_and_proposal(env):
    r = _done(env)
    name, ctype, data = S.download(env.runs_dir, r.run_id, "report.md")
    assert name == f"{r.run_id}-report.md" and ctype.startswith("text/markdown") and data.startswith(b"# Discovery")
    assert S.download(env.runs_dir, r.run_id, "proposal.md")[2].startswith(b"# Proposal draft")
    run = S.load_run(env.runs_dir, r.run_id, [])
    assert set(run["files"]) >= {"report.md", "proposal.md", "brief.json"}


@pytest.mark.parametrize("bad", ["trace.jsonl", "../.env", "transcript.jsonl", "checkpoints.sqlite"])
def test_download_only_allowed_files(env, bad):
    r = _done(env)
    with pytest.raises(S.NotFound):
        S.download(env.runs_dir, r.run_id, bad)


# --- resume ---------------------------------------------------------------------------------

def test_resume_stopped_run_from_the_ui(env, monkeypatch):
    from discovery.harness_check import FINDINGS, OPTIONS, PROPOSAL, UNKNOWN, tool_call
    from discovery.llm import FakeLLM
    from discovery.pipeline import resume_engagement
    r = _stopped(env, monkeypatch)
    calls = []

    def fake_resume(run_id, settings, **kw):
        calls.append(kw)
        return resume_engagement(run_id, settings, llm=FakeLLM([UNKNOWN, tool_call("list_documents", {}), FINDINGS,
                                                                OPTIONS]), **kw)
    app = S.App(runs_dir=env.runs_dir, uploads_dir=env.runs_dir / "up", bundle_roots=[],
                settings=env.model_copy(update={"max_run_cost_usd": 2.0}), resume_fn=fake_resume)
    job = app.start_resume(r.run_id, {"max_cost": 50})
    for _ in range(100):
        if app.job(job["job_id"])["status"] != "running":
            break
        time.sleep(0.05)
    assert app.job(job["job_id"])["status"] == "awaiting_review" and calls[0]["max_cost"] == 50.0


def test_resume_refused_for_done_or_bad_cap(env):
    r = _done(env)
    app = S.App(runs_dir=env.runs_dir, uploads_dir=env.runs_dir / "up", bundle_roots=[], settings=env)
    with pytest.raises(S.Busy, match="nothing to resume"):
        app.start_resume(r.run_id, {})
    with pytest.raises(S.UploadError):
        app.start_resume(r.run_id, {"max_cost": "lots"})


# --- documents from a later meeting --------------------------------------------------------

def test_documents_include_added_meeting(env, tmp_path):
    from discovery.harness_check import script, tool_call
    from discovery.llm import FakeLLM
    from discovery.pipeline import add_meeting
    r = _done(env)
    folder = tmp_path / "m2"
    (folder / "docs").mkdir(parents=True)
    (folder / "docs" / "03-meeting2.md").write_text("# Second meeting\n- Budget is 50k\n", encoding="utf-8")
    add_meeting(r.run_id, folder, env, llm=FakeLLM(script(tool_call("list_documents", {}))), auto_approve=True)
    docs = S.load_run(env.runs_dir, r.run_id, [FIXTURE.parent])["documents"]
    assert set(docs) == {"01-notes", "02-email", "03-meeting2"}


# --- HTTP --------------------------------------------------------------------------------------

def test_http_download_and_resume_routes(env):
    import urllib.error
    import urllib.request
    r = _done(env)
    app = S.App(runs_dir=env.runs_dir, uploads_dir=env.runs_dir / "up", bundle_roots=[], settings=env)
    httpd = S.make_server(app, port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        with urllib.request.urlopen(f"{base}/api/runs/{r.run_id}/download/report.md", timeout=5) as resp:
            assert resp.status == 200 and "attachment" in resp.headers["Content-Disposition"]
        req = urllib.request.Request(f"{base}/api/runs/{r.run_id}/resume", data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json"})
        with pytest.raises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(req, timeout=5)
        assert e.value.code == 409
    finally:
        httpd.shutdown()


# --- a failed job leaves its reason in the run, so a reloaded page can show it ------------------

def test_failed_job_reason_survives_reload(env, tmp_path):
    def boom(bundle_dir, settings):
        from discovery.trace import Tracer
        run_dir = settings.runs_dir / "20261211-100000-upload-x"
        Tracer(run_dir, {}).event("extract_known", "retry", reason="502 bad model output")
        raise RuntimeError("extract_known: the model returned malformed output 3 times (502)")
    app = S.App(runs_dir=env.runs_dir, uploads_dir=tmp_path / "up", bundle_roots=[], settings=env, run_fn=boom)
    app._jobs["j"] = {"job_id": "j", "bundle": "upload-x", "status": "running", "run_id": None, "error": None,
                      "started": time.time()}
    app._work("j", tmp_path)
    run = S.load_run(env.runs_dir, "20261211-100000-upload-x", [])
    assert run["status"] == "incomplete" and "malformed output 3 times" in run["error"]
    assert app.job("j")["status"] == "failed"
