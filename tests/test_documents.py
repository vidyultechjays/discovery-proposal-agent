from pathlib import Path

import pytest

from discovery.documents import BundleError, load_bundle

FIXTURE = Path(__file__).parent / "fixtures" / "bundle_basic"


def _bundle(tmp_path, files: dict[str, bytes]):
    (tmp_path / "docs").mkdir()
    for name, data in files.items():
        (tmp_path / "docs" / name).write_bytes(data)
    return tmp_path


def test_loads_md_and_txt_with_ids():
    b = load_bundle(FIXTURE)
    assert set(b.docs) == {"01-notes", "02-email"}
    assert b.docs["02-email"].doc_type == "email"
    assert b.docs["02-email"].date == "2026-11-20"
    assert b.docs["01-notes"].doc_type == "other"


def test_read_lines_numbers_and_clamps():
    b = load_bundle(FIXTURE)
    out = b.read_lines("01-notes", 0, 999)
    assert out.startswith("1: ")
    assert len(out.splitlines()) == len(b.docs["01-notes"].lines)


def test_read_lines_unknown_doc_raises():
    with pytest.raises(KeyError):
        load_bundle(FIXTURE).read_lines("nope", 1, 2)


def test_line_is_one_indexed():
    d = load_bundle(FIXTURE).docs["01-notes"]
    assert d.line(1).startswith("# Discovery call notes")


def test_missing_bundle_folder_says_so(tmp_path):
    with pytest.raises(BundleError, match="bundle folder not found"):
        load_bundle(tmp_path / "no-such-case")


def test_bundle_without_docs_folder_says_where_documents_go(tmp_path):
    with pytest.raises(BundleError, match="no docs/ folder"):
        load_bundle(tmp_path)


def test_empty_bundle_raises(tmp_path):
    (tmp_path / "docs").mkdir()
    with pytest.raises(BundleError, match="no supported documents"):
        load_bundle(tmp_path)


def test_empty_file_skipped_with_warning(tmp_path):
    b = load_bundle(_bundle(tmp_path, {"a.md": b"hello\n", "empty.md": b""}))
    assert "empty" not in b.docs
    assert any("empty.md" in w for w in b.warnings)


def test_non_utf8_replaced_with_warning(tmp_path):
    b = load_bundle(_bundle(tmp_path, {"bad.txt": b"\xff\xfeabc\n"}))
    assert "bad" in b.docs
    assert any("bad.txt" in w for w in b.warnings)


def test_unsupported_extension_ignored_with_warning(tmp_path):
    b = load_bundle(_bundle(tmp_path, {"a.md": b"hi\n", "deck.pdf": b"%PDF"}))
    assert "deck" not in b.docs
    assert any("deck.pdf" in w for w in b.warnings)


# --- Word (.docx) ----------------------------------------------------------------------

W = 'xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'


def make_docx(body_xml: str, extra: dict[str, bytes] | None = None) -> bytes:
    """A minimal .docx: a zip holding word/document.xml."""
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("[Content_Types].xml", "<Types/>")
        z.writestr("word/document.xml", f'<?xml version="1.0"?><w:document {W}><w:body>{body_xml}</w:body></w:document>')
        for name, data in (extra or {}).items():
            z.writestr(name, data)
    return buf.getvalue()


def p(*runs: str) -> str:
    return "<w:p>" + "".join(f"<w:r><w:t xml:space=\"preserve\">{r}</w:t></w:r>" for r in runs) + "</w:p>"


def test_docx_paragraphs_become_numbered_lines(tmp_path):
    body = p("Requirements") + p("Launch by ", "March 2027.") + "<w:p/>" + p("Budget: TBD")
    b = load_bundle(_bundle(tmp_path, {"03-rfp.docx": make_docx(body)}))
    d = b.docs["03-rfp"]
    assert d.lines == ["Requirements", "Launch by March 2027.", "", "Budget: TBD"]
    assert b.read_lines("03-rfp", 2, 2) == "2: Launch by March 2027."


