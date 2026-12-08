import json
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from frontend import server as S


def write_run(runs: Path, run_id: str, bundle: str, done: bool = True) -> Path:
    d = runs / run_id
    d.mkdir(parents=True)
    events = [
        {"ts": 1.0, "run_id": run_id, "step": "extract_known", "kind": "llm", "model": "m", "tokens_in": 10,
         "tokens_out": 5, "latency_ms": 100, "cost_usd": 0.01},
        {"ts": 2.0, "run_id": run_id, "step": "research", "kind": "tool", "tool": "web_search", "ok": True,
         "latency_ms": 50},
    ]
    (d / "trace.jsonl").write_text("\n".join(json.dumps(e) for e in events) + "\n", encoding="utf-8")
    if done:
        (d / "brief.json").write_text(json.dumps({"bundle": bundle, "known": [], "unknown": []}), encoding="utf-8")
    return d


# --- upload validation ----------------------------------------------------------------

def test_save_upload_writes_bundle_and_manifest(tmp_path):
    files = [{"name": "notes.md", "content": "Line one\nLine two", "type": "meeting_notes", "date": "2026-11-10",
              "author": "A. Person"},
             {"name": "mail.txt", "content": "Hello", "type": "email"}]
    bundle = S.save_upload(files, tmp_path, name="upload-x")
    assert (bundle / "docs" / "notes.md").read_text(encoding="utf-8") == "Line one\nLine two"
    manifest = (bundle / "manifest.yaml").read_text(encoding="utf-8")
    assert "meeting_notes" in manifest and "2026-11-10" in manifest and "mail.txt" in manifest


@pytest.mark.parametrize("files,msg", [
    ([], "at least one"),
    ([{"name": "a.xlsx", "content": "x"}], ".pptx files are supported"),
    ([{"name": "../evil.md", "content": "x"}], "file name"),
    ([{"name": "a.md", "content": "   "}], "empty"),
    ([{"name": "a.md", "content": "x" * (S.MAX_FILE_CHARS + 1)}], "too large"),
    ([{"name": "a.md", "content": "x"}, {"name": "a.md", "content": "y"}], "twice"),
    ([{"name": "a.md", "content": "x"}, {"name": "a.txt", "content": "y"}], "same name"),
    ([{"name": "a.md", "content": "x", "type": "sms"}], "type"),
    ([{"name": f"f{i}.md", "content": "x"} for i in range(S.MAX_FILES + 1)], "at most"),
])
def test_save_upload_rejects_bad_input(tmp_path, files, msg):
    with pytest.raises(S.UploadError, match=msg):
        S.save_upload(files, tmp_path, name="upload-x")
    assert not (tmp_path / "upload-x").exists()


# --- reading runs -----------------------------------------------------------------------

def test_list_runs_newest_first_with_status_and_cost(tmp_path):
    write_run(tmp_path, "20261203-100000-ex01", "ex01")
    write_run(tmp_path, "20261204-100000-upload-1", "upload-1", done=False)
    (tmp_path / "eval-20261203-judge").mkdir()  # not an agent run
    runs = S.list_runs(tmp_path)
    assert [r["id"] for r in runs] == ["20261204-100000-upload-1", "20261203-100000-ex01"]
    assert runs[1]["status"] == "done" and runs[1]["cost_usd"] == 0.01 and runs[1]["bundle"] == "ex01"
    assert runs[0]["status"] == "incomplete"


def test_load_run_includes_brief_trace_and_documents(tmp_path):
    runs, roots = tmp_path / "runs", tmp_path / "bundles"
    write_run(runs, "20261203-100000-ex01", "ex01")
    docs = roots / "ex01" / "docs"
    docs.mkdir(parents=True)
    (docs / "01-notes.md").write_text("first\nsecond", encoding="utf-8")
    run = S.load_run(runs, "20261203-100000-ex01", [roots])
    assert run["brief"]["bundle"] == "ex01" and len(run["trace"]) == 2
    assert run["documents"]["01-notes"]["lines"] == ["first", "second"]
    assert run["totals"] == {"llm_calls": 1, "tool_calls": 1, "tokens": 15, "cost_usd": 0.01}


