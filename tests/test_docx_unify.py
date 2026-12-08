"""docx_unify, one behaviour at a time: each extraction rule, the roles file, render and the word
check, refusals, settings, determinism, and the tool's boundaries. Every document here is
written by the test (tests/helpers_docx_gen.py); no site or vendor text."""

from __future__ import annotations

import json
import re
import subprocess
import sys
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
    assert got[0]["rows"] == [["Step", "Action"], ["1", "a ; b / c ; d after"]]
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
        "English title: not stated\nEnglish summary: not stated\n\n"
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


def test_the_check_names_missing_and_extra_words_by_line_number_only(tmp_path: Path, capsys) -> None:
    run = _render(tmp_path, p(r("Alpha bravo charlie")) + p(r("Delta echo foxtrot")), core_title="Phonetic test")
    out = tmp_path / "out"
    md = out / "SITE-TEST-01.md"
    lines_file, roles_file = out / "in.lines.json", out / "in.roles.txt"
    original = md.read_text(encoding="utf-8")
    capsys.readouterr()
    for changed, missing_at, extra_at in (
        (original.replace("bravo ", ""), [2], []),
        (original.replace("Delta", "Delta golf"), [], [10]),
        (original.replace("Alpha bravo charlie", "Alpha charlie").replace("Delta", "bravo Delta"), [2], [8]),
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
          "!!!", "", "Steps 1-3 for SYS1.PARMLIB", "Owner’s guide – v2"]


@pytest.mark.parametrize("title", TITLES)
def test_a_title_passes_only_when_the_citation_shows_it_unchanged(title: str) -> None:
    from mainframe_rag.retrieve.query import CITE_TITLE_MAX_CHARS, _cite_part, clean_cite_field

    if unified.title_problem(title) is None:
        cleaned = clean_cite_field(title, CITE_TITLE_MAX_CHARS)
        assert cleaned == title and _cite_part(cleaned, "SITE-PROC-01") == title
        assert "," not in title


def test_a_title_the_citation_would_change_is_refused_by_line(tmp_path: Path, capsys) -> None:
    body = p(r("Runbook, part 2"), '<w:pStyle w:val="Title"/>') + p(r("Body"))
    run = _render(tmp_path, body)
    assert run["codes"][2] == 2
    out = tmp_path / "out"
    err = _refused(capsys, ["render", str(out / "in.lines.json"), "--roles", str(out / "in.roles.txt"),
                            "--doc-id", "SITE-TEST-01", "--out-dir", str(out)])
    assert "in.lines.json: the title (line 1) contains a comma" in err
    assert "Runbook" not in err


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
        "Before", [["first cell last words of the cell"]], "End of the story"]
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
    if kind == "FORMTEXT" and result:
        carried.add("zqresult")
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
    assert texts(doc["lines"]) == ["zqa zqbutton zqb", "zqc zqd", "zqe zqpage", "zqf zqtyped"]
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
    want = ["1."] * level + ["5.", "6.", "2.", "5.", *(["1."] if level < 8 else []), "6."] if level else ["5.", "6.", "1.", "7."]
    assert _labels(tmp_path, _nine_levels(), started, _items(_walk(level))) == [(x, None) for x in want]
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


def test_a_start_override_below_the_top_level_holds_at_every_restart(tmp_path: Path) -> None:
    levels = ('<w:lvl w:ilvl="0"><w:start w:val="1"/><w:numFmt w:val="decimal"/><w:lvlText w:val="%1."/></w:lvl>'
              '<w:lvl w:ilvl="1"><w:start w:val="1"/><w:numFmt w:val="lowerLetter"/><w:lvlText w:val="%2)"/></w:lvl>')
    nums = '<w:num w:numId="1"><w:abstractNumId w:val="0"/><w:lvlOverride w:ilvl="1"><w:startOverride w:val="5"/></w:lvlOverride></w:num>'
    assert [x for x, _ in _labels(tmp_path, levels, nums, _items([0, 1, 1, 0, 1]))] == ["1.", "e)", "f)", "2.", "e)"]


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
    assert [x for x, _ in got] == ["1.", "1.1.", "1.1.1.", "1.1.7.", "1.1.8.", "1.2.", "1.2.7.", "1.2.8."]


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
