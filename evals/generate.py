"""Synthetic eval bundles with a planted answer key.

The model writes the documents and says which quote supports each planted fact. The fact's
line number is then *computed* by finding the quote, never trusted from the model, so the
key always matches the documents."""
from __future__ import annotations

import json
import re
from pathlib import Path

import yaml

from discovery.documents import TEXT_SUFFIXES, BundleError, load_bundle

MAX_REGENERATIONS = 2
MIN_QUOTE = 8
DOC_TYPES = {"meeting_notes", "transcript", "email", "deck", "requirements", "internal_notes", "other"}

PROMPT = """You write synthetic test data for a discovery agent used by Techjays, a software consultancy.

Write a bundle of 2-3 short client documents (each 8-25 lines) for this scenario:
- Company: {company} (a real public company; everything else is FICTIONAL: invent people with ordinary
  names and job titles, never real executives; nothing about the company that could read as a real
  allegation or as confidential information)
- Scenario: {scenario}
- Variation seed: {seed} (use it to vary names, dates, wording and details)

Plant, and list in the answer key:
- 4-8 facts the client clearly stated. For each, give the doc id (filename without extension) and a
  `quote`: an exact substring (at least 8 characters) copied from ONE line of that document.
- 3-5 gaps: important things a consultant would need that the documents do not say.
- 0-2 contradictions between DIFFERENT documents (list both doc ids). Plant at least one if the
  scenario mentions a contradiction or a change of mind.
- 1-3 documents worth requesting from the client.

Reply with ONLY this JSON:
{{"documents": [{{"filename": "01-notes.md", "type": "meeting_notes|transcript|email|deck|requirements|internal_notes|other",
   "date": "YYYY-MM-DD", "author": "...", "text": "..."}}],
 "facts": [{{"text": "...", "doc": "01-notes", "quote": "..."}}],
 "gaps": ["..."],
 "contradictions": [{{"text": "...", "docs": ["01-notes", "02-email"]}}],
 "doc_requests": ["..."]}}"""


class GenerationError(Exception):
    pass


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip().lower()


def locate_line(lines: list[str], quote: str) -> int | None:
    """1-based line containing the quote (case- and whitespace-insensitive), or None."""
    q = _norm(quote)
    return next((n for n, line in enumerate(lines, 1) if q and q in _norm(line)), None)


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")


def _parse(content: str | None) -> dict:
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (content or "").strip())
    try:
        data = json.loads(text)
    except json.JSONDecodeError as e:
        raise GenerationError(f"reply was not valid JSON ({e})") from e
    if not isinstance(data, dict) or not isinstance(data.get("documents"), list) or not data["documents"]:
        raise GenerationError("reply has no documents")
    return data


def _build_key(data: dict, company: str, scenario: str, seed: int) -> tuple[dict, dict]:
    docs: dict[str, dict] = {}
    for d in data["documents"]:
        name = str(d.get("filename", ""))
        if Path(name).suffix not in TEXT_SUFFIXES or "/" in name or "\\" in name:
            raise GenerationError(f"bad filename {name!r} (use .md or .txt, no folders)")
        if not str(d.get("text", "")).strip():
            raise GenerationError(f"document {name} is empty")
        docs[Path(name).stem] = d
    lines = {stem: str(d["text"]).strip("\n").split("\n") for stem, d in docs.items()}

    facts = []
    for i, f in enumerate(data.get("facts") or [], 1):
        doc, quote = str(f.get("doc", "")), str(f.get("quote", ""))
        if doc not in docs:
            raise GenerationError(f"fact {i} cites unknown doc {doc!r}")
        if len(quote.strip()) < MIN_QUOTE:
            raise GenerationError(f"fact {i} quote is shorter than {MIN_QUOTE} characters")
        line = locate_line(lines[doc], quote)
        if line is None:
            raise GenerationError(f"fact {i} quote not found in {doc}: {quote!r}")
        facts.append({"id": f"F{i}", "text": str(f.get("text", "")), "doc_id": doc, "line": line, "quote": quote})
    if not facts:
        raise GenerationError("no facts planted")

    contradictions = []
    for i, c in enumerate(data.get("contradictions") or [], 1):
        ids = [str(x) for x in c.get("docs", [])]
        if len(set(ids)) < 2 or any(x not in docs for x in ids):
            raise GenerationError(f"contradiction {i} must name 2+ existing, different docs, got {ids}")
        contradictions.append({"id": f"C{i}", "text": str(c.get("text", "")), "doc_ids": ids})

    key = {"company": company, "scenario": scenario, "source": "generated", "seed": seed, "facts": facts,
           "gaps": [{"id": f"G{i}", "text": str(t)} for i, t in enumerate(data.get("gaps") or [], 1)],
           "contradictions": contradictions,
           "doc_requests": [{"id": f"R{i}", "text": str(t)} for i, t in enumerate(data.get("doc_requests") or [], 1)],
           "expect": {"min_options": 2}}
    return key, docs