@pytest.mark.parametrize("bad", ["../secret", "..", "a/b", "20261203-100000-ex01/../../x", ""])
def test_load_run_rejects_path_tricks(tmp_path, bad):
    write_run(tmp_path, "20261203-100000-ex01", "ex01")
    with pytest.raises(S.NotFound):
        S.load_run(tmp_path, bad, [])


# --- HTTP ----------------------------------------------------------------------------------

@pytest.fixture
def app(tmp_path):
    started = threading.Event()

    def fake_run(bundle_dir, settings):
        started.set()
        write_run(settings.runs_dir, f"20261204-120000-{Path(bundle_dir).name}", Path(bundle_dir).name)

    app = S.App(runs_dir=tmp_path / "runs", uploads_dir=tmp_path / "uploads", bundle_roots=[], run_fn=fake_run)
    httpd = S.make_server(app, port=0)
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    yield base, app, started
    httpd.shutdown()


def req(url, data=None, headers=None, method=None):
    h = {"Content-Type": "application/json", **(headers or {})}
    r = urllib.request.Request(url, data=json.dumps(data).encode() if data is not None else None, headers=h,
                               method=method)
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def test_index_page_served(app):
    base, _, _ = app
    code, body = req(base + "/")
    assert code == 200 and "<title>" in body


def test_upload_starts_a_run_that_appears_in_the_list(app):
    base, _, started = app
    code, body = req(base + "/api/upload", {"files": [{"name": "n.md", "content": "hello"}]}, method="POST")
    assert code == 202
    job = json.loads(body)
    assert started.wait(5)
    for _ in range(50):
        code, body = req(f"{base}/api/jobs/{job['job_id']}")
        if json.loads(body)["status"] == "done":
            break
        time.sleep(0.05)
    status = json.loads(body)
    assert status["status"] == "done" and status["run_id"].endswith(job["bundle"])
    code, body = req(base + "/api/runs")
    assert status["run_id"] in [r["id"] for r in json.loads(body)]


def test_upload_rejects_non_json_post(app):
    base, _, _ = app
    code, _ = req(base + "/api/upload", {"files": []}, headers={"Content-Type": "text/plain"}, method="POST")
    assert code == 415


def test_upload_rejects_foreign_host_header(app):
    base, _, _ = app
    code, _ = req(base + "/api/runs", headers={"Host": "evil.example"})
    assert code == 403


def test_bad_upload_returns_400_with_reason(app):
    base, _, _ = app
    code, body = req(base + "/api/upload", {"files": [{"name": "a.xlsx", "content": "x"}]}, method="POST")
    assert code == 400 and ".pptx files are supported" in json.loads(body)["error"]


def test_only_one_run_at_a_time(tmp_path):
    gate = threading.Event()
    app = S.App(runs_dir=tmp_path / "runs", uploads_dir=tmp_path / "up", bundle_roots=[],
                run_fn=lambda b, s: gate.wait(5))
    app.start_job([{"name": "a.md", "content": "x"}])
    with pytest.raises(S.Busy):
        app.start_job([{"name": "b.md", "content": "y"}])
    gate.set()


def test_failed_run_reports_error(tmp_path):
    def boom(b, s):
        raise RuntimeError("model down")

    app = S.App(runs_dir=tmp_path / "runs", uploads_dir=tmp_path / "up", bundle_roots=[], run_fn=boom)
    job = app.start_job([{"name": "a.md", "content": "x"}])
    for _ in range(100):
        if app.job(job["job_id"])["status"] != "running":
            break
        time.sleep(0.02)
    st = app.job(job["job_id"])
    assert st["status"] == "failed" and "model down" in st["error"]


# --- Word uploads ----------------------------------------------------------------------------

def _docx_b64(text_lines):
    import base64

    from tests.test_documents import make_docx, p
    return base64.b64encode(make_docx("".join(p(t) for t in text_lines))).decode()


def test_upload_docx_is_saved_as_binary_and_readable(tmp_path):
    files = [{"name": "rfp.docx", "content_b64": _docx_b64(["Scope", "Launch by March."]), "type": "requirements"}]
    bundle = S.save_upload(files, tmp_path / "up", name="upload-d")
    from discovery.documents import load_bundle
    assert load_bundle(bundle).docs["rfp"].lines == ["Scope", "Launch by March."]