def test_docx_tables_become_one_line_per_row(tmp_path):
    def cell(t):
        return f"<w:tc>{p(t)}</w:tc>"
    table = ("<w:tbl><w:tr>" + cell("Item") + cell("Owner") + "</w:tr><w:tr>" + cell("SSO") + cell("IT")
             + "</w:tr></w:tbl>")
    b = load_bundle(_bundle(tmp_path, {"t.docx": make_docx(p("Before") + table + p("After"))}))
    assert b.docs["t"].lines == ["Before", "Item | Owner", "SSO | IT", "After"]


def test_docx_tabs_breaks_and_tracked_changes(tmp_path):
    body = ("<w:p><w:r><w:t>A</w:t><w:tab/><w:t>B</w:t><w:br/><w:t>C</w:t></w:r></w:p>"
            "<w:p><w:ins><w:r><w:t>kept insert</w:t></w:r></w:ins>"
            "<w:del><w:r><w:delText>deleted text</w:delText></w:r></w:del></w:p>")
    b = load_bundle(_bundle(tmp_path, {"x.docx": make_docx(body)}))
    assert b.docs["x"].lines == ["A\tB", "C", "kept insert"]


@pytest.mark.parametrize("data,why", [
    (b"not a zip at all", "not a valid Word file"),
    (make_docx("").replace(b"word/document.xml", b"word/other00000.xml"), "not a valid Word file"),
])
def test_bad_docx_skipped_with_warning(tmp_path, data, why):
    b = load_bundle(_bundle(tmp_path, {"a.md": b"hi\n", "bad.docx": data}))
    assert "bad" not in b.docs
    assert any("bad.docx" in w and why in w for w in b.warnings)


def test_docx_with_doctype_is_refused(tmp_path):
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("word/document.xml", '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "aaaa">]>'
                                        f'<w:document {W}><w:body>{p("&a;")}</w:body></w:document>')
    b = load_bundle(_bundle(tmp_path, {"a.md": b"hi\n", "evil.docx": buf.getvalue()}))
    assert "evil" not in b.docs and any("evil.docx" in w for w in b.warnings)


def test_docx_text_too_large_is_refused(tmp_path, monkeypatch):
    import discovery.documents as D
    monkeypatch.setattr(D, "MAX_DOCX_XML_BYTES", 200)
    b = load_bundle(_bundle(tmp_path, {"a.md": b"hi\n", "big.docx": make_docx(p("x" * 500))}))
    assert "big" not in b.docs and any("big.docx" in w and "too large" in w for w in b.warnings)


def test_empty_docx_skipped(tmp_path):
    b = load_bundle(_bundle(tmp_path, {"a.md": b"hi\n", "blank.docx": make_docx("<w:p/>")}))
    assert "blank" not in b.docs and any("blank.docx" in w and "empty" in w for w in b.warnings)


def test_old_doc_format_is_unsupported(tmp_path):
    b = load_bundle(_bundle(tmp_path, {"a.md": b"hi\n", "old.doc": b"\xd0\xcf\x11\xe0"}))
    assert "old" not in b.docs and any("old.doc" in w and "unsupported" in w for w in b.warnings)


def test_docx_reads_text_inside_content_controls(tmp_path):
    body = p("Intro") + f"<w:sdt><w:sdtContent>{p('Inside a control')}</w:sdtContent></w:sdt>" + p("End")
    b = load_bundle(_bundle(tmp_path, {"c.docx": make_docx(body)}))
    assert b.docs["c"].lines == ["Intro", "Inside a control", "End"]


# --- PDF and PowerPoint (.pptx) --------------------------------------------------------

