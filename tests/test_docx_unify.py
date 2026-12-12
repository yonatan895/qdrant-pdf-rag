"""docx_unify, one behaviour at a time: each extraction rule, the roles file, render and the word
check, refusals, settings, determinism, and the tool's boundaries. Every document here is
written by the test (tests/helpers_docx_gen.py); no site or vendor text."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import sys
import unicodedata
import zipfile
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from mainframe_rag.tools.docx_unify import extract as ex
from mainframe_rag.tools.docx_unify import unified
from mainframe_rag.tools.docx_unify.cli import main as cli
from tests.helpers_docx_gen import NS, REL, XML, build, package, picture, styles_xml, table, textbox
from tests.helpers_docx_oracle import run_pipeline

SRC = Path(__file__).resolve().parents[1] / "src"


def r(text: str, rpr: str = "") -> str:
    return f'<w:r>{f"<w:rPr>{rpr}</w:rPr>" if rpr else ""}<w:t xml:space="preserve">{text}</w:t></w:r>'


def p(inner: str, ppr: str = "") -> str:
    return f'<w:p>{f"<w:pPr>{ppr}</w:pPr>" if ppr else ""}{inner}</w:p>'


def numbering(*nums: str, levels: str = '<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/>'
              '<w:lvlText w:val="%1."/></w:lvl>') -> str:
    return (XML + f'<w:numbering {NS}><w:abstractNum w:abstractNumId="0">{levels}</w:abstractNum>'
            + "".join(nums) + "</w:numbering>")


def lines_of(tmp_path: Path, body: str, **parts: Any) -> list[dict[str, Any]]:
    doc = ex.extract(package(tmp_path / "t.docx", body, **parts), chrome_patterns=[r"page\s*\d+"])
    return doc["lines"]


def extracted(tmp_path: Path, body: str, **parts: Any) -> dict[str, Any]:
    return ex.extract(package(tmp_path / "t.docx", body, **parts), chrome_patterns=[r"page\s*\d+"])


def texts(lines: list[dict[str, Any]], where: str = "body") -> list[str]:
    return [x["text"] for x in lines if x["where"] == where and x["kind"] == "p"]


# ---- extraction rules: no silent loss, nothing invented
def test_runs_split_inside_words_join_into_one_line(tmp_path: Path) -> None:
    body = p(r("Rest") + '<w:proofErr w:type="spellStart"/>' + r("art the sche") + r("duler"))
    assert texts(lines_of(tmp_path, body)) == ["Restart the scheduler"]


def test_heading_level_follows_the_based_on_chain_and_the_style_name_not_its_id(tmp_path: Path) -> None:
    styles = styles_xml().replace("</w:styles>", (
        '<w:style w:type="paragraph" w:styleId="ProcHead"><w:name w:val="Proc Head"/><w:basedOn w:val="Heading2"/>'
        '</w:style><w:style w:type="paragraph" w:styleId="1"><w:name w:val="heading 1"/></w:style></w:styles>'))
    body = p(r("Custom heading"), '<w:pStyle w:val="ProcHead"/>') + p(r("Localized heading"), '<w:pStyle w:val="1"/>')
    body += p(r("German heading"), '<w:pStyle w:val="berschrift1"/>')
    got = [(x["heading_level"], x["heading_signal"]) for x in lines_of(tmp_path, body, styles=styles)]
    assert got == [(2, "based_on_style"), (1, "heading_style"), (1, "heading_style")]


def test_numbering_restarts_with_a_start_override_and_continues_without_one(tmp_path: Path) -> None:
    nums = ('<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
            '<w:num w:numId="2"><w:abstractNumId w:val="0"/><w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/>'
            '</w:lvlOverride></w:num><w:num w:numId="3"><w:abstractNumId w:val="0"/></w:num>')
    item = lambda nid, t: p(r(t), f'<w:numPr><w:ilvl w:val="0"/><w:numId w:val="{nid}"/></w:numPr>')
    body = item(1, "a") + item(1, "b") + item(2, "c") + item(2, "d") + item(3, "e")
    assert [x["num_label"] for x in lines_of(tmp_path, body, numbering=numbering(nums))] == ["1.", "2.", "1.", "2.", "3."]


def test_numbering_inherited_from_the_paragraph_style(tmp_path: Path) -> None:
    styles = styles_xml().replace("</w:styles>", (
        '<w:style w:type="paragraph" w:styleId="Step"><w:name w:val="Step"/><w:pPr><w:numPr><w:numId w:val="1"/>'
        "</w:numPr></w:pPr></w:style></w:styles>"))
    nums = numbering('<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>')
    got = lines_of(tmp_path, p(r("one"), '<w:pStyle w:val="Step"/>') * 2, styles=styles, numbering=nums)
    assert [(x["num_label"], x["num_from_style"]) for x in got] == [("1.", True), ("2.", True)]


def test_hebrew_numerals_print_only_the_values_the_standard_settles(tmp_path: Path) -> None:
    """hebrew1 (ECMA-376 17.18.59): 11 (an example writes it, tens letter then ones letter), 15
    and 16 (step 3) print; 12 to 14 (no example writes them) and 17 (the enumeration example writes
    it with the ones letter first, against the steps) are list items with no number, flagged."""
    levels = ('<w:lvl w:ilvl="0"><w:start w:val="11"/><w:numFmt w:val="hebrew1"/><w:lvlText w:val="%1."/>'
              "</w:lvl>")
    nums = numbering('<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>', levels=levels)
    body = p(r("שלב"), '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr><w:bidi/>') * 7
    got = lines_of(tmp_path, body, numbering=nums)
    yod, alef, tet, vav, zayin = (chr(c) for c in (0x5D9, 0x5D0, 0x5D8, 0x5D5, 0x5D6))
    assert [x["num_label"] for x in got] == [yod + alef + ".", "", "", "", tet + vav + ".", tet + zayin + ".", ""]
    out = "hebrew1_out_of_range"
    assert [x["num_unrendered"] for x in got] == [None, out, out, out, None, None, out]
    assert ex.format_number(1, "hebrew1") + ex.format_number(400, "hebrew1") == "את"
    assert all(x["rtl"] for x in got)


def test_merged_and_nested_tables_keep_every_cell(tmp_path: Path) -> None:
    inner = table([[p(r("a")), p(r("b"))], [p(r("c")), p(r("d"))]])
    merged = ('<w:tc><w:tcPr><w:gridSpan w:val="2"/></w:tcPr>' + p(r("wide")) + "</w:tc>")
    body = table([[p(r("Step")), p(r("Action"))], [p(r("1")), inner + p(r("after"))]])
    body += f"<w:tbl><w:tblPr/><w:tr>{merged}</w:tr><w:tr><w:tc>{p(r('x'))}</w:tc><w:tc>{p(r('y'))}</w:tc></w:tr></w:tbl>"
    got = [x for x in lines_of(tmp_path, body) if x["kind"] == "tbl"]
    assert got[0]["rows"] == [["Step", "Action"], ["1", "a\nb\nc\nd\nafter"]]
    assert got[0]["nested"] == 1
    assert (got[1]["rows"], got[1]["merged"]) == ([["wide"], ["x", "y"]], True)


def test_a_text_box_is_read_once_and_its_fallback_copy_is_counted(tmp_path: Path) -> None:
    doc = extracted(tmp_path, p(textbox(p(r("CAUTION: keep the door shut")))) + p(r("Body text")))
    assert [(x["where"], x["text"]) for x in doc["lines"]] == [
        ("textbox", "CAUTION: keep the door shut"), ("body", "Body text")]
    assert doc["counts"]["dropped"]["fallback_copies"] == 1


def test_tracked_changes_carry_the_accepted_state_and_are_counted(tmp_path: Path) -> None:
    """Pending tracked changes are never silently merged."""
    body = p(r("Mount the ") + '<w:ins w:id="1" w:author="x">' + r("spare ") + "</w:ins>"
             + '<w:del w:id="2" w:author="x"><w:r><w:delText>OLDWORD </w:delText></w:r></w:del>' + r("volume"))
    body += p('<w:moveFrom w:id="3" w:author="x">' + r("MOVEDAWAY") + "</w:moveFrom>")
    body += p('<w:moveTo w:id="4" w:author="x">' + r("Moved here") + "</w:moveTo>")
    body += p(r("First half"), '<w:rPr><w:del w:id="5" w:author="x"/></w:rPr>') + p(r(" second half"))
    doc = extracted(tmp_path, body)
    assert texts(doc["lines"]) == ["Mount the spare volume", "Moved here", "First half second half"]
    assert doc["counts"]["tracked_changes"] == {"deleted_paragraph_marks": 1, "deletions": 1, "insertions": 1,
                                                "moves": 1}
    assert doc["counts"]["dropped"]["deleted_runs"] == doc["counts"]["dropped"]["moved_from_runs"] == 1


def test_hidden_text_symbols_and_placeholders_are_dropped_and_counted(tmp_path: Path) -> None:
    body = p(r("Visible ") + r("HIDDENWORD ", "<w:vanish/>") + '<w:r><w:sym w:font="Wingdings" w:char="F0FC"/></w:r>'
             + r("text"))
    body += p('<w:sdt><w:sdtPr><w:showingPlcHdr/></w:sdtPr><w:sdtContent>' + r("Click here to enter text.")
              + "</w:sdtContent></w:sdt>")
    doc = extracted(tmp_path, body)
    assert texts(doc["lines"]) == ["Visible text"]
    dropped = doc["counts"]["dropped"]
    assert (dropped["hidden_runs"], dropped["symbol_characters"], dropped["placeholder_text"]) == (1, 1, 1)


def test_field_codes_are_dropped_and_their_results_kept(tmp_path: Path) -> None:
    body = p(r("See step ") + '<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> REF _Ref1 \\r '
             '</w:instrText></w:r><w:r><w:fldChar w:fldCharType="separate"/></w:r>' + r("11")
             + '<w:r><w:fldChar w:fldCharType="end"/></w:r>' + r(" first"))
    body += p(r("Saved ") + '<w:fldSimple w:instr=" SAVEDATE ">' + r("2026-03-01") + "</w:fldSimple>")
    doc = extracted(tmp_path, body)
    assert texts(doc["lines"]) == ["See step 11 first", "Saved 2026-03-01"]
    assert doc["counts"]["dropped"]["field_codes"] == 1


def test_a_table_of_contents_field_drops_its_cached_lines(tmp_path: Path) -> None:
    body = p('<w:r><w:fldChar w:fldCharType="begin"/></w:r><w:r><w:instrText> TOC \\o "1-3" </w:instrText></w:r>'
             '<w:r><w:fldChar w:fldCharType="separate"/></w:r>' + r("Restart the scheduler\t2"))
    body += p(r("Verify the restart\t3") + '<w:r><w:fldChar w:fldCharType="end"/></w:r>')
    body += p(r("Restart the scheduler"), '<w:pStyle w:val="Heading1"/>')
    doc = extracted(tmp_path, body)
    assert texts(doc["lines"]) == ["Restart the scheduler"]
    assert doc["counts"]["dropped"]["toc_cached_paragraphs"] == 2


def test_images_with_and_without_alternative_text_are_counted_and_kept_in_place(tmp_path: Path) -> None:
    """An image is never silently dropped."""
    rels = [("rIdImg1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image",
             "media/image1.png")]
    body = p(r("Compare the panel") + picture(1, "rIdImg1", "Panel with six queues")) + p(picture(2, "rIdImg1", None))
    doc = ex.extract(package(tmp_path / "t.docx", body, rels=rels, media=1))
    assert [x["images"] for x in doc["lines"]] == [["Panel with six queues"], [None]]
    assert doc["counts"]["images"] == {"total": 2, "with_text": 1, "without_text": 1}


def test_header_and_footer_lines_are_carried_and_page_numbers_dropped(tmp_path: Path) -> None:
    header = XML + f"<w:hdr {NS}>" + p(r("Tape pool runbook\tOPS-TAPE-0031")) + "</w:hdr>"
    footer = XML + f"<w:ftr {NS}>" + p(r("Page ") + '<w:fldSimple w:instr=" PAGE ">' + r("1") + "</w:fldSimple>")
    footer += p(r("Owner: storage team")) + "</w:ftr>"
    extra = {"word/footer2.xml": footer}
    doc = extracted(tmp_path, p(r("Body")), header=header, footer=footer, extra=extra,
                    rels=[("rIdF2", REL + "footer", "footer2.xml")])
    got = [(x["where"], x["text"]) for x in doc["lines"]]
    assert got == [("header", "Tape pool runbook"), ("header", "OPS-TAPE-0031"),
                   ("footer", "Owner: storage team"), ("body", "Body")]
    assert doc["counts"]["dropped"]["header_footer_pattern"] == 2
    assert doc["counts"]["dropped"]["header_footer_repeats"] == 1


def test_footnote_bodies_follow_the_line_that_refers_to_them(tmp_path: Path) -> None:
    notes = (XML + f'<w:footnotes {NS}><w:footnote w:type="separator" w:id="-1"><w:p><w:r><w:separator/></w:r></w:p>'
             '</w:footnote><w:footnote w:id="1">' + p(r("Classes are in the storage register.")) + "</w:footnote>"
             '<w:footnote w:id="2">' + p(r("Never referenced.")) + "</w:footnote></w:footnotes>")
    body = p(r("Release class B members") + '<w:r><w:footnoteReference w:id="1"/></w:r>') + p(r("Next step"))
    doc = extracted(tmp_path, body, footnotes=notes)
    got = [(x["where"], x["text"], x["notes"], x.get("note")) for x in doc["lines"]]
    assert got == [("body", "Release class B members", [1], None),
                   ("footnote", "Classes are in the storage register.", [], 1), ("body", "Next step", [], None)]
    assert doc["counts"]["dropped"]["unreferenced_footnotes"] == 1


def test_comments_are_counted_and_never_merged(tmp_path: Path) -> None:
    comments = (XML + f'<w:comments {NS}><w:comment w:id="1" w:author="x">' + p(r("COMMENTWORD check this"))
                + "</w:comment></w:comments>")
    body = p(r("Step text") + '<w:r><w:commentReference w:id="1"/></w:r>')
    doc = extracted(tmp_path, body, comments=comments)
    assert texts(doc["lines"]) == ["Step text"]
    assert doc["counts"]["dropped"]["comments"] == 1
    assert "COMMENTWORD" not in json.dumps(doc)


# ---- render and the word check
def _render(tmp_path: Path, body: str, doc_id: str = "SITE-TEST-01", **parts: Any) -> dict[str, Any]:
    return run_pipeline(package(tmp_path / "in.docx", body, **parts), tmp_path / "out", doc_id)


HEBREW_LINE = "הרץ את הפקודה HX107 STOP HALDEN ובדוק שהתקבל קוד 0 (RC=0) בלוח P107."


def test_a_hebrew_line_with_identifiers_round_trips_exactly(tmp_path: Path) -> None:
    """Right-to-left text is never silently corrupted: the logical-order source text is the text
    of the line in the unified document, byte for byte."""
    rtl = "<w:rtl/>"
    body = p(r("נוהל גיבוי", rtl), '<w:pStyle w:val="Heading1"/><w:bidi/>')
    body += p(r("הרץ את הפקודה ", rtl) + r("HX107 STOP HALDEN") + r(" ובדוק שהתקבל קוד ", rtl) + r("0 (RC=0)")
              + r(" בלוח ", rtl) + r("P107") + r(".", rtl), "<w:bidi/>")
    run = _render(tmp_path, body)
    assert run["codes"] == [0, 0, 0, 0]
    assert [x["text"] for x in run["doc"]["lines"]][1] == HEBREW_LINE
    assert HEBREW_LINE in run["markdown"].split("\n")
    assert run["report"]["right_to_left_lines"] == 2


def test_the_unified_form_has_the_header_block_and_closed_scaffolding_only(tmp_path: Path) -> None:
    nums = numbering('<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>')
    step = '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>'
    rels = [("rIdImg1", "http://schemas.openxmlformats.org/officeDocument/2006/relationships/image",
             "media/image1.png")]
    body = (p(r("Restart the scheduler"), '<w:pStyle w:val="Heading1"/>') + p(r("Warning: never twice"))
            + p(r("Open the console"), step) + p(picture(1, "rIdImg1", None), step)
            + table([[p(r("Step")), p(r("Check"))], [p(r("1")), p(r("Status is A|B"))]]))
    run = _render(tmp_path, body, numbering=nums, rels=rels, media=1, core_title="Scheduler runbook")
    src = run["doc"]["source"]
    assert run["markdown"] == (
        "# Scheduler runbook\n"
        "Document: SITE-TEST-01   Kind: not stated   Area: not stated\n"
        "Audience: not stated   Owner: not stated   Status: not stated\n"
        f"Reviewed: not stated   Review by: not stated   Source: in.docx, sha256 {src['sha256']}, migrated not stated\n"
        "Version: not stated\nEnglish title: not stated\nEnglish summary: not stated\n\n"
        "## Restart the scheduler\n\nWarning: never twice\n\n1. Open the console\n\n"
        f"2. {unified.IMAGE_NO_TEXT}\n\n| Step | Check |\n\n| 1 | Status is A\\|B |\n")
    assert run["report"]["image_only_lines"] == [5]
    assert "image_only_lines" in run["report"]["needs_person_because"]


def test_header_fields_come_from_flags_or_settings_never_from_the_document(tmp_path: Path) -> None:
    docx = package(tmp_path / "in.docx", p(r("Owner: Shift Operations; review 2026-03-14")), core_title="Runbook")
    settings = tmp_path / "s.json"
    settings.write_text(json.dumps({"header_defaults": {"area": "batch"}}), encoding="utf-8")
    lj, rt = tmp_path / "in.lines.json", tmp_path / "in.roles.txt"
    assert cli(["extract", str(docx), "--out", str(lj)]) == 0
    assert cli(["propose", str(lj), "--out", str(rt)]) == 0
    assert cli(["render", str(lj), "--roles", str(rt), "--doc-id", "SITE-TEST-01", "--out-dir", str(tmp_path),
                "--settings", str(settings), "--kind", "runbook", "--status", "current", "--review-by",
                "2027-01-31"]) == 0
    md = (tmp_path / "SITE-TEST-01.md").read_text(encoding="utf-8").split("\n")
    assert md[1:3] == ["Document: SITE-TEST-01   Kind: runbook   Area: batch",
                       "Audience: not stated   Owner: not stated   Status: current"]
    assert md[3].startswith("Reviewed: not stated   Review by: 2027-01-31   ")
    for bad in (["--status", "maybe"], ["--reviewed", "14/03/2026"], ["--owner", "a   b"]):
        assert cli(["render", str(lj), "--roles", str(rt), "--doc-id", "SITE-TEST-01", "--out-dir",
                    str(tmp_path), "--replace", *bad]) == 2


def _custom_properties(*pairs: tuple[str, str]) -> str:
    return (XML + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
            'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">' + "".join(
                f'<property fmtid="{{D5CDD505-2E9C-101B-9397-08002B2CF9AE}}" pid="{n + 2}" name="{name}">'
                f"<vt:lpwstr>{value}</vt:lpwstr></property>" for n, (name, value) in enumerate(pairs))
            + "</Properties>")


def _core_properties(**values: str) -> str:
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?><cp:coreProperties xmlns:cp="http://schemas.'
            'openxmlformats.org/package/2006/metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            "<dc:title>Runbook</dc:title>" + "".join(
                f"<{'dc' if k == 'creator' else 'cp'}:{k}>{v}</{'dc' if k == 'creator' else 'cp'}:{k}>"
                for k, v in values.items()) + "</cp:coreProperties>")


def _render_with(tmp_path: Path, docx: Path, *flags: str, settings: dict[str, Any] | None = None) -> tuple[list[str], dict[str, Any]]:
    """extract, propose and render one document; the header block's lines and the report."""
    lj, rt, out = tmp_path / f"{docx.stem}.lines.json", tmp_path / f"{docx.stem}.roles.txt", tmp_path / "out"
    extra: list[str] = []
    if settings is not None:
        (tmp_path / "s.json").write_text(json.dumps(settings), encoding="utf-8")
        extra = ["--settings", str(tmp_path / "s.json")]
    assert cli(["extract", str(docx), "--out", str(lj), "--replace", *extra]) == 0
    assert cli(["propose", str(lj), "--out", str(rt), "--replace"]) == 0
    assert cli(["render", str(lj), "--roles", str(rt), "--doc-id", "SITE-TEST-01", "--out-dir", str(out),
                "--replace", *extra, *flags]) == 0
    md = (out / "SITE-TEST-01.md").read_text(encoding="utf-8").split("\n")
    return md, json.loads((out / "SITE-TEST-01.report.json").read_text(encoding="utf-8"))


def test_the_owner_comes_from_a_mapped_document_property_and_the_report_says_which(tmp_path: Path) -> None:
    """A Hebrew custom property on the default list fills Owner; the report names its list position
    and kind, never its name; the author (core creator) is not on the default list. A document
    without a mapped property says none."""
    custom = _custom_properties(("Tk other", "Tk x"), ("בעלים", "צוות אחסון"))
    docx = package(tmp_path / "owned.docx", p(r("Tk body")), core_title="Runbook",
                   extra={"docProps/custom.xml": custom})
    md, rep = _render_with(tmp_path, docx)
    assert md[2] == "Audience: not stated   Owner: צוות אחסון   Status: not stated"
    assert rep["header_from"]["owner"] == {"from": "property", "position": 3, "kind": "custom", "unusable": 0}
    md, rep = _render_with(tmp_path, package(tmp_path / "plain.docx", p(r("Tk body")), core_title="Runbook"))
    assert "Owner: not stated" in md[2]
    assert rep["header_from"]["owner"]["from"] == "none"


