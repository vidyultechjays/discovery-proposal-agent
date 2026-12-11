"""Local web UI for the discovery agent: upload documents, start a run, and inspect the brief and trace.

Standard library only. Binds to 127.0.0.1. Run with `uv run python -m frontend` and open http://127.0.0.1:8000.
"""
from __future__ import annotations

import base64
import binascii
import json
import re
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable

import yaml

from discovery.documents import SUPPORTED as SUPPORTED_SUFFIXES
from discovery.documents import (BINARY_READERS, TEXT_SUFFIXES, BundleError, DocFormatError, DocType,
                                 load_bundle)

HERE = Path(__file__).parent
REPO = HERE.parent
MAX_FILES = 10
MAX_FILE_CHARS = 200_000
MAX_DOCX_BYTES = 5_000_000
MAX_BINARY_BYTES = {".docx": MAX_DOCX_BYTES, ".pdf": 10_000_000, ".pptx": 20_000_000}
MAX_BODY_BYTES = 30_000_000
DOC_TYPES = set(DocType.__args__)
_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9 ._()-]")
MAX_STEM_CHARS = 96
MAX_CLIENT_CHARS = 120
DOWNLOADS = {"report.md": "text/markdown; charset=utf-8", "proposal.md": "text/markdown; charset=utf-8",
             "brief.json": "application/json; charset=utf-8"}
STOPPED_EARLY = "not reviewed: stopped early"
_RUN_ID = re.compile(r"^\d{8}-\d{6}-[A-Za-z0-9._-]+$")


class UploadError(ValueError):
    pass


class NotFound(LookupError):
    pass


class Busy(RuntimeError):
    pass


# --- uploads -----------------------------------------------------------------------------

def safe_filename(raw: str) -> str:
    """A file name that's safe on disk: odd characters become "_", paths and empty names are refused."""
    name = str(raw or "").strip()
    if not name or any(sep in name for sep in ("/", "\\", ":")):
        raise UploadError(f"file name not allowed: {name!r} (no folders or drive letters)")
    suffix = Path(name).suffix
    stem = _UNSAFE_CHARS.sub("_", name[: len(name) - len(suffix)]).strip(". ")[:MAX_STEM_CHARS].rstrip(". ")
    if not suffix or not stem:
        raise UploadError(f"file name not allowed: {name!r}")
    return stem + suffix.lower()


def save_upload(files: list[dict], uploads_dir: Path, name: str, client: str | None = None) -> Path:
    """Validate uploaded documents and write them as a bundle folder (docs/ + manifest.yaml). `client` is the
    client company's name (optional): company research uses it, and the run list shows it as the title."""
    if not files:
        raise UploadError("add at least one document")
    if len(files) > MAX_FILES:
        raise UploadError(f"at most {MAX_FILES} documents per run")
    seen_names, seen_stems, manifest, payloads = set(), set(), {}, {}
    for f in files:
        fname = safe_filename(f.get("name", ""))
        suffix = Path(fname).suffix.lower()
        if suffix not in SUPPORTED_SUFFIXES:
            raise UploadError(f"{fname}: only .md, .txt, .docx, .pdf or .pptx files are supported")
        payloads[fname] = _payload(fname, suffix, f)
        if fname.lower() in seen_names:
            raise UploadError(f"{fname}: uploaded twice (or two names that clean up to the same file name)")
        stem = Path(fname).stem.lower()
        if stem in seen_stems:
            raise UploadError(f"{fname}: another file has the same name with a different extension")
        seen_names.add(fname.lower())
        seen_stems.add(stem)
        doc_type = f.get("type") or "other"
        if doc_type not in DOC_TYPES:
            raise UploadError(f"{fname}: unknown document type {doc_type!r}")
        meta = {"type": doc_type}
        for key in ("date", "author"):
            val = str(f.get(key) or "").strip()
            if val:
                meta[key] = val[:120]
        manifest[fname] = meta

    client = str(client or "").strip()[:MAX_CLIENT_CHARS]
    if client:
        manifest = {"client": client, **manifest}
    bundle = uploads_dir / name
    docs = bundle / "docs"
    docs.mkdir(parents=True)
    for fname, data in payloads.items():
        (docs / fname).write_bytes(data)
    (bundle / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False, allow_unicode=True),
                                          encoding="utf-8")
    return bundle