def make_pdf(pages: list[list[str]]) -> bytes:
    from fpdf import FPDF
    pdf = FPDF()
    pdf.set_font("helvetica", size=12)
    for lines in pages:
        pdf.add_page()
        for line in lines:
            pdf.cell(0, 10, line, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def make_image_only_pdf() -> bytes:
    from fpdf import FPDF
    pdf = FPDF()
    pdf.add_page()
    pdf.rect(10, 10, 50, 50, style="F")  # a drawing, no text layer
    return bytes(pdf.output())


def make_pptx(slides: list[tuple[str, list[str], str]]) -> bytes:
    import io

    from pptx import Presentation
    prs = Presentation()
    for title, bullets, notes in slides:
        s = prs.slides.add_slide(prs.slide_layouts[1])
        s.shapes.title.text = title
        body = s.placeholders[1].text_frame
        body.text = bullets[0]
        for b in bullets[1:]:
            body.add_paragraph().text = b
        if notes:
            s.notes_slide.notes_text_frame.text = notes
    buf = io.BytesIO()
    prs.save(buf)
    return buf.getvalue()


def test_pdf_pages_become_marked_lines(tmp_path):
    data = make_pdf([["Discovery notes", "Budget is 50k"], ["Launch in March"]])
    b = load_bundle(_bundle(tmp_path, {"04-deck.pdf": data}))
    lines = b.docs["04-deck"].lines
    assert lines[0] == "--- page 1 ---" and "--- page 2 ---" in lines
    assert lines.index("--- page 2 ---") > lines.index("Budget is 50k")
    assert "Launch in March" in lines


def test_image_only_pdf_skipped_with_warning(tmp_path):
    b = load_bundle(_bundle(tmp_path, {"a.md": b"hi\n", "scan.pdf": make_image_only_pdf()}))
    assert "scan" not in b.docs
    assert any("scan.pdf: no text layer (scanned PDF?), skipped" == w for w in b.warnings)


def test_corrupt_pdf_skipped_with_warning(tmp_path):
    b = load_bundle(_bundle(tmp_path, {"a.md": b"hi\n", "bad.pdf": b"%PDF-1.4 garbage"}))
    assert "bad" not in b.docs and any(w.startswith("bad.pdf:") for w in b.warnings)


def test_pptx_slides_titles_bullets_notes(tmp_path):
    data = make_pptx([("Vision", ["AI merchant", "Pilot in Q2"], "Speaker said budget is open"),
                      ("Timeline", ["Kickoff January"], "")])
    b = load_bundle(_bundle(tmp_path, {"05-pitch.pptx": data}))
    lines = b.docs["05-pitch"].lines
    assert lines[0] == "--- slide 1: Vision ---"
    assert "AI merchant" in lines and "Pilot in Q2" in lines
    assert "notes: Speaker said budget is open" in lines
    assert "--- slide 2: Timeline ---" in lines and "Kickoff January" in lines
    assert "Vision" not in lines[1:]  # the title is in the marker, not repeated


def test_locator_finds_page_and_slide(tmp_path):
    b = load_bundle(_bundle(tmp_path, {
        "d.pdf": make_pdf([["one"], ["two"]]), "s.pptx": make_pptx([("T", ["x"], ""), ("U", ["y"], "")]),
        "n.md": b"plain\n"}))
    pdf = b.docs["d"].lines
    assert b.locator("d", pdf.index("two") + 1) == "p.2"
    assert b.locator("d", pdf.index("one") + 1) == "p.1"
    assert b.locator("s", b.docs["s"].lines.index("y") + 1) == "slide 2"
    assert b.locator("n", 1) is None


def test_citation_to_pdf_line_validates(tmp_path):
    from discovery.citations import validate_citation
    from discovery.schemas import Citation
    b = load_bundle(_bundle(tmp_path, {"d.pdf": make_pdf([["Budget is 50k for the pilot"]])}))
    n = b.docs["d"].lines.index("Budget is 50k for the pilot") + 1
    assert validate_citation(b, Citation(doc_id="d", line=n, quote="Budget is 50k"))[0]


def test_report_shows_page_next_to_citation(tmp_path):
    from discovery.schemas import Brief, Citation, KnownItem
    from discovery.stages import render_report
    b = load_bundle(_bundle(tmp_path, {"d.pdf": make_pdf([["intro"], ["Budget is 50k"]]), "n.md": b"plain\n"}))
    n = b.docs["d"].lines.index("Budget is 50k") + 1
    brief = Brief(bundle="x", known=[
        KnownItem(id="K1", kind="fact", text="Budget 50k", citations=[Citation(doc_id="d", line=n, quote="Budget")]),
        KnownItem(id="K2", kind="fact", text="plain", citations=[Citation(doc_id="n", line=1, quote="plain")])])
    text = render_report(brief, b)
    assert f"[d:{n}, p.2]" in text and "[n:1]" in text
