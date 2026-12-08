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


def save_upload(files: list[dict], uploads_dir: Path, name: str) -> Path:
    """Validate uploaded documents and write them as a bundle folder (docs/ + manifest.yaml)."""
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

    bundle = uploads_dir / name
    docs = bundle / "docs"
    docs.mkdir(parents=True)
    for fname, data in payloads.items():
        (docs / fname).write_bytes(data)
    (bundle / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return bundle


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


def list_runs(runs_dir: Path) -> list[dict]:
    out = []
    if not runs_dir.is_dir():
        return out
    for d in runs_dir.iterdir():
        if not d.is_dir() or not _RUN_ID.match(d.name):
            continue
        events = _read_trace(d)
        if not events and not (d / "brief.json").exists():
            continue
        t = _totals(events)
        out.append({"id": d.name, "bundle": _bundle_name(d.name),
                    "status": "done" if (d / "brief.json").exists() else "incomplete",
                    "cost_usd": t["cost_usd"], "tokens": t["tokens"]})
    return sorted(out, key=lambda r: r["id"], reverse=True)


def _run_dir(runs_dir: Path, run_id: str) -> Path:
    if not _RUN_ID.match(run_id or ""):
        raise NotFound(run_id)
    d = (runs_dir / run_id).resolve()
    if d.parent != runs_dir.resolve() or not d.is_dir():
        raise NotFound(run_id)
    return d


def _documents(bundle: str, bundle_roots: list[Path]) -> dict:
    """The run's source documents, read with the agent's own loader so line numbers match its citations."""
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
    brief_path = d / "brief.json"
    brief = json.loads(brief_path.read_text(encoding="utf-8")) if brief_path.exists() else None
    events = _read_trace(d)
    bundle = (brief or {}).get("bundle") or _bundle_name(run_id)
    return {"id": run_id, "bundle": bundle, "status": "done" if brief else "incomplete", "brief": brief,
            "trace": events, "totals": _totals(events), "documents": _documents(bundle, bundle_roots)}


# --- jobs ------------------------------------------------------------------------------------

class App:
    def __init__(self, runs_dir: Path, uploads_dir: Path, bundle_roots: list[Path],
                 run_fn: Callable | None = None, settings=None):
        self.runs_dir = Path(runs_dir)
        self.uploads_dir = Path(uploads_dir)
        self.bundle_roots = [self.uploads_dir, *bundle_roots]
        self.run_fn = run_fn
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
        # A background thread has no terminal to ask in; the brief says "auto-approved (no reviewer)".
        return run_engagement(bundle_dir, settings, auto_approve=True)

    def start_job(self, files: list[dict]) -> dict:
        with self._lock:
            if any(j["status"] == "running" for j in self._jobs.values()):
                raise Busy("a run is already in progress; wait for it to finish")
            name = f"upload-{time.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
            bundle_dir = save_upload(files, self.uploads_dir, name)
            job_id = uuid.uuid4().hex[:12]
            self._jobs[job_id] = {"job_id": job_id, "bundle": name, "status": "running", "run_id": None,
                                  "error": None, "started": time.time()}
        threading.Thread(target=self._work, args=(job_id, bundle_dir), daemon=True).start()
        return {"job_id": job_id, "bundle": name}

    def _work(self, job_id: str, bundle_dir: Path):
        job = self._jobs[job_id]
        try:
            self._run(bundle_dir, self._settings())
            job["status"] = "done"
        except Exception as e:  # shown to the user, who can read the trace for detail
            job["status"] = "failed"
            job["error"] = f"{type(e).__name__}: {e}"
        job["run_id"] = self._find_run(job["bundle"])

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

        def _send(self, code: int, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Cache-Control", "no-store")
            if ctype.startswith("text/html"):
                self.send_header("Content-Security-Policy",
                                 "default-src 'self'; style-src 'self' 'unsafe-inline'; "
                                 "script-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'")
            self.end_headers()
            self.wfile.write(body)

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
                    return self._json(200, list_runs(app.runs_dir))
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
            if self.path != "/api/upload":
                return self._json(404, {"error": "not found"})
            if not self.headers.get("Content-Type", "").startswith("application/json"):
                return self._json(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, {"error": "send JSON"})
            try:
                body = json.loads(raw or b"{}")
                files = body.get("files") if isinstance(body, dict) else None
                if not isinstance(files, list) or not all(isinstance(f, dict) for f in files):
                    raise UploadError("expected {\"files\": [...]}")
                return self._json(202, app.start_job(files))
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