def bundle_title(bundle_dir: Path) -> str:
    """What to call a run: the client's name if given, else (for an upload) its first document, else the folder."""
    bundle_dir = Path(bundle_dir)
    manifest_path = bundle_dir / "manifest.yaml"
    try:
        manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {} if manifest_path.exists() else {}
    except yaml.YAMLError:
        manifest = {}
    if isinstance(manifest.get("client"), str) and manifest["client"].strip():
        return manifest["client"].strip()
    if bundle_dir.name.startswith("upload-"):
        docs = sorted(p for p in (bundle_dir / "docs").glob("*") if p.is_file())
        if docs:
            return docs[0].stem
    return bundle_dir.name


def _payload(fname: str, suffix: str, f: dict) -> bytes:
    """The file's bytes: text files arrive as `content`; Word, PDF and PowerPoint as base64 `content_b64`."""
    if suffix in TEXT_SUFFIXES:
        if "content_b64" in f:
            raise UploadError(f"{fname}: send text files as text, not base64")
        content = f.get("content")
        if not isinstance(content, str) or not content.strip():
            raise UploadError(f"{fname}: file is empty")
        if len(content) > MAX_FILE_CHARS:
            raise UploadError(f"{fname}: too large (max {MAX_FILE_CHARS:,} characters)")
        return content.encode("utf-8")
    b64 = f.get("content_b64")
    if not isinstance(b64, str):
        raise UploadError(f"{fname}: Word, PDF and PowerPoint files must be sent as base64 (content_b64)")
    try:
        data = base64.b64decode(b64, validate=True)
    except (binascii.Error, ValueError):
        raise UploadError(f"{fname}: content_b64 is not valid base64")
    limit = MAX_DOCX_BYTES if suffix == ".docx" else MAX_BINARY_BYTES[suffix]
    if len(data) > limit:
        raise UploadError(f"{fname}: too large (max {limit // 1_000_000} MB)")
    try:
        lines = BINARY_READERS[suffix](data)
    except DocFormatError as e:
        raise UploadError(f"{fname}: {e}")
    if not any(line.strip() for line in lines):
        raise UploadError(f"{fname}: file is empty")
    return data


# --- reading runs --------------------------------------------------------------------------

def _read_trace(run_dir: Path) -> list[dict]:
    path = run_dir / "trace.jsonl"
    if not path.exists():
        return []
    events = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:  # a line still being written
            continue
    return events


def _totals(events: list[dict]) -> dict:
    llm = [e for e in events if e.get("kind") == "llm"]
    return {"llm_calls": len(llm), "tool_calls": sum(e.get("kind") == "tool" for e in events),
            "tokens": sum(e.get("tokens_in", 0) + e.get("tokens_out", 0) for e in llm),
            "cost_usd": round(sum(e.get("cost_usd", 0) for e in llm), 6)}


def _bundle_name(run_id: str) -> str:
    return run_id.split("-", 2)[2]


def _saved_states(runs_dir: Path, run_ids: list[str]) -> dict[str, dict]:
    """Each run's saved state (the checkpointer's latest values), read over one database connection."""
    if not run_ids or not (Path(runs_dir) / "checkpoints.sqlite").exists():
        return {}
    from discovery.pipeline import open_checkpointer
    out = {}
    with open_checkpointer(Path(runs_dir)) as saver:
        for rid in run_ids:
            saved = saver.get_tuple({"configurable": {"thread_id": rid}})
            if saved is not None:
                out[rid] = saved.checkpoint["channel_values"]
    return out


def _review_payload(values: dict) -> dict | None:
    from discovery.pipeline import awaiting_review
    if not values or not awaiting_review(values):
        return None
    dump = lambda xs: [x.model_dump() for x in xs or []]  # noqa: E731
    return {"options": dump(values["options"]), "known": len(values.get("known") or []),
            "unknown": len(values.get("unknown") or []), "known_items": dump(values.get("known")),
            "unknown_items": dump(values.get("unknown")), "findings": dump(values.get("findings"))}


def review_state(runs_dir: Path, run_id: str) -> dict | None:
    """The options waiting for a decision, with the facts, gaps and findings they rest on, if this run is
    paused at the review; else None."""
    return _review_payload(_saved_states(runs_dir, [run_id]).get(run_id, {}))


