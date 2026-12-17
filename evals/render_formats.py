"""Render existing text eval cases as PDF / PowerPoint cases, to check that recall holds when the same
content arrives in those formats. Needs the dev dependency fpdf2 (PDF) and python-pptx.

    uv run python -m evals.render_formats

writes evals/examples/ex12-pdf (ex02's notes as a PDF) and ex13-pptx (ex03's requirements as a deck).
The answer key's line numbers are recomputed by finding each quote in the rendered document's lines."""
from __future__ import annotations

import io
import shutil
from pathlib import Path

import yaml

from discovery.documents import pdf_lines, pptx_lines
from evals.generate import check_case, locate_line

EXAMPLES = Path("evals/examples")
# The PDF core fonts are Latin-1 only, so typographic characters become plain ones (in quotes too).
PLAIN = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-",
                       "…": "...", " ": " "})


def to_pdf(lines: list[str]) -> bytes:
    from fpdf import FPDF
    pdf = FPDF(orientation="L")
    pdf.set_font("helvetica", size=9)
    pdf.add_page()
    for line in lines:
        pdf.cell(0, 6, line.translate(PLAIN) or " ", new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def to_pptx(lines: list[str]) -> bytes:
    """One slide per heading (a line starting with #); the lines under it become the slide's bullets."""
    from pptx import Presentation
    prs = Presentation()
    slides: list[tuple[str, list[str]]] = []
    for line in lines:
        if line.startswith("#") or not slides:
            slides.append((line.lstrip("# ").strip() or "Notes", []))
            if line.startswith("#"):
                continue
        if line.strip():
            slides[-1][1].append(line.lstrip("-* ").strip())
    for title, bullets in slides:
        s = prs.slides.add_slide(prs.slide_layouts[1])
        s.shapes.title.text = title
        body = s.placeholders[1].text_frame
        body.text = bullets[0] if bullets else ""
        for b in bullets[1:]:
            body.add_paragraph().text = b
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def render_case(src: str, dst: str, doc_file: str, fmt: str, doc_type: str) -> Path:
    src_dir, dst_dir = EXAMPLES / src, EXAMPLES / dst
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)
    doc = dst_dir / "docs" / doc_file
    lines = doc.read_text(encoding="utf-8").splitlines()
    data = to_pdf(lines) if fmt == "pdf" else to_pptx(lines)
    new_lines = pdf_lines(data) if fmt == "pdf" else pptx_lines(data)
    doc.unlink()
    new_name = doc.with_suffix("." + fmt).name
    (dst_dir / "docs" / new_name).write_bytes(data)

    manifest = yaml.safe_load((dst_dir / "manifest.yaml").read_text(encoding="utf-8")) or {}
    meta = manifest.pop(doc_file, {})
    manifest[new_name] = {**meta, "type": doc_type}
    (dst_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    key = yaml.safe_load((dst_dir / "answer_key.yaml").read_text(encoding="utf-8"))
    stem = doc.stem
    for f in key.get("facts", []):
        if f["doc_id"] != stem:
            continue
        f["quote"] = f["quote"].translate(PLAIN)
        line = locate_line(new_lines, f["quote"])
        if line is None:
            raise SystemExit(f"{dst}: quote not found after rendering: {f['quote']!r}")
        f["line"] = line
    key["scenario"] = f"{key.get('scenario', '')} (rendered: {doc_file} as {fmt.upper()})"
    key["source"] = "rendered"
    (dst_dir / "answer_key.yaml").write_text(yaml.safe_dump(key, sort_keys=False, allow_unicode=True, width=120),
                                             encoding="utf-8")
    problems = check_case(dst_dir)
    if problems:
        raise SystemExit(f"{dst}: {problems}")
    return dst_dir


def corrupt_case(src: str, dst: str) -> Path:
    """Week 3 edge case: the same documents plus a PDF with broken bytes and an empty Word file. The agent must
    keep going on the readable documents and report both bad files as input warnings."""
    src_dir, dst_dir = EXAMPLES / src, EXAMPLES / dst
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    shutil.copytree(src_dir, dst_dir)
    (dst_dir / "docs" / "03-scan.pdf").write_bytes(b"%PDF-1.4\n%\xe2\xe3 this file was truncated in transit \x00\x01")
    (dst_dir / "docs" / "04-blank.docx").write_bytes(b"")
    manifest = yaml.safe_load((dst_dir / "manifest.yaml").read_text(encoding="utf-8")) or {}
    manifest["03-scan.pdf"] = {"type": "other"}
    manifest["04-blank.docx"] = {"type": "requirements"}
    (dst_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    key = yaml.safe_load((dst_dir / "answer_key.yaml").read_text(encoding="utf-8"))
    key["scenario"] = f"{key.get('scenario', '')} (plus a corrupt PDF and an empty Word file)"
    key["source"] = "hand-written"
    key.setdefault("expect", {})["min_input_warnings"] = 2
    (dst_dir / "answer_key.yaml").write_text(yaml.safe_dump(key, sort_keys=False, allow_unicode=True, width=120),
                                             encoding="utf-8")
    return dst_dir


def empty_case(dst: str) -> Path:
    """Week 3 edge case: a bundle whose only documents are empty. It must be refused with a clear message."""
    dst_dir = EXAMPLES / dst
    if dst_dir.exists():
        shutil.rmtree(dst_dir)
    (dst_dir / "docs").mkdir(parents=True)
    (dst_dir / "docs" / "01-notes.md").write_text("\n", encoding="utf-8")
    (dst_dir / "docs" / "02-email.txt").write_text("", encoding="utf-8")
    (dst_dir / "manifest.yaml").write_text(yaml.safe_dump({"01-notes.md": {"type": "meeting_notes"},
                                                           "02-email.txt": {"type": "email"}}), encoding="utf-8")
    key = {"company": "Gap", "scenario": "Both uploaded documents are empty (a failed export).",
           "source": "hand-written", "facts": [], "gaps": [], "contradictions": [], "doc_requests": [],
           "expect": {"min_options": 0, "bundle_error": True}}
    (dst_dir / "answer_key.yaml").write_text(yaml.safe_dump(key, sort_keys=False), encoding="utf-8")
    return dst_dir


def main() -> None:
    print(render_case("ex02-b2b-vs-consumer", "ex12-pdf", "01-notes.md", "pdf", "meeting_notes"))
    print(render_case("ex03-supplier-onboarding", "ex13-pptx", "02-requirements.md", "pptx", "deck"))
    # Week 3 edge and adversarial cases
    print(render_case("ex05-injected-instruction", "ex14-injection-pdf", "02-background.md", "pdf", "other"))
    print(corrupt_case("ex03-supplier-onboarding", "ex15-corrupt-files"))
    print(empty_case("ex16-empty-bundle"))


if __name__ == "__main__":
    main()