def test_a_property_never_overrides_the_flag_and_overrides_header_defaults(tmp_path: Path) -> None:
    docx = package(tmp_path / "in.docx", p(r("Tk body")), core_title="Runbook",
                   extra={"docProps/custom.xml": _custom_properties(("OWNER", "Tk team"))})
    md, rep = _render_with(tmp_path, docx, "--owner", "Tk flag team")
    assert "Owner: Tk flag team" in md[2] and rep["header_from"]["owner"]["from"] == "flag"
    md, rep = _render_with(tmp_path, docx, settings={"header_defaults": {"owner": "Tk default team"}})
    assert "Owner: Tk team" in md[2] and rep["header_from"]["owner"]["from"] == "property"


def test_a_core_property_can_be_mapped_and_an_unusable_value_is_passed_over(tmp_path: Path) -> None:
    long = "x" * 201
    docx = package(tmp_path / "in.docx", p(r("Tk body")), extra={
        "docProps/core.xml": _core_properties(creator="Tk Author", lastModifiedBy="Tk Saver"),
        "docProps/custom.xml": _custom_properties(("Owner", long))})
    md, rep = _render_with(tmp_path, docx, settings={"header_properties": {"owner": ["Owner", "core:lastModifiedBy"]}})
    assert "Owner: Tk Saver" in md[2]
    assert rep["header_from"]["owner"] == {"from": "property", "position": 2, "kind": "core", "unusable": 1}


def test_the_lines_file_keeps_only_the_core_properties_the_mapping_names(tmp_path: Path) -> None:
    """Who made or last saved the file is a person's name: with the default mapping (core:version
    only) the lines file holds the version and neither name."""
    docx = package(tmp_path / "in.docx", p(r("Tk body")), extra={
        "docProps/core.xml": _core_properties(creator="Tk Author", lastModifiedBy="Tk Saver", version="9")})
    assert cli(["extract", str(docx), "--out", str(tmp_path / "l.json")]) == 0
    lines = (tmp_path / "l.json").read_text(encoding="utf-8")
    assert json.loads(lines)["core_properties"] == {"version": "9"}
    assert "Tk Author" not in lines and "Tk Saver" not in lines


def test_the_version_comes_from_the_first_mapped_property_the_document_holds(tmp_path: Path) -> None:
    """A Hebrew custom version property comes before the core version on the default list; a
    document with only the core version gets that one."""
    both = package(tmp_path / "both.docx", p(r("Tk body")), extra={
        "docProps/core.xml": _core_properties(version="9"),
        "docProps/custom.xml": _custom_properties(("גרסה", "3.2"))})
    md, rep = _render_with(tmp_path, both)
    assert md[4] == "Version: 3.2"
    assert rep["header_from"]["version"] == {"from": "property", "position": 3, "kind": "custom", "unusable": 0}
    md, rep = _render_with(tmp_path, package(tmp_path / "core.docx", p(r("Tk body")), extra={
        "docProps/core.xml": _core_properties(version="9")}))
    assert md[4] == "Version: 9" and rep["header_from"]["version"]["kind"] == "core"


def test_the_check_names_missing_and_extra_words_by_line_number_only(tmp_path: Path, capsys) -> None:
    run = _render(tmp_path, p(r("Alpha bravo charlie")) + p(r("Delta echo foxtrot")), core_title="Phonetic test")
    out = tmp_path / "out"
    md = out / "SITE-TEST-01.md"
    lines_file, roles_file = out / "in.lines.json", out / "in.roles.txt"
    original = md.read_text(encoding="utf-8")
    capsys.readouterr()
    for changed, missing_at, extra_at in (
        (original.replace("bravo ", ""), [2], []),
        (original.replace("Delta", "Delta golf"), [], [11]),
        (original.replace("Alpha bravo charlie", "Alpha charlie").replace("Delta", "bravo Delta"), [2], [9]),
    ):
        md.write_text(changed, encoding="utf-8")
        assert cli(["check", str(md), "--lines", str(lines_file), "--roles", str(roles_file)]) == 1
        receipt = json.loads(capsys.readouterr().out)
        assert (receipt["result"], receipt["missing_at_source_lines"], receipt["extra_at_markdown_lines"]) == (
            "fail", missing_at, extra_at)
        assert not any(w in json.dumps(receipt) for w in ("bravo", "golf", "Delta"))
    md.write_text(original.replace("sha256 " + run["doc"]["source"]["sha256"], "sha256 " + "0" * 64), encoding="utf-8")
    assert cli(["check", str(md), "--lines", str(lines_file), "--roles", str(roles_file)]) == 1
    assert json.loads(capsys.readouterr().out)["header_block_problems_at_markdown_lines"] == [4]


# ---- the roles file
def test_the_next_ordinary_run_after_a_corrected_roles_file_keeps_the_correction(tmp_path: Path) -> None:
    """A wrong inference is cheap to correct and the correction survives re-conversion."""
    stem = build("F4bold", 0, 60, tmp_path)
    docx, out = tmp_path / f"{stem}.docx", tmp_path / "out"
    first = run_pipeline(docx, out, stem)
    roles_file, lines_file = out / f"{stem}.roles.txt", out / f"{stem}.lines.json"
    md_path = out / f"{stem}.md"
    target = next(x for x in first["doc"]["lines"] if first["roles"][x["n"]][0] == "TEXT" and x["where"] == "body")
    text = roles_file.read_text(encoding="utf-8")
    old = f"{target['n']} {target['key']} TEXT explicit plain text"
    assert old in text
    corrected = text.replace(old, f"{target['n']} {target['key']} WARN explicit person")
    roles_file.write_text(corrected, encoding="utf-8")
    render = ["render", str(lines_file), "--roles", str(roles_file), "--doc-id", stem, "--out-dir", str(out)]
    assert cli(render) == 2  # the earlier document is never overwritten by accident
    assert cli([*render, "--replace"]) == 0
    after = md_path.read_bytes()
    report = json.loads((out / f"{stem}.report.json").read_text(encoding="utf-8"))
    assert report["rules"]["explicit: person"] == 1
    # the next ordinary run: extract again, propose keeping the corrected file, render, check
    assert cli(["extract", str(docx), "--out", str(lines_file)]) == 0  # unchanged bytes, unchanged lines
    kept = out / "kept.roles.txt"
    assert cli(["propose", str(lines_file), "--out", str(kept), "--keep", str(roles_file)]) == 0
    assert kept.read_text(encoding="utf-8") == corrected
    assert cli([*render[:3], str(kept), *render[4:], "--replace"]) == 0
    assert md_path.read_bytes() == after
    assert cli(["check", str(md_path), "--lines", str(lines_file), "--roles", str(kept)]) == 0


def test_a_kept_role_follows_its_line_when_lines_before_it_move(tmp_path: Path) -> None:
    body = p(r("Restart"), '<w:pStyle w:val="Heading1"/>') + p(r("Do this first")) + p(r("Then this"))
    run = _render(tmp_path, body)
    roles_file = tmp_path / "out" / "in.roles.txt"
    line = next(x for x in run["doc"]["lines"] if x["text"] == "Then this")
    roles_file.write_text(roles_file.read_text(encoding="utf-8").replace(
        f"{line['n']} {line['key']} TEXT explicit plain text", f"{line['n']} {line['key']} STEP explicit person"),
        encoding="utf-8")
    moved = package(tmp_path / "moved.docx", p(r("New intro")) + body)
    lines_file = tmp_path / "moved.lines.json"
    assert cli(["extract", str(moved), "--out", str(lines_file)]) == 0
    assert cli(["propose", str(lines_file), "--out", str(tmp_path / "m.roles.txt"), "--keep", str(roles_file)]) == 0
    doc = json.loads(lines_file.read_text(encoding="utf-8"))
    roles = unified.parse_roles((tmp_path / "m.roles.txt").read_text(encoding="utf-8"), doc, "m.roles.txt")
    moved_line = next(x for x in doc["lines"] if x["text"] == "Then this")
    assert moved_line["n"] == line["n"] + 1 and moved_line["key"] == line["key"]
    assert roles[moved_line["n"]] == ("STEP", "person", True)


@pytest.mark.parametrize(("edit", "reason"), [
    (lambda t, k: t.replace(" TEXT explicit", " BANNER explicit", 1), "role outside the closed list"),
    (lambda t, k: t.replace(" TEXT explicit", " T_DATA explicit", 1), "a table role on paragraph line"),
    (lambda t, k: t.replace(f"2 {k[2]} ", f"9 {k[2]} ", 1), "line 9 does not exist"),
    (lambda t, k: t.replace(f"2 {k[2]} ", "2 000000000000 ", 1), "key does not match line 2"),
    (lambda t, k: "\n".join(x for x in t.split("\n") if not x.startswith("2 ")), "no role for lines 2"),
    (lambda t, k: t.replace(f"3 {k[3]} TEXT explicit plain text", f"3 {k[3]} TEXT explicit  ", 1), "the rule that gave the role is missing"),
    (lambda t, k: t.replace(f"3 {k[3]} TEXT explicit", f"3 {k[3]} TEXT", 1), "not 'number key"),
    (lambda t, k: t.replace(f"3 {k[3]} TEXT", f"3 {k[3]} TITLE", 1), "TITLE lines with different text"),
])
def test_a_wrong_roles_file_is_refused_not_ignored(tmp_path: Path, capsys, edit, reason) -> None:
    body = p(r("Restart the scheduler"), '<w:pStyle w:val="Heading1"/>') + p(r("Open the console")) + p(r("Close it"))
    run = _render(tmp_path, body, core_title="Scheduler runbook")
    keys = {x["n"]: x["key"] for x in run["doc"]["lines"]}
    roles_file = tmp_path / "out" / "in.roles.txt"
    roles_file.write_text(edit(roles_file.read_text(encoding="utf-8"), keys), encoding="utf-8")
    capsys.readouterr()
    assert cli(["render", str(tmp_path / "out" / "in.lines.json"), "--roles", str(roles_file), "--doc-id",
                "SITE-TEST-02", "--out-dir", str(tmp_path / "out")]) == 2
    err = capsys.readouterr().err
    assert reason in err
    assert "console" not in err and "scheduler" not in err.lower()


# ---- refusals: fixed messages naming file and line only
def _refused(capsys, argv: list[str]) -> str:
    capsys.readouterr()
    assert cli(argv) == 2
    return capsys.readouterr().err


def test_a_doc_file_or_a_file_that_is_not_a_docx_package_is_refused(tmp_path: Path, capsys) -> None:
    ole = tmp_path / "old.docx"
    ole.write_bytes(ex.OLE_MAGIC + b"\0" * 504)
    doc = tmp_path / "old.doc"
    doc.write_bytes(b"anything")
    text = tmp_path / "notes.docx"
    text.write_text("plain text", encoding="utf-8")
    macro = package(tmp_path / "macro.docx", p(r("x")))
    with zipfile.ZipFile(macro) as z:
        parts = {n: z.read(n) for n in z.namelist()}
    parts["[Content_Types].xml"] = parts["[Content_Types].xml"].replace(b"document.main+xml", b"document.macroEnabled.main+xml")
    with zipfile.ZipFile(macro, "w") as z:
        for n, data in parts.items():
            z.writestr(n, data)
    out = str(tmp_path / "x.lines.json")
    assert "a .doc or an encrypted Word file" in _refused(capsys, ["extract", str(ole), "--out", out])
    assert "old.doc: a .doc file" in _refused(capsys, ["extract", str(doc), "--out", out])
    assert "notes.docx: not a .docx package" in _refused(capsys, ["extract", str(text), "--out", out])
    assert "macro.docx: not a .docx package" in _refused(capsys, ["extract", str(macro), "--out", out])


def test_a_part_over_the_size_cap_or_with_a_doctype_is_refused(tmp_path: Path, capsys, monkeypatch) -> None:
    docx = package(tmp_path / "big.docx", p(r("Some text")) * 200)
    monkeypatch.setattr(ex, "MAX_PART_BYTES", 4096)
    err = _refused(capsys, ["extract", str(docx), "--out", str(tmp_path / "x.lines.json")])
    assert "big.docx: part word/document.xml is over the size cap" in err
    monkeypatch.undo()
    evil = package(tmp_path / "evil.docx", p(r("x")), extra={"word/numbering.xml": '<!DOCTYPE x [<!ENTITY a "b">]><x/>'})
    assert "holds a document type declaration" in _refused(capsys, ["extract", str(evil), "--out", str(tmp_path / "y")])


def test_a_literal_credential_is_refused_by_line_unless_reviewed(tmp_path: Path, capsys) -> None:
    """Secrets: refused before the corpus, the report names the location only."""
    body = p(r("Log on as operator")) + p(r("user=oper1 PASSWORD=Example123")) + p(r("password=&amp;PW is a symbol"))
    docx = package(tmp_path / "c.docx", body)
    out = str(tmp_path / "c.lines.json")
    err = _refused(capsys, ["extract", str(docx), "--out", out])
    assert "possible literal credentials at c.docx line 2;" in err
    assert "Example123" not in err
    assert cli(["extract", str(docx), "--out", out, "--allow-secret-like"]) == 0


@pytest.mark.parametrize("doc_id", ["SITE", "site proc", "SITE-PRÜF-01", "SA22-7832-SITE", "SITE-sa22-7832",
                                    "SITE-" + "A" * 100, "-SITE-01", "SITE--01"])
def test_a_doc_id_outside_the_ascii_stem_shape_is_refused(tmp_path: Path, capsys, doc_id: str) -> None:
    run = _render(tmp_path, p(r("Body")), core_title="Runbook")
    out = tmp_path / "out"
    assert "doc id must" in _refused(capsys, ["render", str(out / "in.lines.json"), "--roles",
                                              str(out / "in.roles.txt"), f"--doc-id={doc_id}", "--out-dir", str(out)])
    assert run["codes"] == [0, 0, 0, 0]


def test_the_doc_id_check_accepts_nothing_the_markdown_converter_refuses() -> None:
    from mainframe_rag.tools.text_to_pdf import ConversionError, check_stem

    for stem in ("SITE-PROC-01", "HOUSE.backup_2026", "a-b", "SITE-SA22-7832", "sa22-7832-00x", "X1-Y2.Z3",
                 "SITE-PROC-" + "9" * 90, "SITE-GC28-1234-X", "ab12-3456-site"):
        try:
            unified.check_doc_id(stem)
        except ex.Refused:
            continue
        try:
            check_stem(stem)
        except ConversionError:  # pragma: no cover - a failure here is the finding
            pytest.fail(f"the converter refuses a doc id this tool accepts: {stem}")


TITLES = ["Restarting the Night Batch Scheduler", "נוהל גיבוי יומי של בסיס הנתונים", "DR switch-over: part 2 of 3",
          "Tape pool (weekly)", "Runbook, part 2", "See p. 4", "Guide pp. 3-4", "Manual SA22-7832-00 notes",
          "Path A > B", "Double  space", " leading", "trailing ", "tab\there", "Hebrew mark" + chr(0x200F) + " inside", "x" * 201,
          "!!!", "", "Steps 1-3 for SYS1.PARMLIB", "Owner’s guide – v2", "//TKJOB01 JOB (ACCT),'TK',CLASS=A",
          "Runbook , part 2", "Runbook,, part 2", "Runbook, , part 2", ",Runbook", "Runbook,", "Runbook" + chr(0xFF0C) + " part 2",
          "Runbook " + chr(0xFF0C) + "part 2", "mark" + chr(0x200E) + " left", "Arabic mark" + chr(0x61C) + " x",
          "zero" + chr(0x200C) + "width", "soft" + chr(0xAD) + "hyphen"]


@pytest.mark.parametrize("title", TITLES)
def test_a_title_passes_only_when_the_citation_shows_it_unchanged(title: str) -> None:
    """A title that passes is the cite's title field exactly, less the direction marks the reader keeps
    in the stored title and the citation drops (they are invisible). A comma is carried unless the
    citation rewrites it (a blank before it, two in a row, one at either end)."""
    from mainframe_rag.retrieve.query import format_citation

    if unified.title_problem(title) is None:
        shown = "".join(ch for ch in title if ch not in _KEPT_MARKS)
        assert format_citation("SITE-PROC-01", title, "Tk heading", "") == f"SITE-PROC-01 {shown}, Tk heading"
    elif title in ("Runbook, part 2", "//TKJOB01 JOB (ACCT),'TK',CLASS=A", "Runbook" + chr(0xFF0C) + " part 2",
                   "Hebrew mark" + chr(0x200F) + " inside", "mark" + chr(0x200E) + " left",
                   "Arabic mark" + chr(0x61C) + " x"):
        pytest.fail(f"a title the citation shows unchanged is refused: {unified.title_problem(title)}")


def test_a_title_the_citation_would_change_is_refused_by_line(tmp_path: Path, capsys) -> None:
    body = p(r("Runbook , part 2"), '<w:pStyle w:val="Title"/>') + p(r("Body"))
    run = _render(tmp_path, body)
    assert run["codes"][2] == 2
    out = tmp_path / "out"
    err = _refused(capsys, ["render", str(out / "in.lines.json"), "--roles", str(out / "in.roles.txt"),
                            "--doc-id", "SITE-TEST-01", "--out-dir", str(out)])
    assert "in.lines.json: the title (line 1) has a comma a citation rewrites" in err
    assert "Runbook" not in err


def test_a_title_with_a_comma_or_a_direction_mark_is_carried_exactly(tmp_path: Path) -> None:
    """The title line keeps a comma and the direction marks the reader keeps; the reader's title is
    the author's title. A character the reader removes is dropped from the title and counted."""
    for k, (author, title) in enumerate((("//TKJOB01 JOB (ACCT),'TK',CLASS=A", "//TKJOB01 JOB (ACCT),'TK',CLASS=A"),
                                         ("נוהל" + chr(0x200F) + " גיבוי", "נוהל" + chr(0x200F) + " גיבוי"),
                                         (chr(0x200B) + "נוהל " + chr(0x2067) + "גיבוי" + chr(0x2069), "נוהל גיבוי"))):
        (tmp_path / str(k)).mkdir()
        run = _render(tmp_path / str(k), p(r(_xml_text(author)), '<w:pStyle w:val="Title"/>') + p(r("Tk body")))
        assert run["codes"] == [0, 0, 0, 0], k
        assert _reader_reads(run["markdown"])[0] == (title, "heading"), k
        removed = run["report"]["changed_blanks"].get("title_removed_characters", 0)
        assert removed == len(author) - len(title), k
        assert "title_not_from_an_author_signal" not in run["report"]["needs_person_because"]


# ---- settings
@pytest.mark.parametrize(("settings", "reason"), [
    ({"colour": True}, "unknown key 'colour'"),
    ({"infer_headings_from_bold": "yes"}, "wrong type or range"),
    ({"heading_max_chars": 0}, "wrong type or range"),
    ({"typed_step_patterns": ["^(\\d"]}, "does not compile"),
    ({"typed_step_patterns": ["^\\d+\\."]}, "no group for the number"),
    ({"style_roles": {"Proc Title": "T_DATA"}}, "outside the paragraph roles"),
    ({"header_defaults": {"colour": "red"}}, "unknown field"),
    ({"tracked_changes": "maybe"}, "wrong type or range"),
    ({"header_properties": {"status": ["Status"]}}, "no property may supply"),
    ({"header_properties": {"owner": ["core:author"]}}, "names a core property"),
])
def test_a_bad_settings_file_is_refused(tmp_path: Path, capsys, settings: dict[str, Any], reason: str) -> None:
    path = tmp_path / "s.json"
    path.write_text(json.dumps(settings), encoding="utf-8")
    docx = package(tmp_path / "t.docx", p(r("x")))
    assert reason in _refused(capsys, ["extract", str(docx), "--out", str(tmp_path / "t.lines.json"),
                                       "--settings", str(path)])


def test_settings_change_the_proposal_and_can_refuse_pending_changes(tmp_path: Path, capsys) -> None:
    stem = build("F4bold", 2, 60, tmp_path)  # bold headings, a pending tracked change
    lines_file = tmp_path / "f4.lines.json"
    assert cli(["extract", str(tmp_path / f"{stem}.docx"), "--out", str(lines_file)]) == 0
    explicit_only = tmp_path / "explicit.json"
    explicit_only.write_text(json.dumps({"infer_headings_from_bold": False}), encoding="utf-8")
    counts = []
    for extra in ([], ["--settings", str(explicit_only)]):
        out = tmp_path / f"r{len(counts)}.roles.txt"
        assert cli(["propose", str(lines_file), "--out", str(out), *extra]) == 0
        counts.append(sum(1 for x in out.read_text(encoding="utf-8").split("\n") if re.match(r"\d+ \S+ PROC ", x)))
    assert counts[0] == 2 and counts[1] == 0
    refuse = tmp_path / "refuse.json"
    refuse.write_text(json.dumps({"tracked_changes": "refuse"}), encoding="utf-8")
    err = _refused(capsys, ["extract", str(tmp_path / f"{stem}.docx"), "--out", str(tmp_path / "z"),
                            "--settings", str(refuse)])
    assert "pending tracked changes" in err


# ---- determinism and text-free outputs
def test_same_input_and_settings_give_the_same_bytes(tmp_path: Path) -> None:
    stem = build("F7hebrew", 1, 140, tmp_path)
    outputs = []
    for name in ("a", "b"):
        run_pipeline(tmp_path / f"{stem}.docx", tmp_path / name, stem)
        outputs.append({f.name: f.read_bytes() for f in sorted((tmp_path / name).iterdir())})
    assert outputs[0] == outputs[1]
    assert sorted(outputs[0]) == sorted([f"{stem}.lines.json", f"{stem}.roles.txt", f"{stem}.md",
                                         f"{stem}.report.json"])


def test_the_report_and_receipts_hold_no_document_text(tmp_path: Path, capsys) -> None:
    stem = build("F1styled", 3, 0, tmp_path)
    capsys.readouterr()
    run = run_pipeline(tmp_path / f"{stem}.docx", tmp_path / "out", stem)
    printed = capsys.readouterr().out
    report = json.dumps(run["report"], ensure_ascii=False)
    for line in run["doc"]["lines"]:
        for text in ([line["text"]] if line["kind"] == "p" else [c for row in line["rows"] for c in row]):
            if len(text) >= 12:
                assert text not in report and text not in printed