def _bundle_dirs(values: dict) -> list[Path]:
    return [Path(d) for d in (values.get("bundle_dirs") or ([values["bundle_dir"]] if values.get("bundle_dir") else []))]


def _read_brief(d: Path) -> dict | None:
    try:
        return json.loads((d / "brief.json").read_text(encoding="utf-8")) if (d / "brief.json").exists() else None
    except json.JSONDecodeError:
        return None


def _stopped_reason(brief: dict | None) -> str | None:
    if not brief or brief.get("review") != STOPPED_EARLY:
        return None
    return next((n for n in reversed(brief.get("notes") or []) if n.startswith("stopped:")), "stopped early")


def _status(values: dict, brief: dict | None) -> str:
    """A paused run counts as awaiting review even if an earlier, stopped part of it wrote a brief."""
    if _review_payload(values):
        return "awaiting_review"
    if brief is None:
        return "incomplete"
    return "stopped" if _stopped_reason(brief) else "done"


def _created(run_id: str) -> str:
    d, t = run_id[:8], run_id[9:15]
    return f"{d[:4]}-{d[4:6]}-{d[6:8]} {t[:2]}:{t[2:4]}"


def list_runs(runs_dir: Path) -> list[dict]:
    out = []
    if not runs_dir.is_dir():
        return out
    dirs = [d for d in runs_dir.iterdir() if d.is_dir() and _RUN_ID.match(d.name)]
    states = _saved_states(runs_dir, [d.name for d in dirs])
    for d in dirs:
        events = _read_trace(d)
        brief = _read_brief(d)
        if not events and brief is None:
            continue
        values = states.get(d.name, {})
        dirs_ = _bundle_dirs(values)
        t = _totals(events)
        out.append({"id": d.name, "bundle": (brief or {}).get("bundle") or _bundle_name(d.name),
                    "title": bundle_title(dirs_[0]) if dirs_ else ((brief or {}).get("bundle") or _bundle_name(d.name)),
                    "documents": sorted(p.name for b in dirs_ for p in (b / "docs").glob("*") if p.is_file())
                    if dirs_ else [],
                    "created": _created(d.name), "status": _status(values, brief),
                    "cost_usd": t["cost_usd"], "tokens": t["tokens"]})
    return sorted(out, key=lambda r: r["id"], reverse=True)


def download(runs_dir: Path, run_id: str, name: str) -> tuple[str, str, bytes]:
    """One of the run's result files, for the browser to save. Only the report, proposal and brief."""
    d = _run_dir(runs_dir, run_id)
    if name not in DOWNLOADS or not (d / name).is_file():
        raise NotFound(name)
    return f"{run_id}-{name}", DOWNLOADS[name], (d / name).read_bytes()


def _run_dir(runs_dir: Path, run_id: str) -> Path:
    if not _RUN_ID.match(run_id or ""):
        raise NotFound(run_id)
    d = (runs_dir / run_id).resolve()
    if d.parent != runs_dir.resolve() or not d.is_dir():
        raise NotFound(run_id)
    return d


def _doc_dict(b) -> dict:
    return {d.doc_id: {"name": d.path.name, "type": d.doc_type, "date": d.date or "", "author": d.author or "",
                       "lines": d.lines} for d in b.docs.values()}


def _documents(bundle: str, bundle_roots: list[Path], dirs: list[Path] | None = None) -> dict:
    """The run's source documents, read with the agent's own loader so line numbers match its citations.
    Uses the run's saved bundle folders when there are any (they include documents added later)."""
    if dirs and all((d / "docs").is_dir() for d in dirs):
        from discovery.documents import load_bundles
        try:
            return _doc_dict(load_bundles(dirs, dirs[0].name))
        except BundleError:
            pass
    for root in bundle_roots:
        if not (root / bundle / "docs").is_dir():
            continue
        try:
            b = load_bundle(root / bundle)
        except BundleError:
            return {}
        return {d.doc_id: {"name": d.path.name, "type": d.doc_type, "date": d.date or "", "author": d.author or "",
                           "lines": d.lines} for d in b.docs.values()}
    return {}