@pytest.mark.parametrize("f,msg", [
    ({"name": "a.docx", "content": "plain text"}, "base64"),
    ({"name": "a.docx", "content_b64": "%%%not base64%%%"}, "base64"),
    ({"name": "a.docx", "content_b64": "aGVsbG8="}, "not a valid Word file"),
    ({"name": "a.md", "content_b64": "aGVsbG8="}, "text"),
])
def test_upload_docx_rejects_bad_payloads(tmp_path, f, msg):
    with pytest.raises(S.UploadError, match=msg):
        S.save_upload([f], tmp_path / "up", name="upload-d")
    assert not (tmp_path / "up" / "upload-d").exists()


def test_upload_docx_size_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(S, "MAX_DOCX_BYTES", 10)
    with pytest.raises(S.UploadError, match="too large"):
        S.save_upload([{"name": "a.docx", "content_b64": _docx_b64(["x"])}], tmp_path / "up", name="upload-d")


def test_load_run_shows_docx_lines(tmp_path):
    import base64
    runs, roots = tmp_path / "runs", tmp_path / "bundles"
    write_run(runs, "20261203-100000-b1", "b1")
    (roots / "b1" / "docs").mkdir(parents=True)
    (roots / "b1" / "docs" / "rfp.docx").write_bytes(base64.b64decode(_docx_b64(["One", "Two"])))
    run = S.load_run(runs, "20261203-100000-b1", [roots])
    assert run["documents"]["rfp"]["lines"] == ["One", "Two"] and run["documents"]["rfp"]["name"] == "rfp.docx"


# --- real-world file names ---------------------------------------------------------------------

@pytest.mark.parametrize("raw,clean", [
    ("Daily Standup - 2026_11_30 10_31 IST - Notes by Gemini (1).docx",
     "Daily Standup - 2026_11_30 10_31 IST - Notes by Gemini (1).docx"),
    ("Q&A, notes [draft] #2.md", "Q_A_ notes _draft_ _2.md"),
    ("Réunion client.txt", "R_union client.txt"),
    ("  .hidden notes.md", "hidden notes.md"),
    ("x" * 200 + ".md", "x" * 96 + ".md"),
])
def test_safe_filename_cleans_instead_of_rejecting(raw, clean):
    assert S.safe_filename(raw) == clean


@pytest.mark.parametrize("raw", ["../evil.md", "a/b.md", r"a\b.md", "C:evil.md", ".md", "", "...md"])
def test_safe_filename_still_refuses_paths_and_empty_names(raw):
    with pytest.raises(S.UploadError, match="file name"):
        S.safe_filename(raw)


def test_upload_with_brackets_in_name_is_saved_under_clean_name(tmp_path):
    bundle = S.save_upload([{"name": "Notes (1).md", "content": "hello"}, {"name": "Notes.md", "content": "hi"}],
                           tmp_path, name="upload-n")
    assert sorted(p.name for p in (bundle / "docs").iterdir()) == ["Notes (1).md", "Notes.md"]
    assert "Notes (1).md" in (bundle / "manifest.yaml").read_text(encoding="utf-8")


def test_names_that_clean_to_the_same_file_are_refused(tmp_path):
    with pytest.raises(S.UploadError, match="twice"):
        S.save_upload([{"name": "a#.md", "content": "x"}, {"name": "a&.md", "content": "y"}], tmp_path, name="u")


def test_early_rejections_never_reset_the_connection(app):
    """Regression: replying before reading the body made Windows reset the socket (~5% of requests)."""
    base, _, _ = app
    url = base + "/api/upload"
    resets = 0
    for i in range(400):
        body = {"files": []} if i % 2 else {"files": [{"name": "a.md", "content": "x" * 2000}]}
        r = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "text/plain"},
                                   method="POST")
        try:
            urllib.request.urlopen(r, timeout=5)
        except urllib.error.HTTPError as e:
            assert e.code == 415
        except (ConnectionError, urllib.error.URLError):
            resets += 1
    assert resets == 0


def _b64(data: bytes) -> str:
    import base64
    return base64.b64encode(data).decode()