# ---- the census: every text element and picture carried or counted by name
def test_the_census_balances_and_names_what_it_did_not_carry_by_kind_never_by_text(tmp_path: Path, capsys,
                                                                                   monkeypatch) -> None:
    """G7: a text element the reader neither carried nor counted fails the check, names the
    element kind and the count, and marks the document as needing a person."""
    body = p(r("Keep this line")) + p('<w:del w:id="1" w:author="a"><w:r><w:delText>gone words</w:delText></w:r></w:del>'
                                        + r("and this one"))
    run = _render(tmp_path, body)
    census = run["doc"]["counts"]["census"]
    assert census["balanced"] and census["text"] == {"total": 3, "carried": 2, "counted": {"deleted_text": 1}}
    assert run["codes"] == [0, 0, 0, 0]
    real_mark = ex.Census.mark
    monkeypatch.setattr(ex.Census, "mark", lambda self, el, reason: None if reason == "deleted_text"
                        else real_mark(self, el, reason))
    run = run_pipeline(tmp_path / "in.docx", tmp_path / "broken", "SITE-TEST-01")
    assert run["codes"] == [0, 0, 1, 1]  # render writes the document for a person; check fails
    capsys.readouterr()
    out = tmp_path / "broken"
    assert cli(["check", str(out / "SITE-TEST-01.md"), "--lines", str(out / "in.lines.json"),
                "--roles", str(out / "in.roles.txt")]) == 1
    receipt = capsys.readouterr().out
    assert json.loads(receipt)["census_unaccounted"] == {"text: w:delText": 1}
    assert "census_unbalanced" in run["report"]["needs_person_because"]
    assert "gone" not in receipt and "gone" not in json.dumps(run["report"])


def test_a_part_nothing_references_is_counted_and_flagged_not_read(tmp_path: Path) -> None:
    footer = XML + f"<w:ftr {NS}>" + p(r("Orphan footer words")) + "</w:ftr>"
    run = _render(tmp_path, p(r("Body line")), extra={"word/footer9.xml": footer})
    census = run["doc"]["counts"]["census"]
    assert census["balanced"] and census["flagged"] == {"unknown_part_text": 1}
    assert "Orphan" not in run["markdown"]
    assert "text_not_carried" in run["report"]["needs_person_because"]