def load_run(runs_dir: Path, run_id: str, bundle_roots: list[Path]) -> dict:
    d = _run_dir(runs_dir, run_id)
    brief = _read_brief(d)
    events = _read_trace(d)
    bundle = (brief or {}).get("bundle") or _bundle_name(run_id)
    values = _saved_states(runs_dir, [run_id]).get(run_id, {})
    dirs = _bundle_dirs(values)
    return {"id": run_id, "bundle": bundle, "title": bundle_title(dirs[0]) if dirs else bundle,
            "created": _created(run_id), "status": _status(values, brief), "stopped_reason": _stopped_reason(brief),
            "brief": brief, "review": _review_payload(values), "trace": events, "totals": _totals(events),
            "files": [n for n in DOWNLOADS if (d / n).is_file()],
            "error": next((e.get("error") for e in reversed(events) if e.get("kind") == "error"), None),
            "documents": _documents(bundle, bundle_roots, dirs)}


# --- jobs ------------------------------------------------------------------------------------

class App:
    def __init__(self, runs_dir: Path, uploads_dir: Path, bundle_roots: list[Path],
                 run_fn: Callable | None = None, settings=None, review_fn: Callable | None = None,
                 resume_fn: Callable | None = None):
        self.runs_dir = Path(runs_dir)
        self.uploads_dir = Path(uploads_dir)
        self.bundle_roots = [self.uploads_dir, *bundle_roots]
        self.run_fn = run_fn
        self.review_fn = review_fn
        self.resume_fn = resume_fn
        self.settings = settings
        self._jobs: dict[str, dict] = {}
        self._lock = threading.Lock()

    def _settings(self):
        if self.settings is None:
            from discovery.config import Settings
            return Settings(runs_dir=self.runs_dir)
        return self.settings

    def _run(self, bundle_dir: Path, settings):
        if self.run_fn is not None:
            return self.run_fn(bundle_dir, settings)
        from discovery.pipeline import run_engagement
        return run_engagement(bundle_dir, settings)  # pauses at the review; the Brief tab asks for the decision

    def list_runs(self) -> list[dict]:
        """The run list, with any run a background job is working on marked as running."""
        running = {j["run_id"] for j in self._jobs.values() if j["status"] == "running" and j["run_id"]}
        rows = list_runs(self.runs_dir)
        for r in rows:
            if r["id"] in running:
                r["status"] = "running"
        return rows

    def start_job(self, files: list[dict], client: str | None = None) -> dict:
        with self._lock:
            if any(j["status"] == "running" for j in self._jobs.values()):
                raise Busy("a run is already in progress; wait for it to finish")
            name = f"upload-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
            bundle_dir = save_upload(files, self.uploads_dir, name, client=client)
            job_id = uuid.uuid4().hex[:12]
            self._jobs[job_id] = {"job_id": job_id, "bundle": name, "status": "running", "run_id": None,
                                  "error": None, "started": time.time()}
        threading.Thread(target=self._work, args=(job_id, bundle_dir), daemon=True).start()
        return {"job_id": job_id, "bundle": name}

    def _work(self, job_id: str, bundle_dir: Path):
        job = self._jobs[job_id]
        try:
            result = self._run(bundle_dir, self._settings())
            job["status"] = ("awaiting_review" if getattr(result, "awaiting_review", False)
                             else "stopped" if getattr(result, "stopped_reason", None) else "done")
        except Exception as e:  # shown to the user, who can read the trace for detail
            job["status"] = "failed"
            job["error"] = f"{type(e).__name__}: {e}"
        job["run_id"] = self._find_run(job["bundle"])
        if job["status"] == "failed":
            self._record_failure(job["run_id"], job["error"])

    def start_review(self, run_id: str, body) -> dict:
        """Apply a review decision from the web page and carry the run on in the background."""
        from pydantic import ValidationError

        from discovery.review import ReviewDecision, apply_decision
        _run_dir(self.runs_dir, run_id)  # NotFound for bad ids
        if not isinstance(body, dict):
            raise UploadError("expected a JSON object with an action")
        try:
            decision = ReviewDecision(**{**body, "reviewer": "web"})
        except (ValidationError, TypeError) as e:
            raise UploadError(f"not a valid review decision: {e.errors()[0]['msg'] if hasattr(e, 'errors') else e}")
        state = review_state(self.runs_dir, run_id)
        if state is None:
            raise Busy(f"run {run_id} is not awaiting review")
        from discovery.schemas import Option
        try:
            apply_decision([Option(**o) for o in state["options"]], decision)
        except ValueError as e:
            raise UploadError(str(e))
        with self._lock:
            if any(j["status"] == "running" for j in self._jobs.values()):
                raise Busy("a run is already in progress; wait for it to finish")
            job_id = uuid.uuid4().hex[:12]
            self._jobs[job_id] = {"job_id": job_id, "bundle": _bundle_name(run_id), "status": "running",
                                  "run_id": run_id, "error": None, "started": time.time()}
        threading.Thread(target=self._review_work, args=(job_id, run_id, decision.model_dump()), daemon=True).start()
        return {"job_id": job_id, "run_id": run_id}

    def _review_work(self, job_id: str, run_id: str, decision: dict):
        job = self._jobs[job_id]
        try:
            if self.review_fn is not None:
                result = self.review_fn(run_id, self._settings(), decision)
            else:
                from discovery.pipeline import resume_engagement
                result = resume_engagement(run_id, self._settings(), decision=decision)
            job["status"] = "awaiting_review" if getattr(result, "awaiting_review", False) else "done"
        except Exception as e:  # shown to the user, who can read the trace for detail
            job["status"] = "failed"
            job["error"] = f"{type(e).__name__}: {e}"
            self._record_failure(run_id, job["error"])

    def _record_failure(self, run_id: str | None, error: str) -> None:
        """Write why a background job failed into the run's trace, so the page can still say why after a
        reload or a server restart (the job itself only lives in memory)."""
        if not run_id or not (self.runs_dir / run_id).is_dir():
            return
        line = {"ts": time.time(), "run_id": run_id, "step": "run", "kind": "error", "error": error}
        with (self.runs_dir / run_id / "trace.jsonl").open("a", encoding="utf-8") as f:
            f.write(json.dumps(line) + "\n")

    def start_resume(self, run_id: str, body) -> dict:
        """Carry on a run that stopped on a cap or failed part-way, optionally with a higher cost cap."""
        _run_dir(self.runs_dir, run_id)  # NotFound for bad ids
        body = body if isinstance(body, dict) else {}
        max_cost = body.get("max_cost")
        if max_cost is not None:
            if isinstance(max_cost, bool) or not isinstance(max_cost, (int, float)) or not 0 < max_cost <= 100:
                raise UploadError("max_cost must be a number of US dollars between 0 and 100")
            max_cost = float(max_cost)
        run = load_run(self.runs_dir, run_id, self.bundle_roots)
        if run["status"] not in ("stopped", "incomplete"):
            raise Busy(f"nothing to resume: run {run_id} is {run['status'].replace('_', ' ')}")
        with self._lock:
            if any(j["status"] == "running" for j in self._jobs.values()):
                raise Busy("a run is already in progress; wait for it to finish")
            job_id = uuid.uuid4().hex[:12]
            self._jobs[job_id] = {"job_id": job_id, "bundle": _bundle_name(run_id), "status": "running",
                                  "run_id": run_id, "error": None, "started": time.time()}
        threading.Thread(target=self._resume_work, args=(job_id, run_id, max_cost), daemon=True).start()
        return {"job_id": job_id, "run_id": run_id}

    def _resume_work(self, job_id: str, run_id: str, max_cost: float | None):
        job = self._jobs[job_id]
        try:
            fn = self.resume_fn
            if fn is None:
                from discovery.pipeline import resume_engagement as fn
            result = fn(run_id, self._settings(), max_cost=max_cost)
            job["status"] = ("awaiting_review" if getattr(result, "awaiting_review", False)
                             else "stopped" if getattr(result, "stopped_reason", None) else "done")
        except Exception as e:  # shown to the user, who can read the trace for detail
            job["status"] = "failed"
            job["error"] = f"{type(e).__name__}: {e}"
            self._record_failure(run_id, job["error"])

    def _find_run(self, bundle: str) -> str | None:
        matches = sorted(p.name for p in self.runs_dir.glob(f"*-{bundle}") if p.is_dir()) if self.runs_dir.is_dir() else []
        return matches[-1] if matches else None

    def job(self, job_id: str) -> dict:
        job = self._jobs.get(job_id)
        if job is None:
            raise NotFound(job_id)
        if job["run_id"] is None:
            job["run_id"] = self._find_run(job["bundle"])
        return dict(job)


