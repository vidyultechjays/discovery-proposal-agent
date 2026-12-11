"""Document bundles: one engagement's supporting documents, addressable by (doc_id, line)."""
from __future__ import annotations

import io
import re
import zipfile
from pathlib import Path
from xml.etree import ElementTree
from typing import Literal

import yaml
from pydantic import BaseModel

DocType = Literal["meeting_notes", "transcript", "email", "deck", "requirements", "internal_notes", "other"]
TEXT_SUFFIXES = {".md", ".txt"}
BINARY_SUFFIXES = {".docx", ".pdf", ".pptx"}
SUPPORTED = TEXT_SUFFIXES | BINARY_SUFFIXES
_MARKER = re.compile(r"^--- (page (\d+)|slide (\d+)(?::.*)?) ---$")
MAX_DOCX_XML_BYTES = 20_000_000  # uncompressed word/document.xml; guards against zip bombs
_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class BundleError(Exception):
    pass


class DocFormatError(ValueError):
    """A binary document that can't be read (corrupt, unsafe, or no text)."""


class DocxError(DocFormatError):
    pass


def pdf_lines(raw: bytes) -> list[str]:
    """Text of a PDF, with a `--- page N ---` marker line before each page's lines. Text-only PDFs:
    a scanned (image-only) PDF has no text layer and is refused rather than read as empty."""
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError
    try:
        reader = PdfReader(io.BytesIO(raw))
        pages = [(page.extract_text() or "") for page in reader.pages]
    except (PdfReadError, ValueError, KeyError, TypeError) as e:
        raise DocFormatError(f"not a readable PDF ({type(e).__name__})") from e
    if not any(p.strip() for p in pages):
        raise DocFormatError("no text layer (scanned PDF?)")
    lines: list[str] = []
    for n, text in enumerate(pages, 1):
        lines.append(f"--- page {n} ---")
        lines += [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    return lines


def pptx_lines(raw: bytes) -> list[str]:
    """Text of a PowerPoint deck: `--- slide N: <title> ---`, then the text of each shape (one line per
    paragraph, tables as `cell | cell`), then the speaker notes as `notes: ...` lines."""
    from pptx import Presentation
    try:
        prs = Presentation(io.BytesIO(raw))
    except Exception as e:  # python-pptx raises several types for a broken zip/XML
        raise DocFormatError(f"not a readable PowerPoint file ({type(e).__name__})") from e
    lines: list[str] = []
    for n, slide in enumerate(prs.slides, 1):
        title_shape = slide.shapes.title
        title = title_shape.text_frame.text.strip() if title_shape is not None and title_shape.has_text_frame else ""
        lines.append(f"--- slide {n}: {title} ---" if title else f"--- slide {n} ---")
        for shape in slide.shapes:
            if title_shape is not None and shape.shape_id == title_shape.shape_id:
                continue
            if shape.has_text_frame:
                lines += [p.text.strip() for p in shape.text_frame.paragraphs if p.text.strip()]
            elif getattr(shape, "has_table", False) and shape.has_table:
                lines += [" | ".join(c.text.strip() for c in row.cells) for row in shape.table.rows]
        if slide.has_notes_slide:
            notes = slide.notes_slide.notes_text_frame.text if slide.notes_slide.notes_text_frame else ""
            lines += [f"notes: {ln.strip()}" for ln in notes.splitlines() if ln.strip()]
    return lines


BINARY_READERS = {".docx": lambda raw: docx_lines(raw), ".pdf": pdf_lines, ".pptx": pptx_lines}


def docx_lines(raw: bytes) -> list[str]:
    """Body text of a Word .docx, one line per paragraph and one per table row ("cell | cell").

    Tracked insertions are kept and deletions dropped (the document as it would read if accepted).
    Headers, footers, footnotes, comments and images are not read.
    """
    try:
        with zipfile.ZipFile(io.BytesIO(raw)) as z:
            info = z.getinfo("word/document.xml")
            if info.file_size > MAX_DOCX_XML_BYTES:
                raise DocxError(f"too large ({info.file_size:,} bytes of text XML)")
            xml = z.read(info)
    except (zipfile.BadZipFile, KeyError):
        raise DocxError("not a valid Word file (.docx)")
    if b"<!DOCTYPE" in xml[:4096].upper():
        raise DocxError("not a valid Word file (unexpected DOCTYPE)")
    try:
        root = ElementTree.fromstring(xml)
    except ElementTree.ParseError:
        raise DocxError("not a valid Word file (unreadable XML)")
    body = root.find(f"{_W}body")
    if body is None:
        raise DocxError("not a valid Word file (no body)")

    def para_lines(p) -> list[str]:
        parts: list[str] = []
        for el in p.iter():
            if el.tag == f"{_W}t":
                parts.append(el.text or "")
            elif el.tag == f"{_W}tab":
                parts.append("\t")
            elif el.tag in (f"{_W}br", f"{_W}cr"):
                parts.append("\n")
        return "".join(parts).split("\n")

    lines: list[str] = []

    def walk(parent) -> None:
        for block in parent:
            if block.tag == f"{_W}p":
                lines.extend(para_lines(block))
            elif block.tag == f"{_W}tbl":
                table(block)
            elif block.tag != f"{_W}sectPr":
                walk(block)  # content controls (w:sdt), custom XML and similar wrappers

    def table(block) -> None:
        for row in block.iter(f"{_W}tr"):
            cells = []
            for tc in row.findall(f"{_W}tc"):
                text = " ".join(" ".join(para_lines(p)) for p in tc.iter(f"{_W}p"))
                cells.append(" ".join(text.split()))  # one line per row: collapse cell whitespace
            lines.append(" | ".join(cells))

    walk(body)
    while lines and not lines[-1].strip():
        lines.pop()
    return lines


class Document(BaseModel):
    doc_id: str
    path: Path
    doc_type: DocType = "other"
    date: str | None = None
    author: str | None = None
    lines: list[str]

    def line(self, n: int) -> str:
        """1-indexed line."""
        return self.lines[n - 1]


class Bundle(BaseModel):
    name: str
    docs: dict[str, Document]
    client: str | None = None  # the client company, from manifest.yaml's top-level `client:`
    warnings: list[str] = []

    def locator(self, doc_id: str, line: int) -> str | None:
        """The page or slide a line is on ("p.3", "slide 5"), from the nearest marker above it."""
        doc = self.docs.get(doc_id)
        if doc is None:
            return None
        for text in reversed(doc.lines[:max(line, 0)]):
            m = _MARKER.match(text)
            if m:
                return f"p.{m.group(2)}" if m.group(2) else f"slide {m.group(3)}"
        return None

    def read_lines(self, doc_id: str, start: int, end: int) -> str:
        doc = self.docs[doc_id]  # KeyError for unknown doc
        lo, hi = max(start, 1), min(end, len(doc.lines))
        return "\n".join(f"{n}: {doc.line(n)}" for n in range(lo, hi + 1))


def load_bundles(dirs: list[Path], name: str) -> Bundle:
    """Several bundle folders as one engagement (a later meeting's documents added to the first ones).
    Document ids must stay unique, so a citation always points at one document."""
    docs: dict[str, Document] = {}
    warnings: list[str] = []
    client = None
    for d in dirs:
        b = load_bundle(Path(d))
        for doc_id, doc in b.docs.items():
            if doc_id in docs:
                raise BundleError(f"{doc_id}: a document with this id is already in this engagement; rename the file")
            docs[doc_id] = doc
        warnings += b.warnings
        client = client or b.client
    return Bundle(name=name, docs=docs, warnings=warnings, client=client)


def load_bundle(path: Path) -> Bundle:
    path = Path(path)
    docs_dir = path / "docs"
    if not path.is_dir():
        raise BundleError(f"bundle folder not found: {path}")
    if not docs_dir.is_dir():
        raise BundleError(f"no docs/ folder in {path}: put the documents in {docs_dir}")
    manifest_path = path / "manifest.yaml"
    manifest = yaml.safe_load(manifest_path.read_text(encoding="utf-8")) or {} if manifest_path.exists() else {}
    docs: dict[str, Document] = {}
    warnings: list[str] = []
    for f in sorted(docs_dir.iterdir()) if docs_dir.is_dir() else []:
        if not f.is_file():
            continue
        if f.suffix.lower() not in SUPPORTED:
            warnings.append(f"{f.name}: unsupported format, skipped")
            continue
        raw = f.read_bytes()
        if f.suffix.lower() in BINARY_READERS:
            try:
                lines = BINARY_READERS[f.suffix.lower()](raw)
            except DocFormatError as e:
                warnings.append(f"{f.name}: {e}, skipped")
                continue
        else:
            try:
                text = raw.decode("utf-8")
            except UnicodeDecodeError:
                text = raw.decode("utf-8", errors="replace")
                warnings.append(f"{f.name}: not valid UTF-8, undecodable bytes replaced")
            lines = text.splitlines()
        if not any(line.strip() for line in lines):
            warnings.append(f"{f.name}: empty, skipped")
            continue
        meta = manifest.get(f.name) or {}
        docs[f.stem] = Document(
            doc_id=f.stem,
            path=f,
            doc_type=meta.get("type", "other"),
            date=str(meta["date"]) if meta.get("date") else None,
            author=meta.get("author"),
            lines=lines,
        )
    if not docs:
        raise BundleError(f"no supported documents in {docs_dir}")
    client = manifest.get("client") if isinstance(manifest.get("client"), str) else None
    return Bundle(name=path.name, docs=docs, warnings=warnings, client=client)