def test_an_empty_numbered_item_takes_its_number_and_is_flagged_an_empty_bullet_is_not(tmp_path: Path) -> None:
    levels = ('<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>'
              '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="bullet"/><w:lvlText w:val="o"/></w:lvl>')
    nums = numbering('<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>', levels=levels)

    def item(text: str, level: int = 0) -> str:
        return p(r(text) if text else "", f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="1"/></w:numPr>')

    doc = extracted(tmp_path, item("one") + item("") + item("three") + item("", 1) + item("four"), numbering=nums)
    assert [(x["num_label"], x["text"]) for x in doc["lines"] if x["where"] == "body"] == [
        ("1.", "one"), ("3.", "three"), ("4.", "four")]
    assert doc["counts"]["empty_numbered_items"] == 1


def test_a_deleted_paragraph_mark_on_a_storys_last_paragraph_keeps_its_text(tmp_path: Path) -> None:
    deleted_mark = '<w:rPr><w:del w:id="5" w:author="a"/></w:rPr>'
    cell = table([[p(r("first cell")) + p(r("last words of the cell"), deleted_mark)]])
    doc = extracted(tmp_path, p(r("Before")) + cell + p(r("End of the story"), deleted_mark))
    assert [x["text"] if x["kind"] == "p" else x["rows"] for x in doc["lines"] if x["where"] == "body"] == [
        "Before", [["first cell\nlast words of the cell"]], "End of the story"]
    assert doc["counts"]["census"]["balanced"]


# ---- the word check compares identifiers exactly
@pytest.mark.parametrize(("source", "edited"), [
    ("Edit SYS1.PARMLIB(IEASYS00) first", "Edit SYS1.PARMLIB(IEASYS01) first"),
    ("Edit SYS1.PARMLIB(IEASYS00) first", "Edit SYS1.PARMLIB.IEASYS00 first"),
    ("Expect RC=0 from the step", "Expect RC=4 from the step"),
    ("Expect RC=0 from the step", "Expect RC==0 from the step"),
    ("Run S HALDEN,PARM='X' now", "Run S HALDEN,PARM='Y' now"),
    ("Run S HALDEN,PARM='X' now", "Run S HALDEN.PARM='X' now"),
])
def test_a_changed_dataset_member_or_operand_fails_the_check(tmp_path: Path, capsys, source: str, edited: str) -> None:
    _render(tmp_path, p(r(source)))
    out = tmp_path / "out"
    md = out / "SITE-TEST-01.md"
    md.write_text(md.read_text(encoding="utf-8").replace(source, edited), encoding="utf-8")
    capsys.readouterr()
    assert cli(["check", str(md), "--lines", str(out / "in.lines.json"), "--roles", str(out / "in.roles.txt")]) == 1
    receipt = json.loads(capsys.readouterr().out)
    assert (receipt["missing"], receipt["extra"]) == (1, 1)


def test_markdown_escapes_and_markers_are_not_words(tmp_path: Path) -> None:
    body = p(r("# not a heading")) + p(r("&gt; not a quote")) + table([[p(r("Field")), p(r("Value"))], [p(r("a|b")), p(r("c"))],
                                                                             [p(r("d")), p(r("e|f"))]])
    body += p(r("See") + picture(1, "rIdimg1", "the panel (F3)"))
    run = _render(tmp_path, body, media=1, rels=[("rIdimg1", REL + "image", "media/image1.png")])
    assert run["codes"] == [0, 0, 0, 0]
    assert "\\# not a heading" in run["markdown"] and "a\\|b" in run["markdown"]



# ---- the line-start escape and its exact inverse (the ingest text reader applies the same rule)
_FENCE, _TILDES, _BS, _HE = chr(96) * 3, "~~~", "\\", "שלב"
_ROUND_TRIP = [  # (author's line, the Markdown line render writes for it)
    ("# not a heading", "\\# not a heading"),
    (_FENCE + " not a fence", "\\" + _FENCE + " not a fence"),
    (_TILDES + " not a fence", "\\" + _TILDES + " not a fence"),
    ("> not a quote", "\\> not a quote"),
    ("| not a table", "\\| not a table"),
    (_BS + "# the author's backslash", _BS * 2 + "# the author's backslash"),
    (_BS + _FENCE + " the author's backslash", _BS * 2 + _FENCE + " the author's backslash"),
    (_BS + _TILDES + " the author's backslash", _BS * 2 + _TILDES + " the author's backslash"),
    (_BS + "> the author's backslash", _BS * 2 + "> the author's backslash"),
    (_BS + "| the author's backslash", _BS * 2 + "| the author's backslash"),
    (_BS * 2 + " two backslashes", _BS * 3 + " two backslashes"),
    (_BS + " one backslash then a space", _BS + " one backslash then a space"),
    (_BS + "x one backslash then a letter", _BS + "x one backslash then a letter"),
    ("# " + _HE + " 1 " + _HE, "\\# " + _HE + " 1 " + _HE),
    (_BS + "> " + _HE + " HX107 STOP " + _HE, _BS * 2 + "> " + _HE + " HX107 STOP " + _HE),
    (_BS * 2 + _HE + " RC=0 " + _HE, _BS * 3 + _HE + " RC=0 " + _HE),
    (chr(0x200F) + "# " + _HE, chr(0x200F) + "# " + _HE),
]


def test_every_line_start_escape_round_trips_through_render_and_check(tmp_path: Path) -> None:
    from xml.sax.saxutils import escape

    body = "".join(p(r(escape(author))) for author, _ in _ROUND_TRIP)
    run = _render(tmp_path, body)
    assert run["codes"] == [0, 0, 0, 0]
    md = run["markdown"].split("\n")
    assert [x["text"] for x in run["doc"]["lines"]] == [author for author, _ in _ROUND_TRIP]
    for author, rendered in _ROUND_TRIP:
        assert md.count(rendered) == 1, rendered
        assert unified._unescape(rendered) == author
        assert unified._unescape("   " + rendered) == "   " + author  # a sub-step line's indent


def test_a_table_row_unescapes_only_its_pipes(tmp_path: Path) -> None:
    body = table([[p(r("Field")), p(r("Value"))], [p(r(_BS + "| a|b")), p(r(_BS * 2 + "#"))]])
    run = _render(tmp_path, body)
    assert run["codes"] == [0, 0, 0, 0]
    row = next(x for x in run["markdown"].split("\n") if "a\\|b" in x)
    assert unified._unescape(row) == "| " + _BS + "| a|b | " + _BS * 2 + "# |"


@settings(max_examples=500, deadline=None, derandomize=True)
@given(st.text(alphabet=["#", chr(96), "~", ">", "|", _BS, " ", "a", "1", "ש", chr(0x200F)], max_size=12))
def test_render_then_the_inverse_returns_every_generated_line(line: str) -> None:
    line = line.lstrip()  # extract never gives a line that starts with white space
    rendered = unified._escaped(line)
    assert rendered in (line, _BS + line)
    assert unified._unescape(rendered) == line
    assert unified._unescape("   " + rendered) == ("   " + line if line else "   ")


# ---- keeping corrected roles never moves a correction to another copy of its text
def test_a_kept_correction_on_repeated_text_is_refused_when_the_copies_change(tmp_path: Path, capsys) -> None:
    body = p(r("Restart"), '<w:pStyle w:val="Heading1"/>') + p(r("Press Enter")) + p(r("Check the log"))
    run = _render(tmp_path, body)
    roles_file = tmp_path / "out" / "in.roles.txt"
    line = next(x for x in run["doc"]["lines"] if x["text"] == "Press Enter")
    roles_file.write_text(roles_file.read_text(encoding="utf-8").replace(
        f"{line['n']} {line['key']} TEXT explicit plain text", f"{line['n']} {line['key']} WARN explicit person"),
        encoding="utf-8")
    copy = package(tmp_path / "copy.docx", p(r("Restart"), '<w:pStyle w:val="Heading1"/>') + p(r("Press Enter"))
                   + p(r("Look first")) + p(r("Press Enter")) + p(r("Check the log")))
    lines_file = tmp_path / "copy.lines.json"
    assert cli(["extract", str(copy), "--out", str(lines_file)]) == 0
    err = _refused(capsys, ["propose", str(lines_file), "--out", str(tmp_path / "c.roles.txt"), "--keep", str(roles_file)])
    assert f"lines {line['n']} hold text that occurs more than once" in err and "Press" not in err
    same = package(tmp_path / "same.docx", p(r("Intro")) + body)  # one copy still: carried
    assert cli(["extract", str(same), "--out", str(lines_file), "--replace"]) == 0
    assert cli(["propose", str(lines_file), "--out", str(tmp_path / "s.roles.txt"), "--keep", str(roles_file)]) == 0
    assert "WARN explicit person | Press Enter" in (tmp_path / "s.roles.txt").read_text(encoding="utf-8")


# ---- malformed packages: bounded, refused with a fixed message, no traceback
@pytest.mark.parametrize("part", [
    XML + "<!--" + "x" * 5000 + '--><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>',
    ('<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE x [<!ENTITY a "b">]><x>&a;</x>').encode("utf-16"),
])
def test_a_document_type_anywhere_in_a_part_is_refused(tmp_path: Path, capsys, part: str | bytes) -> None:
    evil = package(tmp_path / "evil.docx", p(r("x")), extra={"word/numbering.xml": part})
    assert "holds a document type declaration" in _refused(capsys, ["extract", str(evil), "--out", str(tmp_path / "y")])


def test_deep_nesting_and_the_xml_caps_are_refused_not_crashed(tmp_path: Path, capsys, monkeypatch) -> None:
    deep = package(tmp_path / "deep.docx", '<w:sdt><w:sdtContent>' * 400 + p(r("x")) + "</w:sdtContent></w:sdt>" * 400)
    err = _refused(capsys, ["extract", str(deep), "--out", str(tmp_path / "y")])
    assert "nested deeper than 200 elements" in err and "Traceback" not in err
    many = package(tmp_path / "many.docx", p(r("Some text")) * 50)
    monkeypatch.setattr(ex, "MAX_ELEMENTS", 100)
    assert "more than 100 elements" in _refused(capsys, ["extract", str(many), "--out", str(tmp_path / "y")])
    monkeypatch.setattr(ex, "MAX_ELEMENTS", 10**6)
    monkeypatch.setattr(ex, "MAX_XML_BYTES", 2000)
    assert "the XML parts are over the size cap" in _refused(capsys, ["extract", str(many), "--out", str(tmp_path / "y")])


def test_an_unexpected_failure_has_its_own_exit_code_and_a_fixed_message(tmp_path: Path, capsys, monkeypatch) -> None:
    docx = package(tmp_path / "in.docx", p(r("Hello there")))

    def broken(*_: Any, **__: Any) -> None:
        raise RuntimeError("Hello there")

    monkeypatch.setattr("mainframe_rag.tools.docx_unify.cli.extract", broken)
    capsys.readouterr()
    assert cli(["extract", str(docx), "--out", str(tmp_path / "x.lines.json")]) == 3
    assert capsys.readouterr().err == "docx_unify: internal error (RuntimeError)\n"


# ---- the label check reads every printed label back, apart from the formatter
def test_the_label_check_reads_labels_back_and_fails_a_wrong_one(tmp_path: Path, capsys) -> None:
    levels = ('<w:lvl w:ilvl="0"><w:start w:val="3"/><w:numFmt w:val="upperRoman"/><w:lvlText w:val="%1."/></w:lvl>'
              '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%1.%2)"/></w:lvl>')
    nums = numbering('<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>', levels=levels)

    def item(text: str, level: int) -> str:
        return p(r(text), f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="1"/></w:numPr>')

    run = _render(tmp_path, item("Stop", 0) + item("Drain", 1) + item("Wait", 1) + item("Start", 0), numbering=nums)
    assert [x["num_label"] for x in run["doc"]["lines"] if x["where"] == "body"] == ["III.", "III.a)", "III.b)", "IV."]
    assert run["codes"] == [0, 0, 0, 0]
    out = tmp_path / "out"
    lines_file = out / "in.lines.json"
    doc = json.loads(lines_file.read_text(encoding="utf-8"))
    doc["numbering"][3]["values"] = [5]
    lines_file.write_text(json.dumps(doc), encoding="utf-8")
    capsys.readouterr()
    assert cli(["check", str(out / "SITE-TEST-01.md"), "--lines", str(lines_file), "--roles", str(out / "in.roles.txt")]) == 1
    assert json.loads(capsys.readouterr().out)["labels_mismatched"] == 1


def test_the_label_decoder_reads_back_every_value_the_formatter_prints() -> None:
    from mainframe_rag.tools.docx_unify.numbering import format_number

    hebrew1 = [*range(1, 12), 15, 16, *range(20, 100, 10), 100, 200, 300, 400, 123]
    for fmt, values in (("decimal", range(500)), ("decimalZero", range(1, 500)), ("lowerLetter", range(1, 781)),
                        ("upperLetter", range(1, 781)), ("lowerRoman", range(1, 4000)), ("upperRoman", range(1, 4000)),
                        ("hebrew1", hebrew1), ("hebrew2", [*range(1, 23), 123])):
        for n in values:
            printed = format_number(n, fmt)
            assert printed is not None and unified.decode_number(printed, fmt) == n, (fmt, n)
    assert [format_number(n, f) for f, n in (("lowerLetter", 781), ("upperRoman", 4000), ("upperRoman", 0),
                                              ("decimalZero", 0), ("hebrew1", 12), ("hebrew1", 17), ("hebrew1", 21),
                                              ("hebrew1", 101), ("hebrew2", 23), ("ordinal", 1))] == [None] * 10
    # the general formatting switch examples (ECMA-376 17.16.4.3), in reading order
    assert format_number(123, "hebrew1") == "".join(map(chr, (0x5E7, 0x5DB, 0x5D2)))
    assert format_number(123, "hebrew2") == chr(0x200F) + chr(0x5EA) * 5 + chr(0x5DE)


# ---- fields: the census reason of any text in or around a field comes from the field-kind table
def _instr(text: str) -> str:
    return f'<w:r><w:instrText xml:space="preserve">{text}</w:instrText></w:r>'


def _fld(kind: str, inner: str = "") -> str:
    return f'<w:r><w:fldChar w:fldCharType="{kind}">{inner}</w:fldChar></w:r>'


_FFDATA = {
    "FORMTEXT": '<w:ffData><w:name w:val="F1"/><w:enabled/><w:textInput><w:default w:val="zqdefault"/></w:textInput></w:ffData>',
    "FORMDROPDOWN": ('<w:ffData><w:name w:val="F2"/><w:enabled/><w:ddList><w:result w:val="1"/><w:listEntry w:val="zqentry"/>'
                     '<w:listEntry w:val="zqchosen"/><w:listEntry w:val="zqother"/></w:ddList></w:ffData>'),
    "FORMCHECKBOX": '<w:ffData><w:name w:val="F3"/><w:enabled/><w:checkBox><w:sizeAuto/><w:checked/></w:checkBox></w:ffData>',
}
_FIELD_TOKENS = ("zqarg", "zqshown", "zqresult", "zqdefault", "zqentry", "zqchosen", "zqother", "check box")
_HEADING = '<w:pStyle w:val="Heading1"/>'


def _field_parts(kind: str, result: bool) -> tuple[str, str]:
    """(begin and instruction, then result and end) of one complex field of a kind."""
    head = _fld("begin", _FFDATA.get(kind, "")) + _instr(f" {kind} zqarg zqshown ")
    return head, (_fld("separate") + r("zqresult") if result else "") + _fld("end")


_POSITIONS = {
    "own_paragraph": lambda h, t: p(r("zqbefore")) + p(h + t) + p(r("zqafter")),
    "start_of_heading": lambda h, t: p(r("zqbefore")) + p(h + t + r(" zqafter"), _HEADING),
    "mid_paragraph": lambda h, t: p(r("zqbefore ") + h + t + r(" zqafter")),
    "nested_in_instruction": lambda h, t: p(r("zqbefore ") + _fld("begin") + _instr(" IF ") + h + t + _instr(' = 1 "x" "y" ')
                                            + _fld("separate") + r(" zqouter") + _fld("end") + r(" zqafter")),
    "nested_in_result": lambda h, t: p(r("zqbefore ") + _fld("begin") + _instr(" HYPERLINK zqtarget ") + _fld("separate")
                                       + h + t + _fld("end") + r(" zqafter")),
    "spanning_paragraphs": lambda h, t: p(r("zqbefore ") + h) + p(t + r(" zqafter"), _HEADING),
    "unterminated": lambda h, t: p(r("zqbefore ") + h + r(" zqafter")),
}


def _field_expectation(kind: str, result: bool, position: str) -> tuple[set[str], set[str]]:
    """(tokens carried, flagged census reasons), by class, written from the field contract:
    ECMA-376 17.16.5 for what each kind shows, 17.16.18 for a field that never ends."""
    cls = ex.FIELD_KINDS.get(kind, "unknown")
    if position == "unterminated":
        return set(), {"unterminated_field_text"}
    if position == "nested_in_instruction":  # inside an IF's instruction: never shown
        return {"zqouter"}, set()
    carried: set[str] = set()
    flags: set[str] = set()
    if cls in ("result", "computed") and result:
        carried.add("zqresult")
    if cls == "computed":
        flags.add("field_shown_not_carried")
    if cls == "unknown":
        flags.add("unknown_field_text")
    if cls == "instruction":
        if result or position == "spanning_paragraphs":
            flags.add("field_shown_not_carried")
        else:
            carried.add("zqshown")
    if kind == "FORMTEXT":  # the result, else the default when the result is empty (17.16.10)
        carried.add("zqresult" if result else "zqdefault")
    if kind == "FORMDROPDOWN":
        carried.add("zqchosen")
    if kind == "FORMCHECKBOX":
        carried.add("check box")
    if kind in ("FORMDROPDOWN", "FORMCHECKBOX") and result:
        flags.add("field_shown_not_carried")
    return carried, flags


@pytest.mark.parametrize("kind", [*sorted(ex.FIELD_KINDS), "ZQUNLISTED", ""])
def test_every_field_kind_in_every_position_carries_or_counts_each_word(kind: str, tmp_path: Path) -> None:
    """No word Word shows in or around a field is lost without a flag: words before and after the
    field are carried in every position (a heading that starts with a field mark too), and the
    field's own text is carried, counted, or counted and flagged as its kind's class says."""
    for position, build_body in _POSITIONS.items():
        for result in (True, False):
            body = build_body(*_field_parts(kind, result))
            doc = ex.extract(package(tmp_path / f"{position}-{result}.docx", body))
            lines = [x for x in doc["lines"] if x["where"] == "body"]
            text = "\n".join(x["text"] for x in lines)
            census = doc["counts"]["census"]
            carried, flags = _field_expectation(kind, result, position)
            where = (kind, position, result)
            assert census["balanced"], (where, census["unaccounted"], census["counted_twice"])
            assert "zqbefore" in text and "zqafter" in text, where
            assert {t for t in (*_FIELD_TOKENS, "zqouter") if t in text} == carried, where
            assert set(census["flagged"]) == flags, where
            if position in ("start_of_heading", "spanning_paragraphs"):
                heading = [x for x in lines if x["heading_level"] == 1]
                assert len(heading) == 1 and heading[0]["text"].endswith("zqafter"), where


def test_simple_fields_follow_the_same_table(tmp_path: Path) -> None:
    """w:fldSimple: the instruction is an attribute (a value unit of the census)."""
    def simple(instr: str, result: str = "") -> str:
        return f'<w:fldSimple w:instr="{instr}">{r(result) if result else ""}</w:fldSimple>'

    body = (p(r("zqa ") + simple(" MACROBUTTON NoMacro zqbutton ") + r(" zqb"))
            + p(r("zqc ") + simple(" GOTOBUTTON zqmark zqjump ", "zqcopy") + r(" zqd"))
            + p(r("zqe ") + simple(" PAGE ", "zqpage") + simple(" XE zqindex ", "zqhidden") + simple(" ZQUNLISTED ", "zqodd"))
            + p(r("zqf ") + simple(" FORMTEXT ", "zqtyped")))
    doc = extracted(tmp_path, body)
    # blanks inside a line are kept as written: the two around the field not carried stay
    assert texts(doc["lines"]) == ["zqa zqbutton zqb", "zqc  zqd", "zqe zqpage", "zqf zqtyped"]
    census = doc["counts"]["census"]
    assert census["balanced"] and census["value"]["total"] == 6 and census["value"]["carried"] == 1
    assert set(census["flagged"]) == {"field_shown_not_carried", "unknown_field_text"}


def test_form_fields_and_content_controls_show_their_values(tmp_path: Path) -> None:
    """Legacy form fields (ECMA-376 17.16.17): a drop-down list shows the entry its result (else
    default) names, a check box its state; the values not shown are counted. A content control
    shows its content; its list items, date and check box state are counted."""
    def form(kind: str, ffdata: str) -> str:
        return _fld("begin", f"<w:ffData>{ffdata}</w:ffData>") + _instr(f" {kind} ") + _fld("end")

    dd = '<w:ddList><w:default w:val="2"/><w:listEntry w:val="zqone"/><w:listEntry w:val="zqtwo"/><w:listEntry w:val="zqthree"/></w:ddList>'
    off = '<w:checkBox><w:default w:val="1"/><w:checked w:val="0"/></w:checkBox>'
    on_by_default = '<w:checkBox><w:default/></w:checkBox>'
    control = ('<w:sdt><w:sdtPr><w:dropDownList><w:listItem w:displayText="zqitem" w:value="1"/>'
               '<w:listItem w:displayText="zqpick" w:value="2"/></w:dropDownList></w:sdtPr>'
               '<w:sdtContent>' + r("zqpick ") + '</w:sdtContent></w:sdt>'
               '<w:sdt><w:sdtPr><w:date w:fullDate="2026-01-02T00:00:00Z"/></w:sdtPr><w:sdtContent>' + r("zqday")
               + '</w:sdtContent></w:sdt>')
    body = p(r("Pick ") + form("FORMDROPDOWN", dd) + r(" then ") + form("FORMCHECKBOX", off) + r(" and ")
             + form("FORMCHECKBOX", on_by_default)) + p(control)
    doc = extracted(tmp_path, body)
    assert texts(doc["lines"]) == ["Pick zqthree then [check box: not checked] and [check box: checked]",
                                   "zqpick zqday"]
    census = doc["counts"]["census"]
    assert census["balanced"] and not census["flagged"]
    assert census["value"]["counted"] == {"control_list_entries": 2, "control_values": 1, "form_list_entries": 2}


def test_a_table_of_contents_ending_in_a_heading_keeps_the_heading_and_the_words_around_it(tmp_path: Path) -> None:
    body = (p(r("Contents follow ") + _fld("begin") + _instr(' TOC \\o "1-3" ') + _fld("separate") + r("zqentry\t2"))
            + p(r("zqsecond\t3")) + p(_fld("end") + r("Restart the scheduler"), _HEADING) + p(r("Step text")))
    doc = extracted(tmp_path, body)
    assert [(x["text"], x["heading_level"]) for x in doc["lines"]] == [
        ("Contents follow", None), ("Restart the scheduler", 1), ("Step text", None)]
    assert doc["counts"]["census"]["text"]["counted"] == {"field_codes": 1, "toc_cached_text": 2}
    assert doc["counts"]["dropped"]["toc_cached_paragraphs"] == 1


def test_a_text_box_anchored_inside_a_table_of_contents_keeps_its_words(tmp_path: Path) -> None:
    """A text box is a story of its own: an open field of its anchor paragraph does not reach it."""
    body = (p(r("zqanchor ") + textbox(p(r("zqboxword"))) + _fld("begin") + _instr(' TOC \\o "1-3" ')
              + _fld("separate") + r("zqentry")) + p(r("zqentry2") + _fld("end")) + p(r("zqafter")))
    doc = extracted(tmp_path, body)
    assert [(x["where"], x["text"]) for x in doc["lines"]] == [
        ("body", "zqanchor"), ("textbox", "zqboxword"), ("body", "zqafter")]
    assert doc["counts"]["census"]["text"]["counted"]["toc_cached_text"] == 2


def test_field_data_and_picture_bullets_are_no_false_alarm(tmp_path: Path) -> None:
    body = p(r("Total ") + _fld("begin", "<w:fldData>AAECAwQ=</w:fldData>") + _instr(" = 1+1 ") + _fld("separate")
             + r("2") + _fld("end"))
    nums = (XML + f'<w:numbering {NS}><w:numPicBullet w:numPicBulletId="0"><w:pict><v:shape><v:imagedata r:id="rIdB"/>'
            '</v:shape></w:pict></w:numPicBullet></w:numbering>')
    doc = extracted(tmp_path, body, numbering=nums)
    census = doc["counts"]["census"]
    assert texts(doc["lines"]) == ["Total 2"] and census["balanced"] and not census["flagged"]


# ---- numbering at every level: ECMA-376 17.9.10, 17.9.25, 17.9.26 with MS-OI29500 2.1.282, 2.1.292
def _nine_levels(fmt: str = "decimal", text: str = "own", restart: dict[int, str] | None = None) -> str:
    out = ""
    for k in range(9):
        own = f"%{k + 1}." if text == "own" else ".".join(f"%{j + 1}" for j in range(k + 1)) + "."
        extra = f'<w:lvlRestart w:val="{restart[k]}"/>' if restart and k in restart else ""
        out += (f'<w:lvl w:ilvl="{k}"><w:start w:val="1"/><w:numFmt w:val="{fmt}"/>{extra}'
                f'<w:lvlText w:val="{own}"/></w:lvl>')
    return out


def _items(levels: list[int], nid: int | list[int] = 1) -> str:
    nids = nid if isinstance(nid, list) else [nid] * len(levels)
    return "".join(p(r(f"item {i}"), f'<w:numPr><w:ilvl w:val="{lv}"/><w:numId w:val="{n}"/></w:numPr>')
                   for i, (lv, n) in enumerate(zip(levels, nids, strict=True)))


def _labels(tmp_path: Path, levels_xml: str, nums: str, body: str) -> list[tuple[str | None, str | None]]:
    got = lines_of(tmp_path, body, numbering=numbering(nums, levels=levels_xml))
    return [(x["num_label"], x["num_unrendered"]) for x in got]


def _walk(level: int) -> list[int]:
    """Down to the level, the level again, its parent, the level (a restart), a deeper level,
    the level (not restarted by a deeper one)."""
    if level == 0:
        return [0, 0, 1, 0]
    return [*range(level + 1), level, level - 1, level, *([level + 1] if level < 8 else []), level]


def _walk_labels(level: int, first: str, second: str) -> list[str]:
    if level == 0:
        return [first, second, "1.", "3." if first == "1." else _next(second)]
    return ["1."] * level + [first, second, "2.", first, *(["1."] if level < 8 else []), second]


def _next(label: str) -> str:
    return {"6.": "7.", "B)": "C)"}[label]


@pytest.mark.parametrize("level", range(9))
def test_every_level_counts_restarts_and_takes_its_overrides(level: int, tmp_path: Path) -> None:
    plain = '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>'
    assert _labels(tmp_path, _nine_levels(), plain, _items(_walk(level))) == [
        (x, None) for x in _walk_labels(level, "1.", "2.")]
    started = (f'<w:num w:numId="1"><w:abstractNumId w:val="0"/><w:lvlOverride w:ilvl="{level}">'
               '<w:startOverride w:val="5"/></w:lvlOverride></w:num>')
    # a restart under a start override is open between the editions: flagged from there on
    flagged = ("", "restart_under_start_override")
    expected = ([("1.", None)] * level + [("5.", None), ("6.", None), ("2.", None), flagged,
                                         *([("1.", None)] if level < 8 else []), flagged]
                if level else [(x, None) for x in ("5.", "6.", "1.", "7.")])
    assert _labels(tmp_path, _nine_levels(), started, _items(_walk(level))) == expected
    redefined = (f'<w:num w:numId="1"><w:abstractNumId w:val="0"/><w:lvlOverride w:ilvl="{level}"><w:lvl w:ilvl="{level}">'
                 f'<w:start w:val="1"/><w:numFmt w:val="upperLetter"/><w:lvlText w:val="%{level + 1})"/></w:lvl>'
                 '</w:lvlOverride></w:num>')
    want = ["1."] * level + ["A)", "B)", "2.", "A)", *(["1."] if level < 8 else []), "B)"] if level else ["A)", "B)", "1.", "C)"]
    assert _labels(tmp_path, _nine_levels(), redefined, _items(_walk(level))) == [(x, None) for x in want]
    # a start written in a level override is ignored by Word (MS-OI29500 2.1.292 b): not settled
    moved = redefined.replace('<w:start w:val="1"/><w:numFmt', '<w:start w:val="3"/><w:numFmt')
    got = _labels(tmp_path, _nine_levels(), moved, _items(_walk(level)))
    assert [g for g, lv in zip(got, _walk(level), strict=True) if lv == level] == [("", "override_level_start")] * (
        _walk(level).count(level))


@pytest.mark.parametrize(("rule", "want"), [
    ("1", ["1.", "1.", "1.", "1.", "2.", "2.", "3.", "2.", "4.", "2.", "1."]),
    ("2", ["1.", "1.", "1.", "1.", "2.", "2.", "3.", "2.", "1.", "2.", "1."]),
    ("3", ["1.", "1.", "1.", "1.", "2.", "2.", "1.", "2.", "1.", "2.", "1."]),
    ("0", ["1.", "1.", "1.", "1.", "2.", "2.", "3.", "2.", "4.", "2.", "5."]),
])
def test_level_restart_names_the_level_that_restarts_it(rule: str, want: list[str], tmp_path: Path) -> None:
    """17.9.10 with MS-OI29500 2.1.282 c: lvlRestart r restarts the level whenever a level up to
    r - 1 is used; 0 never; no element: any higher level."""
    got = _labels(tmp_path, _nine_levels(restart={3: rule}), '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>',
                  _items([0, 1, 2, 3, 3, 2, 3, 1, 3, 0, 3]))
    assert got == [(x, None) for x in want]


def test_a_restart_rule_naming_a_level_not_higher_is_flagged(tmp_path: Path) -> None:
    got = _labels(tmp_path, _nine_levels(restart={3: "4", 8: "8"}), '<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>',
                  _items([0, 1, 2, 3, 3, 2, 8]))
    assert got[:3] == [("1.", None)] * 3 and got[5] == ("2.", None)
    assert [got[3], got[4], got[6]] == [("", "level_restart_rule")] * 3


def test_a_list_that_continues_another_shares_the_count_and_takes_its_own_overrides(tmp_path: Path) -> None:
    nums = ('<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num><w:num w:numId="2"><w:abstractNumId w:val="0"/>'
            '<w:lvlOverride w:ilvl="2"><w:startOverride w:val="7"/></w:lvlOverride></w:num>')
    got = _labels(tmp_path, _nine_levels(text="path"), nums,
                  _items([0, 1, 2, 2, 2, 1, 2, 2], [1, 1, 1, 2, 2, 2, 2, 1]))
    flagged = ("", "restart_under_start_override")  # list 2 restarts level 3 under its own override
    assert got == [(x, None) for x in ("1.", "1.1.", "1.1.1.", "1.1.7.", "1.1.8.", "1.2.")] + [flagged, flagged]


def test_a_count_mixing_a_redefined_level_with_another_list_is_flagged(tmp_path: Path) -> None:
    nums = ('<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num><w:num w:numId="2"><w:abstractNumId w:val="0"/>'
            '<w:lvlOverride w:ilvl="0"><w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="upperRoman"/>'
            '<w:lvlText w:val="%1."/></w:lvl></w:lvlOverride></w:num>')
    got = _labels(tmp_path, _nine_levels(), nums, _items([0, 0, 0], [1, 1, 2]))
    assert got == [("1.", None), ("2.", None), ("", "override_shared_count")]


# ---- the label check reads the labels the Markdown prints
def _numbered_doc(tmp_path: Path) -> dict[str, Any]:
    levels = ('<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="upperRoman"/><w:lvlText w:val="Step %1:"/></w:lvl>'
              '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%1.%2)"/></w:lvl>')
    nums = numbering('<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>', levels=levels)

    def item(text: str, level: int) -> str:
        return p(r(text), f'<w:numPr><w:ilvl w:val="{level}"/><w:numId w:val="1"/></w:numPr>')

    cell = table([[p(r("Who")), p(r("What"))], [p(r("Operator")), item("Halt the reader", 1)]])
    return _render(tmp_path, item("Stop", 0) + item("Drain", 1) + item("Start", 0) + cell, numbering=nums)


def _check(tmp_path: Path, capsys) -> dict[str, Any]:
    out = tmp_path / "out"
    capsys.readouterr()
    code = cli(["check", str(out / "SITE-TEST-01.md"), "--lines", str(out / "in.lines.json"), "--roles", str(out / "in.roles.txt")])
    return {"exit": code, **json.loads(capsys.readouterr().out)}


def test_the_label_check_reads_the_printed_label_not_the_record(tmp_path: Path, capsys) -> None:
    run = _numbered_doc(tmp_path)
    assert run["codes"] == [0, 0, 0, 0]
    got = _check(tmp_path, capsys)
    assert (got["exit"], got["labels_checked"], got["labels_mismatched"]) == (0, 4, 0)
    # a label changed the same way in the lines file and the Markdown, its record untouched
    out = tmp_path / "out"
    lines_file, md = out / "in.lines.json", out / "SITE-TEST-01.md"
    doc = json.loads(lines_file.read_text(encoding="utf-8"))
    for line in doc["lines"]:
        if line["kind"] == "p" and line["num_label"] == "I.a)":
            line["num_label"] = "I.b)"
        if line["kind"] == "tbl":
            line["rows"] = [[c.replace("II.a)", "II.b)") for c in row] for row in line["rows"]]
    lines_file.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")
    md.write_text(md.read_text(encoding="utf-8").replace("I.a)", "I.b)"), encoding="utf-8")  # II.a) too
    got = _check(tmp_path, capsys)
    assert (got["exit"], got["missing"], got["extra"], got["labels_mismatched"]) == (1, 0, 0, 2)


def test_a_formatter_wrong_the_same_way_everywhere_fails_render(tmp_path: Path, monkeypatch) -> None:
    from mainframe_rag.tools.docx_unify import numbering as nb

    real = nb.format_number
    monkeypatch.setattr(nb, "format_number", lambda n, fmt: "III" if (fmt, n) == ("upperRoman", 2) else real(n, fmt))
    run = _numbered_doc(tmp_path)
    assert run["codes"][2] != 0 and run["report"] == {}


# ---- bounded time
def test_many_vml_pictures_in_one_drawing_take_linear_time(tmp_path: Path) -> None:
    import time

    def seconds(n: int) -> float:
        shapes = "".join(f'<v:shape alt="p{i}"><v:imagedata r:id="rId1"/></v:shape>' for i in range(n))
        path = package(tmp_path / f"v{n}.docx", p(f"<w:r><w:pict>{shapes}</w:pict></w:r>"))
        best = float("inf")
        for _ in range(2):
            start = time.perf_counter()
            doc = ex.extract(path)
            best = min(best, time.perf_counter() - start)
        assert doc["counts"]["images"]["total"] == n
        return best

    small, large = seconds(500), seconds(4000)
    assert large / small < 20  # linear: about 8; the quadratic lookup it replaces: about 64


# ---- boundaries
def test_the_tool_loads_only_the_standard_library_and_no_pdf_or_model_library() -> None:
    probe = ("import importlib, json, sys\n"
             "importlib.import_module('mainframe_rag.tools.docx_unify.cli')\n"
             "print(json.dumps(sorted({m.split('.')[0] for m in sys.modules if not m.startswith('_')}"
             " - set(sys.stdlib_module_names))))\n")
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False,
                          env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin"})
    assert done.returncode == 0, done.stderr[-800:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == ["mainframe_rag"]


def test_the_tool_never_loads_ingest_retrieve_or_the_agent() -> None:
    """The launch boundary: the tool's command line loads no agent, ingest or retrieve module."""
    probe = ("import importlib, json, sys\n"
             "importlib.import_module('mainframe_rag.tools.docx_unify.cli')\n"
             "print(json.dumps(sorted(m for m in sys.modules if m.split('.')[:2] in"
             " (['mainframe_rag', 'agent'], ['mainframe_rag', 'ingest'], ['mainframe_rag', 'retrieve']))))\n")
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False,
                          env={"PYTHONPATH": str(SRC), "PATH": "/usr/bin:/bin"})
    assert done.returncode == 0, done.stderr[-800:]
    assert json.loads(done.stdout.strip().splitlines()[-1]) == []


def test_the_doc_id_stem_shape_is_the_citations_own() -> None:
    from mainframe_rag.agent.cites import _GENERIC_STEM_LED_RE

    assert unified.STEM_LED_RE.pattern == _GENERIC_STEM_LED_RE.pattern


def test_nothing_in_ingest_retrieve_or_agent_imports_the_tool() -> None:
    offenders = [str(path.relative_to(SRC)) for area in ("ingest", "retrieve", "agent")
                 for path in (SRC / "mainframe_rag" / area).rglob("*.py")
                 if "docx_unify" in path.read_text(encoding="utf-8")]
    assert offenders == []


def test_an_english_unified_document_converts_with_the_markdown_converter(tmp_path: Path, capsys) -> None:
    """For a document in printable Latin-1 the existing converter is the next step; Hebrew waits."""
    from mainframe_rag.tools import text_to_pdf

    for fam, doc_id in (("F1styled", "SITE-F1STYLED-02"), ("F7hebrew", "SITE-F7HEBREW-02")):
        stem = build(fam, 1, 0 if fam == "F1styled" else 140, tmp_path)
        assert stem == doc_id
        run = run_pipeline(tmp_path / f"{stem}.docx", tmp_path / "md", stem)
        assert run["codes"] == [0, 0, 0, 0]
    capsys.readouterr()
    assert text_to_pdf.main(["markdown", "--src", str(tmp_path / "md" / "SITE-F1STYLED-02.md"),
                             "--out-dir", str(tmp_path / "pdf")]) == 0
    assert json.loads(capsys.readouterr().out)["bookmarks"] == 3
    assert text_to_pdf.main(["markdown", "--src", str(tmp_path / "md" / "SITE-F7HEBREW-02.md"),
                             "--out-dir", str(tmp_path / "pdf")]) == 2
    assert "printable Latin-1 only" in capsys.readouterr().err



# ---- every line render writes reads back through the ingest text reader as its author's text
# The reader's rule restated from its documentation (docs/ingest.md, section 2, "Text documents",
# on the text entry into ingest), written apart from the renderer: the characters it removes before
# it reads any structure, its line ends, front matter, fences, ATX headings of level 1 to 3 with
# their closing run and the heading-end escape, table rows and the line-start escape.
READER_REMOVED_AS_DOCUMENTED = ("U+0000-0008, U+000B, U+000C, U+000E-001F, U+007F, U+200B-200D, U+202A-202E, "
                                "U+2066-2069, U+FEFF")
READER_LINE_ENDS_AS_DOCUMENTED = "U+000A, U+000D, U+0085, U+2028, U+2029"


def _documented_points(listed: str) -> set[int]:
    points: set[int] = set()
    for item in listed.split(", "):
        first, _, last = item.removeprefix("U+").partition("-")
        points.update(range(int(first, 16), int(last or first, 16) + 1))
    return points


_GONE = _documented_points(READER_REMOVED_AS_DOCUMENTED)
_ENDS = _documented_points(READER_LINE_ENDS_AS_DOCUMENTED)
_MARK_STARTS = ("#", ">", "|", chr(96) * 3, "~~~")


def _reader_keeps(text: str) -> str:
    """The text without what the reader removes: a terminal escape sequence as a whole (ESC, '[',
    bytes 0x30-0x3F, bytes 0x20-0x2F, one final byte 0x40-0x7E), then each listed character."""
    out: list[str] = []
    i = 0
    while i < len(text):
        if text.startswith("\x1b[", i):
            j = i + 2
            while j < len(text) and "0" <= text[j] <= "?":
                j += 1
            while j < len(text) and " " <= text[j] <= "/":
                j += 1
            if j < len(text) and "@" <= text[j] <= "~":
                i = j + 1
                continue
        if ord(text[i]) not in _GONE:
            out.append(text[i])
        i += 1
    return "".join(out)


def _reader_lines(markdown: str) -> list[str]:
    text = _reader_keeps(markdown)
    lines: list[str] = []
    current: list[str] = []
    i = 0
    while i < len(text):
        if ord(text[i]) in _ENDS:
            lines.append("".join(current))
            current = []
            i += 2 if text.startswith("\r\n", i) else 1
        else:
            current.append(text[i])
            i += 1
    if current:
        lines.append("".join(current))
    return lines


def _atx_words(rest: str) -> str | None:
    """The stored words of an ATX heading of level 1 to 3 that has a letter or digit, else None."""
    level = len(rest) - len(rest.lstrip("#"))
    after = rest[level:]
    if not 1 <= level <= 6 or (after and after[0] not in " \t"):
        return None
    words = after.strip(" \t")
    core = words.rstrip("#")
    if core != words and (not core or core[-1] in " \t"):  # a closing run after a blank is no word
        words = core.rstrip(" \t")
    if level > 3 or not any(ch.isalnum() for ch in words):
        return None
    tail = words.rstrip("#")
    before = tail.rstrip("\\")
    if tail != words and before != tail and before[-1:] in (" ", "\t"):  # the heading-end escape
        words = before + words[len(before) + 1:]
    return words


def _reader_reads(markdown: str) -> list[tuple[str, str]]:
    """(stored text, how the line was read) for each line: heading, row, fence, fenced or line."""
    lines = _reader_lines(markdown)
    out: list[tuple[str, str]] = []
    start = 0
    if lines and lines[0].rstrip(" \t") == "---":
        close = next((k for k in range(1, len(lines)) if lines[k].rstrip(" \t") in ("---", "...")), None)
        if close is not None:
            out += [(x, "front matter") for x in lines[: close + 1]]
            start = close + 1
    fence: str | None = None
    for line in lines[start:]:
        if fence is not None:
            out.append((line, "fenced"))
            body = line.strip()
            if body and set(body) == {fence[0]} and len(body) >= len(fence):
                fence = None
            continue
        spaces = len(line) - len(line.lstrip(" "))
        rest = line[spaces:] if spaces <= 3 else None
        if rest is None:
            out.append((line, "line"))
            continue
        run = len(rest) - len(rest.lstrip(rest[:1])) if rest[:1] in (chr(96), "~") else 0
        if run >= 3 and not (rest[0] == chr(96) and chr(96) in rest[run:]):
            fence = rest[:run]
            out.append((line, "fence"))
        elif (words := _atx_words(rest)) is not None:
            out.append((words, "heading"))
        elif rest.startswith("|"):
            out.append((line.replace("\\|", "|"), "row"))
        elif rest.startswith("\\") and rest[1:].startswith((*_MARK_STARTS, "\\")):
            out.append((line[:spaces] + rest[1:], "line"))
        else:
            out.append((line, "line"))
    return out


_LS, _PS, _NEL, _CR = chr(0x2028), chr(0x2029), chr(0x85), "\r"
_ZW, _BOM, _RLI, _PDI, _LRE, _PDF, _DEL, _RLM = (chr(c) for c in (0x200B, 0xFEFF, 0x2067, 0x2069, 0x202A, 0x202C,
                                                                 0x7F, 0x200F))
_LINE_ENDS_RE = "[\n\r" + _NEL + _LS + _PS + "]"


def _carried_lines(author: str) -> list[str]:
    """The author's paragraph as the tool declares it carries it: every line end ends a line, each
    line keeps its leading blanks and loses its trailing ones, and empty lines at either end of the
    paragraph are dropped."""
    lines = [re.sub(r"[ \t\xa0]+$", "", x) for x in re.split(_LINE_ENDS_RE, author)]
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return lines


def _as_carried(author: str) -> str:
    """The paragraph in a kind that holds one line (title, heading, label, a wrapped table cell):
    its lines joined by one blank."""
    return " ".join(_carried_lines(author))


_TICKS = chr(96) * 3
_SCRIPTS = {"latin": ("Tk run JOB1 now", "then check"), "hebrew": ("שלב הפעלה מחדש", "ואז בדוק"),
            "mixed": ("שלב RUN JOB1 עכשיו", "then בדוק RC=0")}
_CASES = {  # name: the author's paragraph ({w} and {v}: words of the script)
    "hash": "# {w}", "hashes": "### {w}", "hash_digit": "#5 {w}", "ticks": _TICKS + " {w}", "tildes": "~~~ {w}",
    "quote": "> {w}", "bar": "| {w} | {v}", "backslash_hash": "\\# {w}", "backslash_ticks": "\\" + _TICKS + " {w}",
    "backslash_bar": "\\| {w}", "two_backslashes": "\\\\srv\\share {w}", "backslash_letter": "\\x {w}",
    "ends_hash": "{w} #", "ends_hashes": "{w} ###", "ends_backslash_hash": "{w} \\#",
    "ends_two_backslashes_hash": "{w} \\\\#", "ends_hash_then_pdi": "{w} #" + _PDI, "ends_hash_then_zw": "{w} #" + _ZW,
    "ends_hash_blank_zw": "{w} # " + _ZW, "ends_backslash": "{w} \\", "ends_bar": "{w} |", "mid_hash": "{w} # {v}",
    "zw_hash": _ZW + "# {w}", "bom_ticks": _BOM + _TICKS + " {w}", "rli_hash": _RLI + "# {w}" + _PDI,
    "lre_bar": _LRE + "| {w} | {v}" + _PDF, "del_hash": _DEL + "# {w}", "zw_blank_hash": _ZW + " # {w}",
    "zw_backslash_hash": _ZW + "\\# {w}", "backslash_zw_hash": "\\" + _ZW + "# {w}", "rlm_hash": _RLM + "# {w}",
    "ls_hash": "{w}" + _LS + "# {v}", "ps_ticks": "{w}" + _PS + _TICKS + " {v}", "nel_backslash": "{w}" + _NEL + "\\# {v}",
    "cr_heading": "{w}" + _CR + "## {v}", "blank_ls_blank": "{w} " + _LS + " # {v}",
    "blanks": "{w}   {v}", "tab": "{w}\t{v}", "nbsp": "{w}\xa0\xa0{v}", "jcl": "//STEP1    EXEC PGM=IEFBR14   {w}",
}


def _authors(script: str) -> list[str]:
    w, v = _SCRIPTS[script]
    return [case.replace("{w}", f"{w} {k}").replace("{v}", v) for k, case in enumerate(_CASES.values())]


def _xml_text(text: str) -> str:
    from xml.sax.saxutils import escape

    return escape(text).replace("\r", "&#13;")


def _note_ref(k: int) -> str:
    return f'<w:r><w:footnoteReference w:id="{k}"/></w:r>'


def _notes_part(bodies: list[str]) -> str:
    return (XML + f"<w:footnotes {NS}>" + "".join(f'<w:footnote w:id="{k}">{b}</w:footnote>' for k, b in enumerate(bodies, 1))
            + "</w:footnotes>")


def _kind_case(kind: str, authors: list[str]) -> tuple[str, dict[str, Any], dict[str, str], list[tuple[str, str]], str]:
    """(body, parts, roles, the reads the reader must make, the part of the document they are in):
    one document holding every case in one line kind."""
    view = [_reader_keeps(_as_carried(a)) for a in authors]
    rows = [[_reader_keeps(x) for x in _carried_lines(a)] for a in authors]  # a kind that keeps lines
    para = {"text": "TEXT", "step": "STEP", "pre": "PRE", "warn": "WARN", "sub": "SUB", "step_label": "STEP_LABEL",
            "pre_label": "PRE_LABEL", "section": "SECTION", "proc": "PROC"}
    if kind in para:
        body = "".join(p(r(_xml_text(a))) for a in authors)
        if kind in ("section", "proc"):
            reads = [(x.strip(" \t"), "heading") for x in view]
        elif kind in ("step_label", "pre_label"):
            reads = [("#### " + x, "line") for x in view]
        else:  # one Markdown line per line the author wrote; a sub-step's first line is indented
            reads = [((("   " if kind == "sub" and i == 0 else "") + x), "line") for ls in rows for i, x in enumerate(ls)]
        if kind == "proc":  # under a section: ### lines
            body = p(r("Tk section")) + body
            reads = [("Tk section", "heading"), *reads]
        return body, {}, {"body": para[kind], "first": "SECTION" if kind == "proc" else para[kind]}, reads, "body"
    if kind in ("note_first", "note_continued", "endnote_first", "endnote_continued"):
        end = kind.startswith("endnote")

        def ref(k: int) -> str:
            return f'<w:r><w:endnoteReference w:id="{k}"/></w:r>' if end else _note_ref(k)

        body = "".join(p(r(f"Tk anchor {k}") + ref(k)) for k in range(1, len(authors) + 1))
        notes = [p(r(_xml_text(a))) if kind.endswith("first") else p(r(f"Tk note {k}")) + p(r(_xml_text(a)))
                 for k, a in enumerate(authors, 1)]
        reads = []
        for k, ls in enumerate(rows, 1):
            reads.append((f"Tk anchor {k} [^{k}]", "line"))
            if kind.endswith("first"):
                reads += [(f"[^{k}]: " + ls[0], "line"), *((x, "line") for x in ls[1:])]
            else:
                reads += [(f"[^{k}]: Tk note {k}", "line"), *((x, "line") for x in ls)]
        if end:
            part = (XML + f"<w:endnotes {NS}>" + "".join(f'<w:endnote w:id="{k}">{b}</w:endnote>'
                                                         for k, b in enumerate(notes, 1)) + "</w:endnotes>")
            parts: dict[str, Any] = {"extra": {"word/endnotes.xml": part},
                                     "rels": [("rIdend", REL + "endnotes", "endnotes.xml")]}
        else:
            parts = {"footnotes": _notes_part(notes)}
        return body, parts, {"body": "TEXT", "first": "TEXT"}, reads, "body"
    if kind in ("t_data", "t_steps"):
        body = "".join(table([[p(r("Tk head")), p(r("Tk value"))], [p(r(_xml_text(a))), p(r(f"Tk x {k}"))]])
                       for k, a in enumerate(authors))
        reads = [y for k, x in enumerate(view) for y in (("| Tk head | Tk value |", "row"), (f"| {x} | Tk x {k} |", "row"))]
        return body, {}, {"body": kind.upper(), "first": kind.upper()}, reads, "body"
    if kind in ("t_layout", "t_box"):
        def cells(a: str, k: int) -> list[list[str]]:
            return [[p(r(_xml_text(a))), p(r(f"Tk x {k}"))]] if kind == "t_layout" else [[p(r(_xml_text(a)))]]

        body = "".join(table(cells(a, k), borders=False) for k, a in enumerate(authors))
        reads = [y for k, ls in enumerate(rows)
                 for y in ([*((x, "line") for x in ls), (f"Tk x {k}", "line")] if kind == "t_layout"
                           else [(x, "line") for x in ls])]
        return body, {}, {"body": kind.upper(), "first": kind.upper()}, reads, "body"
    if kind == "property":  # a custom document property per case, named by its number
        props = "".join(f'<property fmtid="{{D5CDD505-2E9C-101B-9397-08002B2CF9AE}}" pid="{k + 2}" name="Tk {k}">'
                        f"<vt:lpwstr>{_xml_text(a)}</vt:lpwstr></property>" for k, a in enumerate(authors))
        custom = (XML + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
                  'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">' + props
                  + "</Properties>")
        reads = [(f"Property Tk {k}: " + _reader_keeps(" ".join(a.split())), "line")
                 for k, a in enumerate(authors) if a.split()]
        return p(r("Tk body")), {"extra": {"docProps/custom.xml": custom}}, {"body": "TEXT", "first": "TEXT"}, reads, "block"
    assert kind in ("running_head", "running_foot")
    tag, label = ("hdr", "Header") if kind == "running_head" else ("ftr", "Footer")
    margin = XML + f"<w:{tag} {NS}>" + "".join(p(r(_xml_text(a))) for a in authors) + f"</w:{tag}>"
    fields = dict.fromkeys(" ".join(seg.split()) for a in authors for seg in re.split(r"[\t" + _LINE_ENDS_RE[1:], a))
    reads = [(f"{label}: " + _reader_keeps(x), "line") for x in fields if x]  # a repeated field: dropped, counted
    part = "header" if kind == "running_head" else "footer"
    return p(r("Tk body")), {part: margin}, {"body": "TEXT", "first": "TEXT"}, reads, "block"


_KINDS = ("text", "step", "pre", "warn", "sub", "step_label", "pre_label", "section", "proc", "note_first",
          "note_continued", "endnote_first", "endnote_continued", "t_data", "t_steps", "t_layout", "t_box",
          "running_head", "running_foot", "property")
_MARGINAL = ("property", "header", "footer", "footnote", "endnote")


def _split_reads(markdown: str) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    """The reader's reads of the header block (after the title line) and of the body, blank lines
    left out. The reader must see exactly the lines render wrote: no line end inside a line."""
    written = markdown.rstrip("\n").split("\n")
    reads = _reader_reads(markdown)
    assert len(reads) == len(written), "a character inside a line ends it for the reader"
    end = written.index("")
    return [x for x in reads[1:end] if x[0]], [x for x in reads[end:] if x[0]]


@pytest.mark.parametrize("script", sorted(_SCRIPTS))
@pytest.mark.parametrize("kind", _KINDS)
def test_every_line_kind_reads_back_as_the_authors_text(kind: str, script: str, tmp_path: Path) -> None:
    """Render, then the reader's documented rule, gives the author's text for every case and no
    structure the author did not write; a fence never opens. The author's text is what the tool
    declares it carries, less the characters the reader declares it removes."""
    body, parts, roles, want, where = _kind_case(kind, _authors(script))
    doc = ex.extract(package(tmp_path / "in.docx", body, **parts), allow_secret_like=True)
    first = next(x["n"] for x in doc["lines"] if x["where"] not in _MARGINAL)
    role_map = {x["n"]: ("TEXT" if x["where"] in _MARGINAL
                         else roles["first"] if x["n"] == first else roles["body"], "person", True) for x in doc["lines"]}
    markdown = unified.render(doc, role_map, "SITE-TEST-01", {})
    assert unified.word_check(markdown, "SITE-TEST-01.md", doc, role_map)["result"] == "pass"
    block, got = _split_reads(markdown)
    got = [x for x in block if x[0].startswith(("Header: ", "Footer: ", "Property Tk "))] if where == "block" else got
    wrong = [(k, g, w) for k, (g, w) in enumerate(zip(got, want, strict=False)) if g != w]
    assert not wrong and len(got) == len(want), (kind, script, wrong[:3], len(got), len(want))


def test_a_line_led_by_a_list_label_reads_back(tmp_path: Path) -> None:
    """A level text can print a mark first (#1, >1, |1, three backticks): the label is part of the
    line the escape is decided on."""
    texts_ = ("#%1", ">%1", "|%1", _TICKS + "%1", "\\%1")
    levels = "".join(f'<w:lvl w:ilvl="{k}"><w:start w:val="1"/><w:numFmt w:val="decimal"/>'
                     f'<w:lvlText w:val="{t}"/></w:lvl>' for k, t in enumerate(texts_))
    nums = numbering('<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>', levels=levels)
    body = p(r("Tk title"), '<w:pStyle w:val="Title"/>') + "".join(
        p(r(f"Tk item {k}"), f'<w:numPr><w:ilvl w:val="{k}"/><w:numId w:val="1"/></w:numPr>') for k in range(len(texts_)))
    doc = extracted(tmp_path, body, numbering=nums)
    roles = {x["n"]: ("TITLE" if x["n"] == 1 else "STEP", "person", True) for x in doc["lines"]}
    markdown = unified.render(doc, roles, "SITE-TEST-01", {})
    assert unified.word_check(markdown, "SITE-TEST-01.md", doc, roles)["result"] == "pass"
    _, got = _split_reads(markdown)
    labels = ["#1", ">1", "|1", _TICKS + "1", "\\1"]
    assert got == [(f"{lab} Tk item {k}", "line") for k, lab in enumerate(labels)]


_KEPT_MARKS = (chr(0x200E), chr(0x200F), chr(0x61C))


@pytest.mark.parametrize("script", sorted(_SCRIPTS))
def test_the_title_reads_back_or_is_refused(script: str, tmp_path: Path) -> None:
    """The title line: the author's title less the characters the reader removes (dropped and
    counted, never a reason to refuse), its blanks collapsed (as a citation shows it), the
    heading-end escape exact. The direction marks the reader keeps stay; a title holding another
    control or format character is refused at render, never written."""
    for k, author in enumerate(_authors(script)):
        title = " ".join(_reader_keeps(_as_carried(author)).split())
        doc = ex.extract(package(tmp_path / f"t{k}.docx", p(r(_xml_text(author))) + p(r("Tk body"))))
        roles = {x["n"]: ("TITLE" if x["n"] == 1 else "TEXT", "person", True) for x in doc["lines"]}
        written, _ = unified.title_of(doc, roles, "SITE-TEST-01")
        assert written == title, k
        if any(unicodedata.category(ch) in ("Cc", "Cf") and ch not in _KEPT_MARKS for ch in title):
            assert unified.title_problem(written) is not None, k
            continue
        if unified.title_problem(written) is not None:
            continue  # refused for a citation reason the title tests cover
        markdown = unified.render(doc, roles, "SITE-TEST-01", {})
        assert unified.word_check(markdown, "SITE-TEST-01.md", doc, roles)["result"] == "pass", k
        assert _reader_reads(markdown)[0] == (title, "heading"), k
        removed = len(_as_carried(author)) - len(_reader_keeps(_as_carried(author)))
        report = unified.report(doc, roles, "SITE-TEST-01", unified.word_check(markdown, "x.md", doc, roles), [])
        assert report["changed_blanks"].get("title_removed_characters", 0) == removed, k


def test_the_tool_restates_the_readers_removed_characters_and_line_ends() -> None:
    """The tool decides each escape on the text the reader keeps; its list is its own constant
    (the tool never imports ingest) and equals the documented one."""
    listed = {k for a, b in unified.READER_REMOVED for k in range(a, b + 1)}
    assert listed == _GONE
    for point in [*range(0xD800), *range(0xE000, 0x10000)]:
        ch = chr(point)
        assert unified.reader_view(ch + "x") == (("" if point in _GONE else ch) + "x"), hex(point)
    assert unified.reader_view("\x1b[1;31m# x\x1b[0m") == "# x" == _reader_keeps("\x1b[1;31m# x\x1b[0m")
    assert {ord(ch) for ch in unified.READER_LINE_ENDS} == _ENDS


def test_blanks_inside_a_line_are_kept_and_every_changed_blank_is_counted(tmp_path: Path) -> None:
    """Runs of blanks, tabs and no-break spaces inside a line are written as the author typed them
    (a JCL card keeps its columns), and so are the blanks a line starts with; a line end inside a
    paragraph starts a new Markdown line. Blanks at a line's end, and empty lines at either end of a
    paragraph, are dropped and counted."""
    jcl = "//STEP1    EXEC PGM=IEFBR14,REGION=0M"
    body = (p(r("Tk blanks"), '<w:pStyle w:val="Title"/>') + p(r(jcl)) + p(r("Tk\xa0\xa0two\tcols   x")) + p(r("  Tk edge\t"))
            + p(r("Tk a" + _LS + "Tk b")) + p(r("Tk c") + "<w:r><w:br/></w:r>" + r("  Tk d  ") + "<w:r><w:br/></w:r>"))
    run = _render(tmp_path, body)
    assert run["codes"] == [0, 0, 0, 0]
    assert texts(run["doc"]["lines"]) == ["Tk blanks", jcl, "Tk\xa0\xa0two\tcols   x", "  Tk edge", "Tk a\nTk b",
                                          "Tk c\n  Tk d"]
    md = run["markdown"].split("\n")
    body_md = md[md.index("") + 1:]
    # the indented paragraph is written right under the line before it, so the reader keeps its indent
    assert body_md == [jcl, "", "Tk\xa0\xa0two\tcols   x", "  Tk edge", "", "Tk a", "Tk b", "", "Tk c", "  Tk d", ""]
    assert _stored_body(run["markdown"]) == [jcl, "Tk\xa0\xa0two\tcols   x", "  Tk edge", "Tk a", "Tk b", "Tk c", "  Tk d"]
    blanks = run["doc"]["counts"]["census"]["changed_blanks"]
    assert blanks == {"edge_line_breaks_dropped": 1, "trailing_blanks_dropped": 2}
    assert run["report"]["changed_blanks"] == blanks
    assert not {"lines_joined", "leading_blanks_dropped"} & set(run["report"]["needs_person_because"])


# ---- text the author put on separate lines, or kept as separate words, is never joined silently
def _stored_body(markdown: str) -> list[str]:
    """The body as the reader stores it, restated from its documentation (docs/ingest.md, section 2):
    each line as the reader reads it, then the chunker's paragraph rule: a paragraph, the lines
    between empty lines, loses the blanks before its first line. Empty lines are left out."""
    written = markdown.rstrip("\n").split("\n")
    reads = _reader_reads(markdown)
    assert len(reads) == len(written)
    out: list[str] = []
    first = True
    for text, _ in reads[written.index(""):]:
        if not text.strip():
            first = True
            continue
        out.append(text.lstrip() if first else text)
        first = False
    return out


# An 80-column JCL sample: sequence numbers in columns 73-80, a continuation card, an in-stream card
# that must not start in column 1, and the end-of-data card (synthetic, written for this test).
_CARDS = ["//TKJOB01  JOB (ACCT),'TK',CLASS=A,MSGCLASS=X                           00010000",
          "//STEP01   EXEC PGM=IEBGENER                                            00020000",
          "//SYSUT1   DD DSN=TK.INPUT.DATA,DISP=SHR,                               00030000",
          "//            UNIT=SYSDA                                                00040000",
          "//SYSIN    DD *                                                         00050000",
          "  GENERATE MAXFLDS=1                                                    00060000",
          "/*                                                                      00070000"]
_BR = "<w:r><w:br/></w:r>"
_MONO = '<w:rFonts w:ascii="Courier New" w:hAnsi="Courier New"/>'


def _tab_runs(card: str) -> str:
    """A card typed with Word tabs where the sample has a run of blanks."""
    return "<w:r><w:tab/></w:r>".join(r(_xml_text(part)) for part in re.split(r" {2,}", card))


def _layout(typing: str) -> tuple[str, list[str]]:
    """(body, the lines the author laid out) for one way of typing the sample."""
    cards = [_xml_text(c) for c in _CARDS]
    lead = p(r("Tk run this job")) + p(r("Tk then check the output"))
    if typing == "paragraph_per_card":
        return lead + "".join(p(r(c)) for c in cards), _CARDS
    if typing == "line_breaks":
        return lead + p(_BR.join(r(c) for c in cards)), _CARDS
    if typing == "table_cell":
        return lead + table([["".join(p(r(c)) for c in cards)]], borders=False), _CARDS
    if typing == "table_cell_beside_a_note":
        return lead + table([["".join(p(r(c)) for c in cards), p(r("Tk note"))]], borders=False), _CARDS
    if typing == "text_box":
        return lead + p(r("Tk anchor") + textbox("".join(p(r(c)) for c in cards))), _CARDS
    if typing == "tabs":
        tabbed = [re.sub(r" {2,}", "\t", c) for c in _CARDS]
        return lead + "".join(p(_tab_runs(c)) for c in _CARDS), tabbed
    if typing == "monospaced":
        return lead + "".join(p(r(c, _MONO)) for c in cards), _CARDS
    assert typing == "indented_card_after_prose"
    return p(r("Tk then type the card")) + p(r(cards[5])) + p(r("Tk and save")), ["Tk then type the card", _CARDS[5]]


_TYPINGS = ("paragraph_per_card", "line_breaks", "table_cell", "table_cell_beside_a_note", "text_box", "tabs",
            "monospaced", "indented_card_after_prose")


@pytest.mark.parametrize("typing", _TYPINGS)
def test_a_jcl_sample_keeps_one_card_per_line_with_its_columns(typing: str, tmp_path: Path) -> None:
    """However the author typed the sample, each card is its own Markdown line with its columns and
    its indent, and the reader stores it so; nothing is joined, so nothing is counted or flagged."""
    body, cards = _layout(typing)
    run = _render(tmp_path, p(r("Tk Job sample"), '<w:pStyle w:val="Title"/>') + body)
    assert run["codes"] == [0, 0, 0, 0]
    md = run["markdown"].split("\n")
    stored = _stored_body(run["markdown"])
    for card in cards:
        assert card in md, (typing, card)
        assert card in stored, (typing, card)
    order = [stored.index(c) for c in cards]
    assert order == sorted(order) and len(set(order)) == len(cards)
    because = run["report"]["needs_person_because"]
    assert not {"lines_joined", "leading_blanks_dropped", "inferred_headings"} & set(because), (typing, because)
    assert "SECTION" not in {role for role, _, _ in run["roles"].values()}


def test_a_jcl_sample_in_a_wrapped_table_cell_is_joined_counted_and_flagged(tmp_path: Path) -> None:
    """A data or steps table row is one line, so the cell's lines are joined by one blank: counted
    and flagged for a person, never silent."""
    cell = "".join(p(r(_xml_text(c))) for c in _CARDS[:3]) + p(r("Tk a") + _BR + r("Tk b"))
    body = p(r("Tk Job sample"), '<w:pStyle w:val="Title"/>') + table([[p(r("Tk card")), p(r("Tk meaning"))],
                                                                       [cell, p(r("Tk x"))]])
    run = _render(tmp_path, body)
    assert run["codes"] == [0, 0, 0, 0]
    assert ("| " + " ".join(_CARDS[:3]) + " Tk a Tk b | Tk x |") in run["markdown"].split("\n")
    assert run["report"]["changed_blanks"]["cell_lines_joined"] == 4
    assert "lines_joined" in run["report"]["needs_person_because"]


def test_paragraphs_in_an_unwrapped_cell_are_lines_of_their_own(tmp_path: Path) -> None:
    """A layout or box cell is unwrapped to text: each paragraph, and each line break, is a line."""
    cell = p(r("Tk one")) + p(r("Tk two") + _BR + r("Tk three"))
    run = _render(tmp_path, p(r("Tk Box"), '<w:pStyle w:val="Title"/>') + table([[cell]], borders=False))
    assert run["codes"] == [0, 0, 0, 0]
    md = run["markdown"].split("\n")
    at = md.index("Tk one")
    assert md[at:at + 4] == ["Tk one", "Tk two", "Tk three", ""]
    assert "cell_lines_joined" not in run["report"]["changed_blanks"]


@pytest.mark.parametrize("kind", ["page", "column"])
def test_a_page_or_column_break_inside_a_paragraph_starts_a_new_line(kind: str, tmp_path: Path) -> None:
    """A page or column break never joins the words on either side: it ends the line like a line
    break, and is counted. In a heading, which holds one line, it is one blank, counted and flagged;
    at a paragraph's edge (a page break before a heading) it is an empty line, dropped and counted."""
    brk = f'<w:r><w:br w:type="{kind}"/></w:r>'
    body = (p(r("Tk Breaks"), '<w:pStyle w:val="Title"/>') + p(r("Step one TkP.") + brk + r("Step two TkQ."))
            + p(brk + r("Tk next part"), _HEADING) + p(r("Tk head a") + brk + r("Tk head b"), _HEADING) + p(r("Tk end")))
    run = _render(tmp_path, body)
    assert run["codes"] == [0, 0, 0, 0]
    md = run["markdown"].split("\n")
    assert "Step one TkP." in md and "Step two TkQ." in md and "## Tk next part" in md and "## Tk head a Tk head b" in md
    assert "Step one TkP.Step two TkQ." not in run["markdown"]
    assert run["doc"]["counts"]["read"]["page_and_column_breaks"] == 3
    changed = run["report"]["changed_blanks"]
    assert (changed["line_ends_as_blank"], changed["edge_line_breaks_dropped"]) == (1, 1)
    assert "lines_joined" in run["report"]["needs_person_because"]


def test_an_element_word_shows_between_two_words_never_joins_them(tmp_path: Path) -> None:
    """A symbol, an inline picture, a note reference or an equation that stands between two words is
    not written, so one blank is written in its place, counted; next to a blank nothing is added."""
    rels = [("rIdImg1", REL + "image", "media/image1.png")]
    sym = '<w:r><w:sym w:font="Wingdings" w:char="F0E0"/></w:r>'
    math = '<m:oMath xmlns:m="http://schemas.openxmlformats.org/officeDocument/2006/math"><m:r><m:t>x</m:t></m:r></m:oMath>'
    body = (p(r("Press") + sym + r("Enter")) + p(r("Compare") + picture(1, "rIdImg1", "Tk panel") + r("Tkpanel"))
            + p(r("Release") + _note_ref(1) + r("members")) + p(r("Set") + math + r("Tkvalue")) + p(r("Press ") + sym + r(" Tab")))
    doc = extracted(tmp_path, body, rels=rels, media=1, footnotes=_notes_part([p(r("Tk note"))]))
    got = [x["text"] for x in doc["lines"] if x["where"] == "body"]
    assert got == ["Press Enter", "Compare Tkpanel", "Release members", "Set Tkvalue", "Press  Tab"]
    assert doc["counts"]["census"]["changed_blanks"]["object_between_words_as_blank"] == 4


_ANCHOR = '<w:r><w:drawing><wp:anchor><wp:docPr id="7" name="Tk float"/></wp:anchor></w:drawing></w:r>'
_SHOWN_BETWEEN = {  # each stands between two words where Word shows something the lines do not carry
    "page number": "<w:r><w:pgNum/></w:r>",
    "date glyph": "<w:r><w:yearLong/></w:r>",
    "placeholder": ('<w:sdt><w:sdtPr><w:showingPlcHdr/></w:sdtPr><w:sdtContent>' + r("Tk click here")
                    + "</w:sdtContent></w:sdt>"),
    "computed field": _fld("begin") + _instr(" SYMBOL 183 ") + _fld("end"),
    "unknown field": _fld("begin") + _instr(" TKFIELD ") + _fld("separate") + r("Tk shown") + _fld("end"),
    "object": "<w:r><w:object/></w:r>",
    "inline VML picture": "<w:r><w:pict><v:shape/></w:pict></w:r>",
}


@pytest.mark.parametrize("site", sorted(_SHOWN_BETWEEN))
def test_every_element_shown_between_two_words_keeps_them_apart(site: str, tmp_path: Path) -> None:
    doc = extracted(tmp_path, p(r("Tkleft") + _SHOWN_BETWEEN[site] + r("Tkright")))
    assert next(x["text"] for x in doc["lines"] if x["where"] == "body") == "Tkleft Tkright", site
    assert doc["counts"]["census"]["changed_blanks"]["object_between_words_as_blank"] == 1, site


def test_a_floating_shape_or_text_box_inside_a_word_leaves_the_word_whole(tmp_path: Path) -> None:
    """A floating drawing or text box stands beside the text: Word shows the word around its anchor
    unbroken, so no blank is written there; the box's text is its own line."""
    doc = extracted(tmp_path, p(r("Com") + _ANCHOR + r("pare")) + p(r("Re") + textbox(p(r("Tk box"))) + r("lease")))
    got = [x["text"] for x in doc["lines"] if x["where"] in ("body", "textbox")]
    assert "Compare" in got and "Release" in got and "Tk box" in got, got
    assert "object_between_words_as_blank" not in doc["counts"]["census"]["changed_blanks"]


def test_a_custom_property_of_several_parts_keeps_its_parts_apart(tmp_path: Path) -> None:
    custom = (XML + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
              'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><property '
              'fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="2" name="Tk list"><vt:vector size="2" '
              'baseType="lpwstr"><vt:lpwstr>Tk one</vt:lpwstr><vt:lpwstr>Tk two</vt:lpwstr></vt:vector></property>'
              "</Properties>")
    doc = extracted(tmp_path, p(r("Tk body")), extra={"docProps/custom.xml": custom})
    assert [x["text"] for x in doc["lines"] if x["where"] == "property"] == ["Tk one Tk two"]


def _check_md(tmp_path: Path, markdown: str, doc: dict[str, Any], roles: dict[int, Any]) -> dict[str, Any]:
    return unified.word_check(markdown, "SITE-TEST-01.md", doc, roles)


def test_the_check_fails_when_a_line_is_removed_joined_split_or_reordered(tmp_path: Path) -> None:
    """The word check compares lines as well as words: the tool's own output passes; removing,
    joining, splitting or reordering a line fails it, a card with no letter or digit included."""
    cards = [*_CARDS[:6], "/*"]  # the end-of-data card without a sequence number: no letter or digit
    body = p(r("Tk Job sample"), '<w:pStyle w:val="Title"/>') + p(_BR.join(r(_xml_text(c)) for c in cards))
    doc = extracted(tmp_path, body)
    roles = {x["n"]: ("TITLE" if x["n"] == 1 else "TEXT", "person", True) for x in doc["lines"]}
    markdown = unified.render(doc, roles, "SITE-TEST-01", {})
    assert _check_md(tmp_path, markdown, doc, roles)["result"] == "pass"
    md = markdown.split("\n")
    k = md.index(cards[1])
    end = md.index("/*")
    edits = {
        "removed": md[:k] + md[k + 1:],
        "joined": md[:k] + [md[k] + " " + md[k + 1]] + md[k + 2:],
        "split": md[:k] + md[k].split("   ", 1) + md[k + 1:],
        "reordered": md[:k] + [md[k + 1], md[k]] + md[k + 2:],
        "end_card_removed": md[:end] + md[end + 1:],
        "end_card_joined": md[:end - 1] + [md[end - 1] + " " + md[end]] + md[end + 1:],
        "end_card_moved": md[:end - 1] + [md[end], md[end - 1]] + md[end + 1:],
    }
    for name, lines in edits.items():
        got = _check_md(tmp_path, "\n".join(lines), doc, roles)
        assert got["result"] == "fail", name
        if name in ("joined", "split"):
            assert got["missing"] == got["extra"] == 0 and got["lines_wrong"] >= 1, (name, got)
        if name.startswith("end_card"):  # a line with no letter or digit is compared as a word of its own
            assert got["missing"] + got["extra"] + got["lines_wrong"] >= 1, (name, got)


def test_a_lines_file_of_an_earlier_version_is_refused_and_the_next_ordinary_run_keeps_the_roles(
        tmp_path: Path, capsys) -> None:
    """A lines file of an earlier format is refused, saying to extract again; extracting again and
    proposing with the earlier roles file keeps a person's role on a line whose blanks changed (the
    key reads blanks as one), and render and check pass."""
    v1 = package(tmp_path / "v1.docx", p(r("Tk Backup"), '<w:pStyle w:val="Title"/>') + p(r("Tk check  the queue"))
                 + p(r("Tk body")))
    lines, roles = tmp_path / "in.lines.json", tmp_path / "in.roles.txt"
    assert cli(["extract", str(v1), "--out", str(lines)]) == 0
    assert cli(["propose", str(lines), "--out", str(roles)]) == 0
    doc = json.loads(lines.read_text(encoding="utf-8"))
    target = next(x for x in doc["lines"] if x["text"] == "Tk check  the queue")
    text = roles.read_text(encoding="utf-8")
    roles.write_text(text.replace(f"{target['n']} {target['key']} TEXT explicit plain text",
                                  f"{target['n']} {target['key']} WARN explicit person"), encoding="utf-8")
    old = dict(doc, format="docx-unify-lines/3")
    (tmp_path / "old.lines.json").write_text(json.dumps(old), encoding="utf-8")
    err = _refused(capsys, ["propose", str(tmp_path / "old.lines.json"), "--out", str(tmp_path / "o.roles.txt")])
    assert "extract the .docx again with this version" in err
    v2 = package(tmp_path / "v2.docx", p(r("Tk Backup"), '<w:pStyle w:val="Title"/>') + p(r("Tk check the  queue"))
                 + p(r("Tk body")))
    assert cli(["extract", str(v2), "--out", str(lines), "--replace"]) == 0
    capsys.readouterr()
    assert cli(["propose", str(lines), "--out", str(tmp_path / "k.roles.txt"), "--keep", str(roles)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert (receipt["kept"], receipt["kept_lines_gone"]) == (3, 0)
    doc = json.loads(lines.read_text(encoding="utf-8"))
    kept = unified.parse_roles((tmp_path / "k.roles.txt").read_text(encoding="utf-8"), doc, "k.roles.txt")
    assert kept[target["n"]] == ("WARN", "person", True)
    argv = ["render", str(lines), "--roles", str(tmp_path / "k.roles.txt"), "--doc-id", "SITE-TEST-01",
            "--out-dir", str(tmp_path)]
    assert cli(argv) == 0
    assert cli(["check", str(tmp_path / "SITE-TEST-01.md"), "--lines", str(lines), "--roles",
                str(tmp_path / "k.roles.txt")]) == 0


def test_a_roles_file_of_the_previous_lines_format_keeps_a_persons_roles_or_says_which_it_cannot(
        tmp_path: Path, capsys) -> None:
    """The keys below are the ones the previous version of the tool (lines format 3) wrote for
    these lines. propose --keep carries a person's role on each line whose earlier text can be told
    from the new one (a blank run, a line break, an indent, a cell's paragraphs, a tab); on the line
    that format joined at a page break it cannot, so it names that line and exits 1."""
    body = (p(r("Tk Backup"), '<w:pStyle w:val="Title"/>') + p(r("Tk check  the queue"))
            + p(r("Tk line one") + _BR + r("Tk line two")) + p(r("   Tk indented card"))
            + table([[p(r("Tk cell a")) + p(r("Tk cell b")), p(r("Tk x"))]], borders=False)
            + p(r("Tk plain body line")) + p(r("Tk trailing   ")) + p(r("Tk\ttabbed"))
            + p(r("Tk before") + '<w:r><w:br w:type="page"/></w:r>' + r("Tk after")))
    earlier = [(1, "efd0383d6c5f", "TITLE"), (2, "b75899f20a3a", "WARN"), (3, "2116c6a22946", "WARN"),
               (4, "366a7112dce2", "WARN"), (5, "5c8941acbf8c", "T_LAYOUT"), (6, "617d35b48c53", "WARN"),
               (7, "01e857797192", "WARN"), (8, "2e07de24a21d", "WARN"), (9, "30811e4ac30b", "WARN")]
    old_roles = tmp_path / "old.roles.txt"
    old_roles.write_text("".join(f"{n} {key} {role} explicit person | Tk\n" for n, key, role in earlier), encoding="utf-8")
    lines = tmp_path / "in.lines.json"
    assert cli(["extract", str(package(tmp_path / "in.docx", body), ), "--out", str(lines)]) == 0
    capsys.readouterr()
    assert cli(["propose", str(lines), "--out", str(tmp_path / "k.roles.txt"), "--keep", str(old_roles)]) == 1
    receipt = json.loads(capsys.readouterr().out)
    assert (receipt["kept"], receipt["kept_lines_gone"], receipt["person_roles_not_kept_at_lines"]) == (8, 1, [9])
    doc = json.loads(lines.read_text(encoding="utf-8"))
    kept = unified.parse_roles((tmp_path / "k.roles.txt").read_text(encoding="utf-8"), doc, "k.roles.txt")
    assert [kept[n] for n in range(1, 9)] == [(role, "person", True) for _, _, role in earlier[:8]]
    assert kept[9][1] != "person"


def test_a_refusal_prints_a_file_name_with_its_control_characters_escaped(tmp_path: Path, capsys) -> None:
    bad = tmp_path / "tk\x07bell\x1b[31mred.docx"
    bad.write_bytes(b"not a zip")
    err = _refused(capsys, ["extract", str(bad), "--out", str(tmp_path / "b.lines.json")])
    assert "\x07" not in err and "\x1b" not in err
    assert "tk\\x07bell\\x1b[31mred.docx: not a .docx package" in err
    settings = tmp_path / "s.json"
    settings.write_text(json.dumps({"style_roles": {"Tk": "BAD\x1b[31m"}}), encoding="utf-8")
    lines = tmp_path / "in.lines.json"
    assert cli(["extract", str(package(tmp_path / "in.docx", p(r("Tk body")))), "--out", str(lines)]) == 0
    err = _refused(capsys, ["propose", str(lines), "--out", str(tmp_path / "o.roles.txt"), "--settings", str(settings)])
    assert "\x1b" not in err and "BAD\\x1b[31m" in err


def test_lines_laid_out_in_columns_are_not_inferred_headings(tmp_path: Path) -> None:
    """All capitals make no heading of a line laid out in columns (a run of blanks or a tab inside it)
    or one that starts with a blank: a JCL card or a column listing. (Bold or a larger size still
    infer a heading there, for a person: see the generated heading cases.)"""
    from mainframe_rag.tools.docx_unify import structure

    body = (p(r("Tk Backup"), '<w:pStyle w:val="Title"/>') + p(r("RESTART THE READER")) + p(r("Tk body text here"))
            + "".join(p(r(_xml_text(c))) for c in _CARDS) + p(r("//STEP02\tEXEC PGM=IEFBR14"))
            + p(r("  INDENTED CAPITALS LINE")) + p(r("TWO  BLANK CAPITALS")))
    doc = extracted(tmp_path, body)
    roles = structure.propose(doc, structure.load_settings(None))
    got = {x["text"]: roles[x["n"]][0] for x in doc["lines"]}
    assert got["RESTART THE READER"] == "SECTION"
    assert all(role == "TEXT" for text, role in got.items() if text not in ("Tk Backup", "RESTART THE READER")), got
def test_blanks_kept_in_the_lines_change_no_role(tmp_path: Path) -> None:
    """The rules read each run of blanks, tabs and no-break spaces as one blank: a line written
    with the author's blanks gets the role the same words with single blanks get."""
    from mainframe_rag.tools.docx_unify import structure

    bold = "<w:b/>"

    def body(gap: str) -> str:
        return (p(r("Tk Backup"), '<w:pStyle w:val="Title"/>') + p(r("Tk Stopping the reader"), _HEADING)
                + p(r(f"Before{gap}you start:", bold)) + p(r(f"Tk check{gap}the queue"))
                + p(r("Steps:", bold)) + p(r(f"1.{gap}Stop the job")) + p(r(f"2){gap}Drain{gap}the queue"))
                + p(r(f"a){gap}Tk sub")) + p(r(f"Warning:{gap}Tk hot")) + p(r(f"Do{gap}not touch", bold))
                + p(r(f"Tk c{gap}") + '<w:fldSimple w:instr=" XE zqindex "/>' + r(f"{gap}Tk d"))
                + table([[p(r(f"Step{gap}")), p(r("Action"))], [p(r("1")), p(r(f"Tk{gap}go"))]]))

    want: list[str] = []
    for k, gap in enumerate((" ", "\t", "  ", "\xa0", " \xa0\t ")):
        (tmp_path / str(k)).mkdir()
        doc = extracted(tmp_path / str(k), body(gap))
        roles = structure.propose(doc, structure.load_settings(None))
        got = [roles[x["n"]][0] for x in doc["lines"]]
        want = want or got
        assert got == want, repr(gap)
    assert {"PRE_LABEL", "PRE", "STEP_LABEL", "STEP", "SUB", "WARN", "T_STEPS"} <= set(want), want


def test_running_heads_and_properties_are_written_collapsed_and_counted(tmp_path: Path) -> None:
    custom = (XML + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
              'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><property '
              'fmtid="{D5CDD505-2E9C-101B-9397-08002B2CF9AE}" pid="2" name="Tk prop"><vt:lpwstr>Tk  a\xa0b</vt:lpwstr>'
              "</property></Properties>")
    doc = extracted(tmp_path, p(r("Tk body")), header=XML + f"<w:hdr {NS}>" + p(r("Tk  head\tTk side")) + "</w:hdr>",
                    extra={"docProps/custom.xml": custom})
    assert [x["text"] for x in doc["lines"] if x["where"] in ("header", "property")] == ["Tk a b", "Tk head", "Tk side"]
    assert doc["counts"]["census"]["changed_blanks"] == {"property_blanks_collapsed": 1,
                                                       "running_head_blanks_collapsed": 1}


def test_a_running_head_field_ends_at_every_line_end_and_cell_paragraph(tmp_path: Path) -> None:
    """A field of a running head is the text between tabs, line ends (a line break, a carriage
    return, U+0085, U+2028, U+2029) and the paragraphs of a cell: never two fields joined."""
    header = (XML + f"<w:hdr {NS}>" + p(r("Tk a" + _LS + "Tk b" + _CR + "Tk c") + _BR + r(" Tk d "))
              + table([[p(r("Tk e")) + p(r("Tk f")), p(r("Tk g"))]]) + "</w:hdr>")
    doc = extracted(tmp_path, p(r("Tk body")), header=header)
    assert [x["text"] for x in doc["lines"] if x["where"] == "header"] == ["Tk a", "Tk b", "Tk c", "Tk d", "Tk e",
                                                                            "Tk f", "Tk g"]
    assert doc["counts"]["census"]["changed_blanks"] == {"header_value_edge_blanks_dropped": 1}


def test_a_title_is_written_with_its_blanks_collapsed_and_counted(tmp_path: Path) -> None:
    run = _render(tmp_path, p(r("Tk  night\xa0batch"), '<w:pStyle w:val="Title"/>') + p(r("Body")))
    assert run["codes"] == [0, 0, 0, 0]
    assert run["markdown"].startswith("# Tk night batch\n")
    assert run["report"]["changed_blanks"]["title_blanks_collapsed"] == 1


def test_a_heading_with_no_letter_or_digit_is_not_proposed_and_refused_at_render(tmp_path: Path, capsys) -> None:
    """The reader reads a heading line without a letter or digit as text with its marks, so the
    tool never writes one: propose gives it no heading role and render refuses one a person set."""
    run = _render(tmp_path, p(r("* * *"), _HEADING) + p(r("Tk body")))
    assert run["codes"] == [0, 0, 0, 0]
    assert run["roles"][1][0] not in ("TITLE", "SECTION", "PROC")
    out = tmp_path / "out"
    roles_file = out / "in.roles.txt"
    text = roles_file.read_text(encoding="utf-8")
    line = next(x for x in text.splitlines() if x.startswith("1 "))
    roles_file.write_text(text.replace(line, " ".join([*line.split(" ")[:2], "SECTION", "explicit", "person"])),
                          encoding="utf-8")
    err = _refused(capsys, ["render", str(out / "in.lines.json"), "--roles", str(roles_file), "--doc-id",
                            "SITE-TEST-01", "--out-dir", str(out), "--replace"])
    assert "line 1" in err and "no letter or digit" in err and "* *" not in err


# ---- shown text is carried: an add-in field's result, a text form field's default
def test_an_addin_result_is_carried_once_in_every_position(tmp_path: Path) -> None:
    """ADDIN is not among the field definitions of ECMA-376 17.16.5; Word shows its result (where
    reference managers keep citations and bibliographies) and hides its data: the result is carried
    and the data counted as field codes."""
    head = _fld("begin") + _instr(" ADDIN ZOTERO_ITEM zqdata ")
    for position, build_body in _POSITIONS.items():
        for tail, shown in ((_fld("separate") + r("zqcite") + _fld("end"), True), (_fld("end"), False)):
            doc = ex.extract(package(tmp_path / f"{position}-{shown}.docx", build_body(head, tail)))
            text = "\n".join(x["text"] for x in doc["lines"])
            census = doc["counts"]["census"]
            assert census["balanced"] and not census["counted_twice"], position
            assert "zqdata" not in text, position
            carried = shown and position not in ("unterminated", "nested_in_instruction")
            assert text.count("zqcite") == int(carried), (position, shown)
            assert set(census["flagged"]) == ({"unterminated_field_text"} if position == "unterminated" else set())


def test_a_data_field_is_a_kind_the_standard_does_not_define_so_its_result_is_flagged(tmp_path: Path) -> None:
    doc = extracted(tmp_path, p(r("zqa ") + _fld("begin") + _instr(" DATA zqsource ") + _fld("separate") + r("zqres")
                                + _fld("end")))
    assert texts(doc["lines"]) == ["zqa"]
    assert doc["counts"]["census"]["flagged"] == {"unknown_field_text": 2}


def test_a_text_form_fields_default_is_carried_when_its_result_is_empty(tmp_path: Path) -> None:
    """ECMA-376 17.16.10: the default 'shall be displayed ... if its current run contents are
    empty'. With a result, the result is shown and the default counted."""
    def form(result: str | None) -> str:
        ff = '<w:ffData><w:name w:val="F1"/><w:textInput><w:default w:val="zqdefault"/></w:textInput></w:ffData>'
        tail = (_fld("separate") + (r(result) if result else "")) if result is not None else ""
        return _fld("begin", ff) + _instr(" FORMTEXT ") + tail + _fld("end")

    doc = extracted(tmp_path, p(r("zqa ") + form(None) + r(" zqb")) + p(r("zqc ") + form("") + r(" zqd"))
                    + p(r("zqe ") + form("zqtyped") + r(" zqf")))
    assert texts(doc["lines"]) == ["zqa zqdefault zqb", "zqc zqdefault zqd", "zqe zqtyped zqf"]
    census = doc["counts"]["census"]
    assert census["balanced"] and not census["flagged"] and not census["counted_twice"]
    assert census["value"]["counted"] == {"form_field_default": 1}


def test_a_text_form_fields_default_is_not_carried_when_its_result_is_hidden(tmp_path: Path) -> None:
    """A result run that is hidden is still the field's result, which is not empty: Word shows
    neither it nor the default, so neither is carried; both are counted."""
    ff = '<w:ffData><w:name w:val="F1"/><w:textInput><w:default w:val="zqdefault"/></w:textInput></w:ffData>'
    hidden = r("zqtyped", "<w:vanish/>")
    every = (f'<w:r><w:rPr><w:vanish/></w:rPr><w:fldChar w:fldCharType="begin">{ff}</w:fldChar></w:r>'
             '<w:r><w:rPr><w:vanish/></w:rPr><w:instrText> FORMTEXT </w:instrText></w:r>'
             '<w:r><w:rPr><w:vanish/></w:rPr><w:fldChar w:fldCharType="separate"/></w:r>' + hidden
             + '<w:r><w:rPr><w:vanish/></w:rPr><w:fldChar w:fldCharType="end"/></w:r>')
    body = (p(r("zqa ") + _fld("begin", ff) + _instr(" FORMTEXT ") + _fld("separate") + hidden + _fld("end") + r(" zqb"))
            + p(r("zqc ") + every + r(" zqd")))
    doc = extracted(tmp_path, body)
    assert texts(doc["lines"]) == ["zqa  zqb", "zqc  zqd"]
    census = doc["counts"]["census"]
    assert census["balanced"] and census["value"]["counted"] == {"form_field_default": 2}
    assert census["text"]["counted"]["hidden_text"] == 2


# ---- where the standard is open: flag and print no number
def _list_item(text: str) -> str:
    return p(r(text), '<w:numPr><w:ilvl w:val="0"/><w:numId w:val="1"/></w:numPr>')


@pytest.mark.parametrize("story", ["header", "footer", "text box", "footnote", "comment", "two text boxes"])
def test_a_list_used_in_more_than_one_story_prints_no_number_and_is_flagged(story: str, tmp_path: Path) -> None:
    """ECMA-376 17.9 does not say how a count runs across stories (header, footer, note, text box,
    comment): every item of a list used in more than one is carried with no number and flagged. A
    conservative reading, awaiting a check in Word."""
    nums = numbering('<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>')
    parts: dict[str, Any] = {"numbering": nums}
    body = _list_item("zqone")
    if story in ("header", "footer"):
        tag = "hdr" if story == "header" else "ftr"
        parts[story] = XML + f"<w:{tag} {NS}>" + _list_item("zqmargin") + f"</w:{tag}>"
    elif story == "text box":
        body += p(r("zqanchor") + textbox(_list_item("zqbox")))
    elif story == "two text boxes":
        body = p(r("zqanchor") + textbox(_list_item("zqbox"))) + p(r("zqother") + textbox(_list_item("zqbox2")))
    elif story == "footnote":
        body += p(r("zqanchor") + _note_ref(1))
        parts["footnotes"] = _notes_part([_list_item("zqnote")])
    else:
        body += p(r("zqanchor") + '<w:r><w:commentReference w:id="1"/></w:r>')
        parts["comments"] = (XML + f'<w:comments {NS}><w:comment w:id="1" w:author="x">' + _list_item("zqcomment")
                             + "</w:comment></w:comments>")
    if story != "two text boxes":
        body += _list_item("zqtwo")
    doc = extracted(tmp_path, body, **parts)
    items = [x for x in doc["lines"] if x["num_level"] is not None and x["where"] not in ("header", "footer")]
    assert items and all((x["num_label"], x["num_unrendered"]) == ("", "list_in_several_stories") for x in items)
    assert doc["counts"]["unrendered_numbering"]["list_in_several_stories"] >= len(items)
    alone = lines_of(tmp_path, _list_item("zqone") + _list_item("zqtwo"), numbering=nums)
    assert [x["num_label"] for x in alone] == ["1.", "2."]


def test_items_after_a_restart_under_a_start_override_print_no_number(tmp_path: Path) -> None:
    """A start override is the level's start when the instance first starts it (both editions). On
    a restart the editions disagree (1st ed. 2.9.28: the override; 5th ed. 17.9.26 with 17.9.10 and
    17.9.25: the level's start), so the restarted items and the items after them are flagged. A
    conservative reading, awaiting a check in Word."""
    levels = ('<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>'
              '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%2)"/></w:lvl>')
    nums = ('<w:num w:numId="1"><w:abstractNumId w:val="0"/><w:lvlOverride w:ilvl="1"><w:startOverride w:val="5"/>'
            '</w:lvlOverride></w:num>')
    flagged = ("", "restart_under_start_override")
    assert _labels(tmp_path, levels, nums, _items([0, 1, 1, 0, 1, 1])) == [
        ("1.", None), ("e)", None), ("f)", None), ("2.", None), flagged, flagged]
    same = nums.replace('w:val="5"', 'w:val="1"')  # the override equals the start: both readings agree
    assert [x for x, _ in _labels(tmp_path, levels, same, _items([0, 1, 1, 0, 1]))] == ["1.", "a)", "b)", "2.", "a)"]


# ---- no document-derived string in a report, a receipt or a message
def test_reports_receipts_and_messages_name_closed_codes_only(tmp_path: Path, capsys) -> None:
    body = p(r("Tk body line") + "<w:zqTk71name><w:t>zqtk72</w:t></w:zqTk71name>") + p(r("Tk second line"))
    run = _render(tmp_path, body)
    out = tmp_path / "out"
    roles_file = out / "in.roles.txt"
    text = roles_file.read_text(encoding="utf-8")
    for n, role, rule in (("1 ", "TITLE", "Tk74 my title rule"), ("2 ", None, "Tk73 the rule I typed")):
        line = next(x for x in text.splitlines() if x.startswith(n))
        head = line.split(" ")[:3]
        text = text.replace(line, " ".join([*head[:2], role or head[2], "explicit", rule]))
    roles_file.write_text(text, encoding="utf-8")
    capsys.readouterr()
    assert cli(["render", str(out / "in.lines.json"), "--roles", str(roles_file), "--doc-id", "SITE-TEST-01",
                "--out-dir", str(out), "--replace"]) == 0
    printed = capsys.readouterr()
    report = (out / "SITE-TEST-01.report.json").read_text(encoding="utf-8")
    assert run["report"]["unknown_elements"] == {"w:other": 1}
    for token in ("Tk71", "zqtk72", "Tk73", "Tk74"):
        assert token not in report and token not in printed.out and token not in printed.err, token
    assert json.loads(report)["rules"] == {"explicit: other": 2}
    evil = package(tmp_path / "evil.docx", p(r("x")), rels=[("rIdh9", REL + "header", "zqTk75part.xml")],
                   extra={"word/zqTk75part.xml": '<!DOCTYPE x [<!ENTITY a "b">]><x/>'})
    err = _refused(capsys, ["extract", str(evil), "--out", str(tmp_path / "e.lines.json")])
    assert "holds a document type declaration" in err and "Tk75" not in err


def test_every_rule_propose_writes_has_its_own_closed_code(tmp_path: Path) -> None:
    from mainframe_rag.tools.docx_unify import structure
    from tests.helpers_docx_gen import FAMILIES

    for i, fam in enumerate(FAMILIES):
        stem = build(fam, 2, 20 * i, tmp_path)
        doc = ex.extract(tmp_path / f"{stem}.docx", allow_secret_like=True)
        for role, rule, _ in structure.propose(doc, structure.load_settings(None)).values():
            assert unified.rule_code(rule) != "other", (role, rule)
    # a rule naming a Word style, or sizes, is reported by its kind alone
    for rule, code in (("style map: Tk76 style", "style map"), ("heading_style: Tk76", "heading_style"),
                       ("based_on_style: Tk76", "based_on_style"), ("title_style: Tk76", "title_style"),
                       ("font size 14 pt against body 11 pt", "font size"), ("font size Tk76", "other"),
                       ("Tk76: x", "other")):
        assert unified.rule_code(rule) == code, rule


# ---- the header block: the contract ingest stores as fields
HEADER_BLOCK_LABELS = (("Document", "Kind", "Area"), ("Audience", "Owner", "Status"), ("Reviewed", "Review by", "Source"))


def test_the_header_block_is_the_documented_form(tmp_path: Path, capsys) -> None:
    """docs/install_and_ops.md, the unified form: the title line; three field lines of 'Label:
    value' fields joined by three blanks in a fixed order; the Version line; two English lines; the optional
    Property, Header and Footer lines; one blank line. An empty value is 'not stated', a date
    YYYY-MM-DD; no value is escaped: one that cannot be written as it is, is refused."""
    docx = package(tmp_path / "in.docx", p(r("Tk Backup"), '<w:pStyle w:val="Title"/>') + p(r("Tk body")),
                   header=XML + f"<w:hdr {NS}>" + p(r("Tk head")) + "</w:hdr>")
    lines, roles = tmp_path / "in.lines.json", tmp_path / "in.roles.txt"
    assert cli(["extract", str(docx), "--out", str(lines)]) == 0
    assert cli(["propose", str(lines), "--out", str(roles)]) == 0
    argv = ["render", str(lines), "--roles", str(roles), "--doc-id", "SITE-TEST-01", "--out-dir", str(tmp_path),
            "--kind", "procedure", "--area", "Tk area", "--owner", "Tk owner, ops", "--status", "current",
            "--reviewed", "2026-01-02"]
    assert cli(argv) == 0
    sha = json.loads(lines.read_text(encoding="utf-8"))["source"]["sha256"]
    md = (tmp_path / "SITE-TEST-01.md").read_text(encoding="utf-8").split("\n")
    assert md[:10] == [
        "# Tk Backup",
        "Document: SITE-TEST-01   Kind: procedure   Area: Tk area",
        "Audience: not stated   Owner: Tk owner, ops   Status: current",
        f"Reviewed: 2026-01-02   Review by: not stated   Source: in.docx, sha256 {sha}, migrated not stated",
        "Version: not stated",
        "English title: not stated",
        "English summary: not stated",
        "Header: Tk head",
        "",
        "Tk body",
    ]
    fields: dict[str, str] = {}
    for labels, written in zip(HEADER_BLOCK_LABELS, md[1:4], strict=True):
        parts = written.split("   ")
        assert [x.split(": ", 1)[0] for x in parts] == list(labels)
        fields.update(dict(x.split(": ", 1) for x in parts))
    name, _, rest = fields["Source"].rpartition(", sha256 ")
    assert (name, rest) == ("in.docx", f"{sha}, migrated not stated")
    for flag, value in (("--area", " Tk lead"), ("--area", "Tk trail "), ("--owner", "a   b"), ("--audience", "a\xa0b"),
                        ("--owner", chr(0x200F) + chr(0x200E)), ("--area", chr(0x61C))):  # marks only: an empty value
        assert "header field" in _refused(capsys, [*argv, "--replace", flag, value])
    spaced = package(tmp_path / "a   b.docx", p(r("Tk body")))
    assert cli(["extract", str(spaced), "--out", str(tmp_path / "s.lines.json")]) == 0
    assert cli(["propose", str(tmp_path / "s.lines.json"), "--out", str(tmp_path / "s.roles.txt")]) == 0
    err = _refused(capsys, ["render", str(tmp_path / "s.lines.json"), "--roles", str(tmp_path / "s.roles.txt"),
                            "--doc-id", "SITE-TEST-02", "--out-dir", str(tmp_path)])
    assert "source file name" in err
    for name, refused in (("Tk prop", False), ("Tk: prop", True), ("Tk prop:", True), (" Tk  prop", False)):
        custom = (XML + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
                  'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><property '
                  f'fmtid="{{D5CDD505-2E9C-101B-9397-08002B2CF9AE}}" pid="2" name="{name}"><vt:lpwstr>Tk value</vt:lpwstr>'
                  "</property></Properties>")
        prop = package(tmp_path / "prop.docx", p(r("Tk Backup"), '<w:pStyle w:val="Title"/>') + p(r("Tk body")),
                       extra={"docProps/custom.xml": custom})
        assert cli(["extract", str(prop), "--out", str(tmp_path / "p.lines.json"), "--replace"]) == 0
        assert cli(["propose", str(tmp_path / "p.lines.json"), "--out", str(tmp_path / "p.roles.txt"), "--replace"]) == 0
        argv = ["render", str(tmp_path / "p.lines.json"), "--roles", str(tmp_path / "p.roles.txt"), "--doc-id",
                "SITE-TEST-03", "--out-dir", str(tmp_path), "--replace"]
        if refused:  # a name the block cannot write as a field label
            err = _refused(capsys, argv)
            assert "document property's name" in err and "Tk" not in err
        else:
            assert cli(argv) == 0
            md = (tmp_path / "SITE-TEST-03.md").read_text(encoding="utf-8").split("\n")
            assert md[7] == "Property Tk prop: Tk value"


# ---- every header value comes back as the author's value, or the document is refused or flagged
def _reader_block(markdown: str) -> tuple[dict[str, str], list[tuple[str, str]]] | None:
    """The header block as the ingest reader recognises it, restated from its documented form
    apart from render: line 1 a level-1 heading; lines 2 to 4 the three field lines (labels in
    order, three blanks between fields, values not empty); then, up to the first blank line, an
    optional Version line, an optional English title line, an optional English summary line, then Property, Header and
    Footer lines. Values are stored trimmed (the reader's tightened form stores no fields for a field
    value with a blank at either end; the tool never writes one, so on its output the two agree);
    a value of the three field lines over 512 characters
    stores no fields (None); an English line over its bound (512, 2048) stores no field of its own;
    a Property, Header or Footer line is recognised by its label, at any length."""
    md = markdown.split("\n")
    if not md[0].startswith("# "):
        return None
    fields: dict[str, str] = {}
    for line, labels in zip(md[1:4], HEADER_BLOCK_LABELS, strict=True):
        parts = line.split("   ")
        if len(parts) != 3:
            return None
        for part, label in zip(parts, labels, strict=True):
            name, sep, value = part.partition(": ")
            if name != label or not sep or not value.strip():
                return None
            fields[label] = value.strip()
    k = 4
    if any(len(v) > 512 for v in fields.values()):
        return None
    for label, bound in (("Version", 512), ("English title", 512), ("English summary", 2048)):
        if md[k].startswith(label + ": "):
            if len(value := md[k][len(label) + 2:].strip()) <= bound:
                fields[label] = value
            k += 1
    more: list[tuple[str, str]] = []
    while md[k]:
        if md[k].startswith(("Header: ", "Footer: ")):
            label, _, value = md[k].partition(": ")
        elif md[k].startswith("Property "):
            name, _, value = md[k][len("Property "):].partition(": ")
            label = "Property " + name
        else:
            return None
        more.append((label, value.strip()))
        k += 1
    return fields, more


_HEADER_VALUES = {  # name: a value an operator or a document gives
    "latin": "Tk ops team", "hebrew": "צוות תפעול", "mixed": "צוות RUN JOB1 עכשיו", "hash": "# Tk",
    "ticks": _TICKS + " Tk", "tildes": "~~~ Tk", "quote": "> Tk", "bar": "| Tk | x", "backslash": "\\# Tk",
    "colon": "Tk: ops", "colon_end": "Tk ops:", "two_blanks": "Tk  ops", "triple": "Tk   ops",
    "max": "x" * 200, "over_field_max": "x" * 201, "v512": "y" * 512, "v513": "y" * 513, "empty": "",
    "edge": " Tk ", "nbsp": "Tk\xa0ops", "rlm": "צוות" + chr(0x200F) + " RUN", "lrm": "Tk" + chr(0x200E) + " ops",
    "alm": "Tk" + chr(0x61C) + " ops", "zwsp": "Tk" + chr(0x200B) + "ops",
}


@pytest.mark.parametrize("case", sorted(_HEADER_VALUES))
def test_every_header_field_value_comes_back_or_is_refused(case: str, tmp_path: Path, capsys) -> None:
    """A value given for a field (the options or the settings) is written as given and read back
    as given, or refused with a fixed message: never written differently."""
    value = _HEADER_VALUES[case]
    docx = package(tmp_path / "in.docx", p(r("Tk Backup"), '<w:pStyle w:val="Title"/>') + p(r("Tk body")))
    lines, roles = tmp_path / "in.lines.json", tmp_path / "in.roles.txt"
    assert cli(["extract", str(docx), "--out", str(lines)]) == 0
    assert cli(["propose", str(lines), "--out", str(roles)]) == 0
    for flag, label in (("--area", "Area"), ("--audience", "Audience"), ("--owner", "Owner"),
                        ("--english-title", "English title"), ("--english-summary", "English summary")):
        argv = ["render", str(lines), "--roles", str(roles), "--doc-id", "SITE-TEST-01", "--out-dir", str(tmp_path),
                "--replace", flag, value]
        capsys.readouterr()
        code = cli(argv)
        printed = capsys.readouterr()
        if code == 0:
            block = _reader_block((tmp_path / "SITE-TEST-01.md").read_text(encoding="utf-8"))
            assert block is not None and block[0][label] == value, (case, label)
        else:
            assert code == 2 and "header field" in printed.err and (not value or value not in printed.err), (case, label)
            assert case in ("triple", "over_field_max", "v512", "v513", "empty", "edge", "nbsp", "zwsp"), (case, label)


@pytest.mark.parametrize("case", sorted(_HEADER_VALUES))
def test_every_header_block_value_from_the_document_comes_back_or_is_flagged(case: str, tmp_path: Path) -> None:
    """A running head, running foot or document property is written as the document holds it
    and read back as written, or the document is flagged (blanks inside it changed): never a
    silently different value. Blanks at either end of a value are dropped and counted."""
    value = _HEADER_VALUES[case]
    custom = (XML + '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/custom-properties" '
              'xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes"><property '
              f'fmtid="{{D5CDD505-2E9C-101B-9397-08002B2CF9AE}}" pid="2" name="Tk prop"><vt:lpwstr>{_xml_text(value)}'
              "</vt:lpwstr></property></Properties>")
    run = _render(tmp_path, p(r("Tk Backup"), '<w:pStyle w:val="Title"/>') + p(r("Tk body")),
                  header=XML + f"<w:hdr {NS}>" + p(r(_xml_text(value))) + "</w:hdr>",
                  footer=XML + f"<w:ftr {NS}>" + p(r(_xml_text(value))) + "</w:ftr>",
                  extra={"docProps/custom.xml": custom})
    assert run["codes"] == [0, 0, 0, 0], case
    because = run["report"]["needs_person_because"]
    block = _reader_block(run["markdown"])
    written = value.strip()
    if not written:
        assert block is not None and block[1] == [], case
    elif " ".join(written.split()) != written:
        assert block is not None and "header_block_value_changed" in because, case
    else:
        assert block is not None and block[1] == [("Property Tk prop", written), ("Header", written),
                                                  ("Footer", written)], case
        assert "header_block_value_changed" not in because
    if written != value:
        assert run["report"]["changed_blanks"]["header_value_edge_blanks_dropped"] == 3, case


# ---- unstyled headings laid out with a tab, two blanks or a leading blank (generated)
_HEAD_WORDS = (("Step 1", "Prepare"), ("פרק 2", "הכנה"), ("שלב א", "גיבוי"), ("Chapter 4", "Restore"),
               ("BACKUP", "PROCEDURE"), ("Restore", "Steps"))
_HEAD_SEPS = ("tab", "two_blanks", "leading_blank")
_HEAD_EMPHASIS = {"bold_and_large": '<w:b/><w:sz w:val="32"/>', "large": '<w:sz w:val="32"/>', "bold": "<w:b/>"}


def _head_runs(a: str, b: str, sep: str, rpr: str) -> str:
    if sep == "tab":
        return r(a, rpr) + f"<w:r><w:rPr>{rpr}</w:rPr><w:tab/></w:r>" + r(b, rpr)
    return r(f"{a}  {b}", rpr) if sep == "two_blanks" else r(f" {a} {b}", rpr)


@pytest.mark.parametrize("emphasis", sorted(_HEAD_EMPHASIS))
def test_an_unstyled_heading_laid_out_with_blanks_or_a_tab_is_an_inferred_heading_for_a_person(
        emphasis: str, tmp_path: Path) -> None:
    """Bold or a larger size infer a heading from a line with no style, also when it is laid out with
    a tab, two blanks or a leading blank (a Hebrew chapter line, a numbered step): the heading is
    inferred and the document needs a person, never body text marked explicit."""
    body = p(r("Tk Heads"), '<w:pStyle w:val="Title"/>')
    heads = []
    for a, b in _HEAD_WORDS:
        for sep in _HEAD_SEPS:
            heads.append((a, b, sep))
            body += p(_head_runs(a, b, sep, _HEAD_EMPHASIS[emphasis]))
            body += p(r("Tk ordinary body text of a normal size that explains the step in a full sentence."))
    run = _render(tmp_path, body)
    assert run["codes"] == [0, 0, 0, 0]
    lines = [x for x in run["doc"]["lines"] if x["where"] == "body" and "Tk ordinary" not in x["text"]][1:]
    assert len(lines) == len(heads)
    for line, case in zip(lines, heads, strict=True):
        role, _, explicit = run["roles"][line["n"]]
        assert role in ("SECTION", "PROC") and not explicit, (case, run["roles"][line["n"]])
        assert line["n"] in run["report"]["headings"]["inferred_at_lines"], case
    assert "inferred_headings" in run["report"]["needs_person_because"]


@pytest.mark.parametrize("sep", _HEAD_SEPS)
def test_a_card_laid_out_in_columns_in_capitals_is_not_an_inferred_heading(sep: str, tmp_path: Path) -> None:
    """All capitals alone make no heading of a line laid out in columns: a JCL card, a control card
    or a command typed in capitals at body size and weight stays text."""
    from mainframe_rag.tools.docx_unify import structure

    cards = [("//STEP01", "EXEC PGM=IEBGENER"), ("GENERATE", "MAXFLDS=1"), ("F TKJOB,APPL=STATUS", "00010000"),
             ("RESTART", "READER"), ("DISPLAY", "ACTIVE")]
    body = p(r("Tk Cards"), '<w:pStyle w:val="Title"/>') + p(r("Tk body text of the procedure, long enough to set the size."))
    body += "".join(p(_head_runs(a, b, sep, "")) for a, b in cards)
    doc = extracted(tmp_path, body)
    roles = structure.propose(doc, structure.load_settings(None))
    got = [roles[x["n"]][0] for x in doc["lines"] if x["where"] == "body"][1:]
    assert got == ["TEXT"] * (1 + len(cards)), got


# ---- nested tables (generated): every inner-cell line is a line, or the join is counted
def _nested(depth: int, lines: list[str], tag: str) -> str:
    """A 2x2 table whose cells hold a paragraph, a paragraph with a line break and, above depth 1,
    another such table; every line it writes is appended to `lines`."""
    rows = []
    for rr in range(2):
        row = []
        for cc in range(2):
            a, b, c = (f"Tk{tag}d{depth}r{rr}c{cc}l{k}" for k in range(3))
            lines += [a, b, c]
            cell = p(r(a)) + p(r(b) + _BR + r(c))
            if depth > 1:
                cell += _nested(depth - 1, lines, f"{tag}{rr}{cc}")
            row.append(cell)
        rows.append(row)
    return table(rows, borders=False)


@pytest.mark.parametrize("depth", [1, 2, 3])
@pytest.mark.parametrize("role", ["T_LAYOUT", "T_BOX", "T_DATA", "T_STEPS"])
def test_every_line_of_a_nested_table_cell_is_its_own_line_or_its_join_is_counted(
        role: str, depth: int, tmp_path: Path) -> None:
    """A table inside a table cell never glues one inner cell's last line to the next one's first:
    unwrapped (layout, box) every inner line is a Markdown line and a stored line of its own; in a
    row (data, steps) the lines are joined by one blank, each join counted and flagged."""
    lines: list[str] = []
    outer = p(r("Tk outer")) + _nested(depth, lines, "n")
    doc = extracted(tmp_path, p(r("Tk Nested"), '<w:pStyle w:val="Title"/>') + table([[outer, p(r("Tk side"))]]))
    roles = {x["n"]: (("TITLE" if x["n"] == 1 else role if x["kind"] == "tbl" else "TEXT"), "person", True)
             for x in doc["lines"]}
    markdown = unified.render(doc, roles, "SITE-TEST-01", {})
    check = unified.word_check(markdown, "SITE-TEST-01.md", doc, roles)
    assert check["result"] == "pass"
    report = unified.report(doc, roles, "SITE-TEST-01", check, [])
    written = ["Tk outer", *lines]
    if role in ("T_LAYOUT", "T_BOX"):
        md, stored = markdown.split("\n"), _stored_body(markdown)
        for line in written:
            assert line in md and line in stored, (role, depth, line)
        assert "cell_lines_joined" not in report["changed_blanks"]
    else:
        assert ("| " + " ".join(written) + " | Tk side |") in markdown.split("\n")
        assert report["changed_blanks"]["cell_lines_joined"] == len(written) - 1
        assert "lines_joined" in report["needs_person_because"]


# ---- an element between two characters other than blanks keeps them apart (punctuation, points, geresh)
_LEFTS = {"comma": "TKA,", "hebrew point": "לְךָ", "geresh": "צ׳", "parenthesis": "(TKA)"}


@pytest.mark.parametrize("site", ["symbol", "picture", "note reference", "page number", "placeholder"])
def test_an_element_next_to_punctuation_or_a_hebrew_point_keeps_the_words_apart(site: str, tmp_path: Path) -> None:
    rels = [("rIdImg1", REL + "image", "media/image1.png")]
    element = {"symbol": '<w:r><w:sym w:font="Wingdings" w:char="F0E0"/></w:r>',
               "picture": picture(1, "rIdImg1", "Tk panel"), "note reference": _note_ref(1),
               "page number": "<w:r><w:pgNum/></w:r>",
               "placeholder": ('<w:sdt><w:sdtPr><w:showingPlcHdr/></w:sdtPr><w:sdtContent>' + r("Tk click")
                               + "</w:sdtContent></w:sdt>")}[site]
    body = "".join(p(r(left) + element + r("עוֹלָם" if name == "hebrew point" else "TKB")) for name, left in _LEFTS.items())
    doc = extracted(tmp_path, body, rels=rels, media=1, footnotes=_notes_part([p(r("Tk note"))]))
    got = [x["text"] for x in doc["lines"] if x["where"] == "body"]
    assert got == [f"{left} {'עוֹלָם' if name == 'hebrew point' else 'TKB'}" for name, left in _LEFTS.items()], site


def test_an_in_line_vml_text_box_keeps_the_words_apart_and_a_floating_one_leaves_the_word_whole(
        tmp_path: Path) -> None:
    def vml(style: str) -> str:
        return (f'<w:r><w:pict><v:shape style="{style}"><v:textbox><w:txbxContent>' + p(r("Tk vbox"))
                + "</w:txbxContent></v:textbox></v:shape></w:pict></w:r>")

    doc = extracted(tmp_path, p(r("Tkleft") + vml("width:90pt;height:20pt") + r("Tkright"))
                    + p(r("Com") + vml("position:absolute;margin-left:0;width:90pt") + r("pare")))
    got = [x["text"] for x in doc["lines"]]
    assert "Tkleft Tkright" in got and "Compare" in got and got.count("Tk vbox") == 2, got


@pytest.mark.parametrize("pair", ["symbol+symbol", "picture+note reference", "note reference+note reference"])
@pytest.mark.parametrize("blank", ["before", "after", "none"])
def test_two_elements_side_by_side_write_one_blank_or_none_next_to_a_blank(pair: str, blank: str,
                                                                             tmp_path: Path) -> None:
    """Two elements shown side by side between two words are one blank between them; next to a
    blank the author typed they add none, so no run of two blanks appears that the author never typed."""
    rels = [("rIdImg1", REL + "image", "media/image1.png")]
    each = {"symbol": '<w:r><w:sym w:font="Wingdings" w:char="F0E0"/></w:r>',
            "picture": picture(1, "rIdImg1", "Tk panel"), "note reference": _note_ref(1)}
    left, right = ("word " if blank == "before" else "word"), (" next" if blank == "after" else "next")
    inner = r(left) + "".join(each[x] for x in pair.split("+")) + r(right)
    doc = extracted(tmp_path, p(inner), rels=rels, media=1, footnotes=_notes_part([p(r("Tk note"))]))
    assert [x["text"] for x in doc["lines"] if x["where"] == "body"] == ["word next"], (pair, blank)



# ---- the real round trip: the tool's own output through the real ingest reader and back from the store
# Every other test here restates the reader (_reader_reads, _stored_body, the header patterns) and the
# reader's suite restates the writer by hand; this one runs both for real in one process: the CLI's
# extract, propose (roles forced where a case needs one), render and check, then run_ingest's text
# entry with hash embeddings and the publication store double, and reads the stored payloads back. The
# expected values are the authors' words and the documented forms (docs/install_and_ops.md, the tool;
# docs/ingest.md section 2, the reader), written here, not computed by either side.
_RT_LEVELS = ('<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>'
              '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%2)"/></w:lvl>')
_RT_SOURCE = "Tk, gibui v2.docx"  # a comma and a blank in the file name: Source is split from the right


def _rt_document(tmp_path: Path, doc_id: str, body: str, force: dict[str, str], options: dict[str, str],
                 **parts: Any) -> dict[str, Any]:
    from mainframe_rag.tools.docx_unify import structure

    work = tmp_path / doc_id
    work.mkdir()
    docx = package(work / _RT_SOURCE, body, **parts)
    lines, roles = work / "in.lines.json", work / "in.roles.txt"
    assert cli(["extract", str(docx), "--out", str(lines)]) == 0
    assert cli(["propose", str(lines), "--out", str(roles)]) == 0
    doc = json.loads(lines.read_text(encoding="utf-8"))
    role_map = unified.parse_roles(roles.read_text(encoding="utf-8"), doc, roles.name)
    for line in doc["lines"]:
        if line.get("text") in force:
            role_map[line["n"]] = (force[line["text"]], "person", True)
    roles.write_text(structure.roles_text(doc, role_map), encoding="utf-8")
    argv = ["render", str(lines), "--roles", str(roles), "--doc-id", doc_id, "--out-dir", str(work)]
    for key, value in options.items():
        argv += ["--" + key.replace("_", "-"), value]
    assert cli(argv) == 0
    assert cli(["check", str(work / f"{doc_id}.md"), "--lines", str(lines), "--roles", str(roles)]) == 0
    corpus = tmp_path / "corpus"
    corpus.mkdir(exist_ok=True)
    (corpus / f"{doc_id}.md").write_bytes((work / f"{doc_id}.md").read_bytes())
    return {"sha256": hashlib.sha256(docx.read_bytes()).hexdigest(),
            "report": json.loads((work / f"{doc_id}.report.json").read_text(encoding="utf-8")),
            "roles": unified.parse_roles(roles.read_text(encoding="utf-8"), doc, roles.name), "doc": doc}


def _rt_ingest(corpus: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, list[dict[str, Any]]]:
    import os
    from concurrent.futures import ThreadPoolExecutor

    from mainframe_rag.ingest import run_ingest
    from tests.test_ingest_publish import ALIAS, PublishFake

    for key in list(os.environ):
        if key.startswith(("INGEST_", "QDRANT_", "EMBED_", "DENSE_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("EMBED_MODE", "hash")
    monkeypatch.setenv("ALLOW_HASH_MODE", "true")
    monkeypatch.setattr(run_ingest, "ProcessPoolExecutor",
                        lambda max_workers, mp_context, **_: ThreadPoolExecutor(max_workers=max_workers))
    store = PublishFake()
    monkeypatch.setattr(run_ingest, "_get_qdrant", lambda settings: store)
    assert run_ingest.main(["--src", str(corpus), "--progress", str(tmp_path / "inventory.jsonl"),
                            "--workers", "1"]) == 0
    by_doc: dict[str, list[dict[str, Any]]] = {}
    for point in store.alias_target_points(ALIAS):
        by_doc.setdefault(point.payload["doc_id"], []).append(dict(point.payload))
    return by_doc


def _rt_lines(points: list[dict[str, Any]]) -> list[str]:
    return [line for point in points for line in point["text"].split("\n")]


_RT_MARKS = [  # the author's lines that start with a mark the unified form escapes (and Hebrew ones)
    "# not a heading", _FENCE + " not a fence", "~~~ not a fence", "> not a quote", "| not a table",
    "\\# the author's backslash", "\\" + _FENCE + " the author's backslash", "\\~~~ the author's backslash",
    "\\> the author's backslash", "\\| the author's backslash", "\\\\ two backslashes",
    "\\ one backslash then a space", "\\x one backslash then a letter", "# שלב 1 שלב",
    "\\> שלב HX107 STOP שלב", "\\\\שלב RC=0 שלב", chr(0x200F) + "# שלב",
]
_RT_CARDS = [  # one card per paragraph, as an operator copies them (columns 73-80 numbered)
    "//TKJOB01  JOB (ACCT),'TK',CLASS=A,MSGCLASS=X                           00010000",
    "//STEP01   EXEC PGM=IEBGENER                                            00020000",
    "//SYSIN    DD *                                                         00050000",
    "  GENERATE MAXFLDS=1                                                    00060000",
    "/*                                                                      00070000",
]
_RT_HEADER = {"kind": "procedure", "area": "גיבוי לילה", "audience": "Tk operators", "owner": "צוות" + chr(0x200F) + " RUN",
              "status": "current", "reviewed": "2026-11-02", "review_by": "2027-05-02", "migrated": "2026-11-30",
              "version": "2.1", "english_title": "Tk nightly backup, part 2: restore", "english_summary": "Tk restores the night's copy."}


def test_the_tools_markdown_is_stored_by_the_real_reader_as_the_author_wrote_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The transported form end to end: what an author typed in Word is what ingest stores, the
    outline is the author's headings, every header field arrives under its key with its exact value,
    and each change the contract allows is counted in the tool's report, never silent."""
    title, h1 = '<w:pStyle w:val="Title"/>', '<w:pStyle w:val="Heading1"/>'
    big = '<w:b/><w:sz w:val="32"/>'
    num = '<w:numPr><w:ilvl w:val="{}"/><w:numId w:val="1"/></w:numPr>'
    marks = _rt_document(tmp_path, "SITE-RT-MARKS", p(r("Tk marks"), title) + p(r("Tk lines"), h1)
                         + "".join(p(r(_xml_text(a))) for a in _RT_MARKS), {}, {})
    layout = _rt_document(
        tmp_path, "SITE-RT-LAYOUT",
        p(r("Tk layout"), title) + p(r("Tk cards"), h1) + "".join(p(r(_xml_text(c))) for c in _RT_CARDS)
        + p(r("Tk a\tb  c   ")) + table([[p(r("Field")), p(r("Value"))], [p(r("a|b")), p(r("one")) + p(r("two"))]]),
        {}, {})
    procedure = _rt_document(
        tmp_path, "SITE-RT-PROC",
        p(r("נוהל גיבוי"), title) + p(r("פרק א"), h1) + p(r("Tk restore"))
        + p(r("Tk first step"), num.format(0)) + p(r("Tk sub item"), num.format(1)) + p(r("Tk second step"), num.format(0))
        + p(r("Step 1", big) + f"<w:r><w:rPr>{big}</w:rPr><w:tab/></w:r>" + r("Prepare", big))
        + p(r("Tk body text of the procedure, a sentence of ordinary words.")),
        {"פרק א": "SECTION", "Tk restore": "PROC"}, _RT_HEADER,
        numbering=numbering('<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>', levels=_RT_LEVELS))
    stored = _rt_ingest(tmp_path / "corpus", tmp_path, monkeypatch)
    assert sorted(stored) == ["SITE-RT-LAYOUT", "SITE-RT-MARKS", "SITE-RT-PROC"]

    # every escaped mark: the author's line, stored once, as written
    got = _rt_lines(stored["SITE-RT-MARKS"])
    assert [a for a in _RT_MARKS if got.count(a) != 1] == []
    assert marks["report"]["changed_blanks"] == {} and procedure["report"]["changed_blanks"] == {}

    # samples one card per line with their columns (the in-stream card keeps its indent), a tab and a
    # double blank inside a line, the line's trailing blanks dropped and counted, a cell's bar as typed,
    # a wrapped cell's two paragraphs joined by one blank and counted
    got = _rt_lines(stored["SITE-RT-LAYOUT"])
    assert [c for c in _RT_CARDS if got.count(c) != 1] == []
    assert got.index(_RT_CARDS[-1]) - got.index(_RT_CARDS[0]) == len(_RT_CARDS) - 1
    assert got.count("Tk a\tb  c") == 1
    assert got.count("| a|b | one two |") == 1 and got.count("| Field | Value |") == 1
    assert layout["report"]["changed_blanks"] == {"trailing_blanks_dropped": 1, "cell_lines_joined": 1}
    assert "lines_joined" in layout["report"]["needs_person_because"]

    # the outline: the author's headings and levels; the unstyled heading inferred and flagged
    got = _rt_lines(stored["SITE-RT-PROC"])
    # a sub-item's indent is Markdown structure: the chunker drops a paragraph's leading blanks
    for line in ("1. Tk first step", "a) Tk sub item", "2. Tk second step", "Step 1\tPrepare",
                 "Tk body text of the procedure, a sentence of ordinary words."):
        assert got.count(line) == 1, (line, "\n".join(got))
    from mainframe_rag.ingest.text_doc import read_text_document

    toc = [(level, words) for level, words, _ in
           read_text_document(tmp_path / "corpus" / "SITE-RT-PROC.md").parsed.toc]
    assert toc == [(2, "פרק א"), (3, "Tk restore"), (2, "Step 1 Prepare")]  # the leading # line is the title
    paths = {pt["heading_path"] for pt in stored["SITE-RT-PROC"]}
    assert {"פרק א > Tk restore", "Step 1 Prepare"} <= paths, paths
    inferred = [n for n, (role, _, explicit) in procedure["roles"].items() if not explicit]
    assert [procedure["doc"]["lines"][n - 1].get("text") for n in inferred] == ["Step 1\tPrepare"]
    assert procedure["report"]["headings"]["inferred_at_lines"] == inferred
    assert "inferred_headings" in procedure["report"]["needs_person_because"]

    # every header field the tool writes, on every chunk, under its key with its exact value
    not_stated = dict.fromkeys(_RT_HEADER, "not stated")
    for doc_id, run, values in (("SITE-RT-MARKS", marks, not_stated), ("SITE-RT-LAYOUT", layout, not_stated),
                                ("SITE-RT-PROC", procedure, _RT_HEADER)):
        source = f"{_RT_SOURCE}, sha256 {run['sha256']}, migrated {values['migrated']}"
        want = {"header_" + key: value for key, value in values.items() if key != "migrated"}
        want.update(header_source=source, header_source_file=_RT_SOURCE, header_source_sha256=run["sha256"],
                    header_migrated=values["migrated"])
        for point in stored[doc_id]:
            assert {k: v for k, v in point.items() if k.startswith("header_")} == want, doc_id
            assert point["text_kind"] == "markdown"
    assert {pt["title"] for pt in stored["SITE-RT-PROC"]} == {"נוהל גיבוי"}