# --- HTTP --------------------------------------------------------------------------------------

def make_server(app: App, port: int = 8000, host: str = "127.0.0.1") -> ThreadingHTTPServer:
    index = HERE / "index.html"

    class Handler(BaseHTTPRequestHandler):
        server_version = "discovery-ui/0.1"

        def log_message(self, fmt, *args):  # keep the console quiet
            pass

        def _send(self, code: int, body: bytes, ctype: str, extra: dict | None = None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            if ctype.startswith("text/html"):
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                 "script-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
                pass  # the browser went away (a reload or a closed tab); nothing to answer

        def _json(self, code: int, data):
            self._send(code, json.dumps(data, default=str).encode("utf-8"), "application/json; charset=utf-8")

        def _host_ok(self) -> bool:
            port_ = self.server.server_address[1]
            return self.headers.get("Host", "") in {f"127.0.0.1:{port_}", f"localhost:{port_}"}

        def do_GET(self):
            if not self._host_ok():
                return self._json(403, {"error": "forbidden host"})
            path = self.path.split("?", 1)[0]
            try:
                if path == "/":
                    return self._send(200, index.read_bytes(), "text/html; charset=utf-8")
                if path == "/api/runs":
                    return self._json(200, app.list_runs())
                m = re.fullmatch(r"/api/runs/([^/]+)/download/([^/]+)", path)
                if m:
                    fname, ctype, data = download(app.runs_dir, m.group(1), m.group(2))
                    return self._send(200, data, ctype, {"Content-Disposition": f'attachment; filename="{fname}"'})
                if path.startswith("/api/runs/"):
                    return self._json(200, load_run(app.runs_dir, path[len("/api/runs/"):], app.bundle_roots))
                if path.startswith("/api/jobs/"):
                    return self._json(200, app.job(path[len("/api/jobs/"):]))
            except NotFound:
                return self._json(404, {"error": "not found"})
            return self._json(404, {"error": "not found"})

        def do_POST(self):
            # Read the body before any reply: replying with unread data makes Windows reset the connection,
            # and the browser then sees "connection reset" instead of the error message.
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY_BYTES:
                self.close_connection = True
                return self._json(413, {"error": "upload too large"})
            raw = self.rfile.read(length) if length else b""
            if not self._host_ok():
                return self._json(403, {"error": "forbidden host"})
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "send JSON"})
            m = re.fullmatch(r"/api/runs/([^/]+)/(review|resume)", self.path)
            if m:
                start = app.start_review if m.group(2) == "review" else app.start_resume
                try:
                    return self._json(202, start(m.group(1), json.loads(raw or b"{}")))
                except NotFound:
                    return self._json(404, {"error": "not found"})
                except (json.JSONDecodeError, UploadError) as e:
                    return self._json(400, {"error": str(e) or "invalid JSON"})
                except Busy as e:
                    return self._json(409, {"error": str(e)})
            if self.path != "/api/upload":
                return self._json(404, {"error": "not found"})
            try:
                body = json.loads(raw or b"{}")
                files = body.get("files") if isinstance(body, dict) else None
                if not isinstance(files, list) or not all(isinstance(f, dict) for f in files):
                    raise UploadError("expected {\"files\": [...]}")
                client = body.get("client") if isinstance(body.get("client"), str) else None
                return self._json(202, app.start_job(files, client=client))
            except (json.JSONDecodeError, UploadError) as e:
                return self._json(400, {"error": str(e) or "invalid JSON"})
            except Busy as e:
                return self._json(409, {"error": str(e)})

    return ThreadingHTTPServer((host, port), Handler)


def main(port: int = 8000) -> None:
    from discovery.config import load_settings
    settings = load_settings()
    app = App(runs_dir=Path(settings.runs_dir), uploads_dir=Path(settings.runs_dir) / "uploads",
              bundle_roots=[REPO / "evals" / "examples", REPO / "evals" / "cases", REPO / "tests" / "fixtures"],
              settings=settings)
    httpd = make_server(app, port)
    print(f"Discovery agent UI: http://127.0.0.1:{port}  (Ctrl+C to stop)")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