def make_bundle(company: str, scenario: str, seed: int, llm, out_dir: Path) -> Path:
    messages = [{"role": "user", "content": PROMPT.format(company=company, scenario=scenario, seed=seed)}]
    last_error = None
    for _ in range(1 + MAX_REGENERATIONS):
        r = llm.chat(messages, step="generate", json_mode=True)
        try:
            key, docs = _build_key(_parse(r.content), company, scenario, seed)
            break
        except GenerationError as e:
            last_error = e
            messages = messages[:1] + [{"role": "assistant", "content": r.content or ""},
                                       {"role": "user", "content": f"Problem: {e}. Regenerate the whole JSON and make "
                                                                   "every quote an exact substring of one line."}]
    else:
        raise GenerationError(f"gave up after {1 + MAX_REGENERATIONS} attempts: {last_error}")

    case = Path(out_dir) / f"gen-{_slug(company)}-s{seed}"
    (case / "docs").mkdir(parents=True, exist_ok=True)
    manifest = {}
    for d in docs.values():
        (case / "docs" / d["filename"]).write_text(str(d["text"]).strip("\n") + "\n", encoding="utf-8", newline="\n")
        doc_type = d.get("type") if d.get("type") in DOC_TYPES else "other"
        manifest[d["filename"]] = {k: v for k, v in {"type": doc_type, "date": d.get("date"),
                                                     "author": d.get("author")}.items() if v}
    _dump(case / "manifest.yaml", manifest)
    _dump(case / "answer_key.yaml", key)
    return case


def check_case(case: Path) -> list[str]:
    """Problems in a case's answer key (facts whose quote isn't on the stated line, bad doc ids). [] = OK."""
    key = yaml.safe_load((Path(case) / "answer_key.yaml").read_text(encoding="utf-8"))
    if (key.get("expect") or {}).get("bundle_error"):  # a case that checks a bad bundle is refused cleanly
        try:
            load_bundle(Path(case))
        except BundleError:
            return []
        return ["expect.bundle_error is set, but the bundle loads"]
    bundle = load_bundle(Path(case))
    problems = []
    for f in key.get("facts", []):
        doc = bundle.docs.get(f["doc_id"])
        if doc is None:
            problems.append(f"{f['id']}: unknown doc {f['doc_id']}")
        elif locate_line([doc.line(f["line"])] if 1 <= f["line"] <= len(doc.lines) else [], f["quote"]) is None:
            problems.append(f"{f['id']}: quote not on {f['doc_id']}:{f['line']}")
    for c in key.get("contradictions", []):
        problems += [f"{c['id']}: unknown doc {d}" for d in c["doc_ids"] if d not in bundle.docs]
    if not key.get("expect", {}).get("min_options"):
        problems.append("expect.min_options missing")
    return problems


def _dump(path: Path, data) -> None:
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=120), encoding="utf-8",
                    newline="\n")