def test_upload_pdf_and_pptx_readable(tmp_path):
    from tests.test_documents import make_pdf, make_pptx
    from discovery.documents import load_bundle
    files = [{"name": "deck.pptx", "content_b64": _b64(make_pptx([("Vision", ["AI merchant"], "")])), "type": "deck"},
             {"name": "rfp.pdf", "content_b64": _b64(make_pdf([["Scope: pilot"]])), "type": "requirements"}]
    b = load_bundle(S.save_upload(files, tmp_path / "up", name="upload-p"))
    assert "AI merchant" in b.docs["deck"].lines and "Scope: pilot" in b.docs["rfp"].lines


def test_upload_scanned_pdf_refused(tmp_path):
    from tests.test_documents import make_image_only_pdf
    with pytest.raises(S.UploadError, match="no text layer"):
        S.save_upload([{"name": "scan.pdf", "content_b64": _b64(make_image_only_pdf())}], tmp_path / "up", name="u")


# --- review panel (Week 2) ---------------------------------------------------------------

@pytest.fixture
def paused(tmp_path, monkeypatch):
    """A real run, paused at the review, plus a served app whose review step uses a fake model."""
    from discovery import tools as T
    from discovery.config import Settings
    from discovery.harness_check import PROPOSAL, script, tool_call
    from discovery.llm import FakeLLM
    from discovery.pipeline import resume_engagement, run_engagement
    monkeypatch.setattr(T, "_search_ddgs", lambda query, max_results: [])
    settings = Settings(runs_dir=tmp_path / "runs", retry_base_delay=0, max_research_steps=4)
    turns = script(tool_call("list_documents", {}))[:-1]  # stop before the proposal: the run pauses
    fixture = Path(__file__).resolve().parents[2] / "tests" / "fixtures" / "bundle_basic"
    r = run_engagement(fixture, settings, llm=FakeLLM(turns))
    assert r.awaiting_review
    app = S.App(runs_dir=settings.runs_dir, uploads_dir=tmp_path / "up", bundle_roots=[], settings=settings,
                review_fn=lambda run_id, s, decision: resume_engagement(run_id, s, llm=FakeLLM([PROPOSAL]),
                                                                        decision=decision))
    httpd = S.make_server(app, port=0)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}", r.run_id, settings
    httpd.shutdown()


def test_paused_run_listed_as_awaiting_review(paused):
    base, run_id, _ = paused
    code, body = req(base + "/api/runs")
    assert code == 200 and {r["id"]: r["status"] for r in json.loads(body)}[run_id] == "awaiting_review"
    code, body = req(base + f"/api/runs/{run_id}")
    run = json.loads(body)
    assert run["status"] == "awaiting_review" and [o["id"] for o in run["review"]["options"]] == ["O1", "O2"]


def test_post_review_finishes_the_run(paused):
    base, run_id, settings = paused
    code, body = req(base + f"/api/runs/{run_id}/review", {"action": "drop", "drop": ["O2"], "recommended": "O1"},
                     method="POST")
    assert code == 202
    job_id = json.loads(body)["job_id"]
    for _ in range(50):
        job = json.loads(req(base + f"/api/jobs/{job_id}")[1])
        if job["status"] != "running":
            break
        time.sleep(0.1)
    assert job["status"] == "done", job
    brief = json.loads((settings.runs_dir / run_id / "brief.json").read_text(encoding="utf-8"))
    assert brief["review"] == "approved (dropped O2)" and [o["id"] for o in brief["options"]] == ["O1"]
    code, _ = req(base + f"/api/runs/{run_id}/review", {"action": "approve"}, method="POST")
    assert code == 409


@pytest.mark.parametrize("body", [{"action": "explode"}, {"action": "drop", "drop": ["O9"]}, ["not", "a", "dict"]])
def test_bad_review_body_400(paused, body):
    base, run_id, _ = paused
    code, resp = req(base + f"/api/runs/{run_id}/review", body, method="POST")
    assert code == 400 and json.loads(resp)["error"]


def test_review_rejects_foreign_host(paused):
    base, run_id, _ = paused
    code, _ = req(base + f"/api/runs/{run_id}/review", {"action": "approve"}, method="POST",
                  headers={"Host": "evil.example"})
    assert code == 403


def test_web_runs_no_longer_auto_approve():
    import inspect
    assert "auto_approve=True" not in inspect.getsource(S.App._run)
