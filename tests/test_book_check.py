"""The site book check, one outcome at a time: the receipt and the listing, the same procedure
present twice, the version order, and its refusals. Every document is written by the test; no
site text."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mainframe_rag.tools.book_check import main as book_check
from mainframe_rag.tools.book_check import version_key

SHA = "a" * 64


def unified(folder: Path, doc_id: str, title: str, *, owner: str = "not stated", status: str = "not stated",
            source: str = "in.docx", version: str = "not stated", extra: tuple[str, ...] = ()) -> Path:
    """A document in the unified form, as the Word tool writes it."""
    path = folder / f"{doc_id}.md"
    path.write_text("\n".join([
        f"# {title}",
        f"Document: {doc_id}   Kind: procedure   Area: not stated",
        f"Audience: not stated   Owner: {owner}   Status: {status}",
        f"Reviewed: not stated   Review by: not stated   Source: {source}, sha256 {SHA}, migrated not stated",
        f"Version: {version}",
        "English title: not stated",
        "English summary: not stated",
        *extra,
        "",
        "Tk body line.",
        "",
    ]), encoding="utf-8")
    return path


def run(folder: Path, listing: Path, capsys: pytest.CaptureFixture[str]) -> tuple[int, dict, list[dict]]:
    code = book_check([str(folder), "--listing", str(listing)])
    out = capsys.readouterr().out
    rows = [json.loads(line) for line in listing.read_text(encoding="utf-8").splitlines()] if listing.exists() else []
    return code, json.loads(out) if out else {}, rows


def test_the_receipt_counts_owners_by_source_and_the_listing_holds_the_values(tmp_path: Path, capsys) -> None:
    """Owner from a document property (the Word tool's report says so), from the header table, or
    missing; a missing owner that a carried property line holds is counted to render again; a file
    out of the form is counted. The receipt holds no title, name or value."""
    book = tmp_path / "book"
    book.mkdir()
    unified(book, "SITE-PROC-A", "נוהל גיבוי", owner="צוות אחסון", status="current", source="a.docx")
    (book / "SITE-PROC-A.report.json").write_text(json.dumps({"header_from": {"owner": {"from": "property"}}}),
                                                  encoding="utf-8")
    unified(book, "SITE-PROC-B", "Tk restart", owner="Tk operations", status="unknown", source="b.docx")
    unified(book, "SITE-PROC-C", "Tk shutdown", source="c.docx", extra=("Property owner: Tk shift",))
    (book / "SITE-NOTE-D.txt").write_text("Tk plain note\n", encoding="utf-8")
    code, got, rows = run(book, tmp_path / "listing.jsonl", capsys)
    assert code == 1
    assert (got["documents"], got["not_in_form"], got["owned"]) == (4, 1, 2)
    assert got["owner_from"] == {"header": 1, "missing": 1, "property": 1}
    assert got["in_property_line_only"]["owner"] == 1
    assert got["status"] == {"current": 1, "superseded": 0, "unknown": 1, "not stated": 1, "other": 0}
    assert got["same_procedure_groups"] == 0
    printed = json.dumps(got, ensure_ascii=False)
    assert not any(text in printed for text in ("גיבוי", "אחסון", "Tk operations", "Tk restart", "Tk shift", "listing"))
    by_id = {row["doc_id"]: row for row in rows}
    assert (by_id["SITE-PROC-A"]["owner"], by_id["SITE-PROC-A"]["owner_from"]) == ("צוות אחסון", "property")
    assert (by_id["SITE-PROC-B"]["owner_from"], by_id["SITE-NOTE-D"]["form"]) == ("header", "plain_text")


def test_one_procedure_present_twice_is_found_by_title_and_each_link_is_named(tmp_path: Path, capsys) -> None:
    """Equal titles (any case, blanks collapsed) make one procedure; the listing names what links
    each pair; with a version missing the group is not ordered, never guessed."""
    book = tmp_path / "book"
    book.mkdir()
    unified(book, "SITE-PROC-A1", "Tk backup", source="backup.docx")
    unified(book, "SITE-PROC-A2", "TK  BACKUP", source="Backup.docx", version="2")
    unified(book, "SITE-PROC-A3", "Tk backup", source="backup-new.docx", version="3")
    unified(book, "SITE-PROC-Z", "Tk other", source="other.docx")
    code, got, rows = run(book, tmp_path / "listing.jsonl", capsys)
    assert code == 1
    assert (got["same_procedure_groups"], got["documents_in_groups"], got["groups_not_ordered"]) == (1, 3, 1)
    by_id = {row["doc_id"]: row for row in rows}
    assert by_id["SITE-PROC-A1"]["same_procedure_as"] == [
        {"doc_id": "SITE-PROC-A2", "linked_by": "title_and_source_file"},
        {"doc_id": "SITE-PROC-A3", "linked_by": "title"}]
    assert {by_id[d]["currency"] for d in ("SITE-PROC-A1", "SITE-PROC-A2", "SITE-PROC-A3")} == {"not_compared"}
    assert "group" not in by_id["SITE-PROC-Z"]


def test_two_documents_sharing_only_a_word_file_name_are_possibly_one_procedure_never_superseded(
        tmp_path: Path, capsys) -> None:
    """Two current procedures with different titles, both saved from Document1.docx: listed and
    counted as possibly one procedure, linked by the file name, never ordered."""
    book = tmp_path / "book"
    book.mkdir()
    unified(book, "SITE-PROC-PAY", "Payroll restart", status="current", source="Document1.docx", version="2")
    unified(book, "SITE-PROC-TAPE", "Backup tapes", status="current", source="Document1.docx", version="1")
    code, got, rows = run(book, tmp_path / "listing.jsonl", capsys)
    assert code == 1
    assert (got["possibly_same_procedure"], got["possible_links"], got["same_procedure_groups"]) == (2, 1, 0)
    assert (got["superseded_by_version"], got["stated_current_but_superseded"]) == (0, 0)
    by_id = {row["doc_id"]: row for row in rows}
    assert "currency" not in by_id["SITE-PROC-TAPE"] and "currency" not in by_id["SITE-PROC-PAY"]
    assert by_id["SITE-PROC-TAPE"]["possibly_same_procedure_as"] == [
        {"doc_id": "SITE-PROC-PAY", "linked_by": "source_file"}]


def test_of_two_versions_of_one_procedure_the_highest_is_current_and_the_other_superseded(
        tmp_path: Path, capsys) -> None:
    book = tmp_path / "book"
    book.mkdir()
    unified(book, "SITE-PROC-B-1-9", "נוהל שחזור", owner="Tk team", status="current", source="restore.docx",
            version="1.9")
    unified(book, "SITE-PROC-B-1-10", "נוהל שחזור", owner="Tk team", status="current", source="restore.docx",
            version="1.10")
    code, got, rows = run(book, tmp_path / "listing.jsonl", capsys)
    assert code == 1
    assert (got["versioned"], got["version_from"]) == (2, {"header": 2})
    assert (got["superseded_by_version"], got["stated_current_but_superseded"], got["groups_not_ordered"]) == (1, 1, 0)
    by_id = {row["doc_id"]: row for row in rows}
    assert by_id["SITE-PROC-B-1-10"]["currency"] == "highest_version"
    assert (by_id["SITE-PROC-B-1-9"]["currency"], by_id["SITE-PROC-B-1-9"]["superseded_by"]) == (
        "superseded", ["SITE-PROC-B-1-10"])


def test_versions_order_as_dotted_numbers_and_nothing_else_is_ordered() -> None:
    assert version_key("1.10") > version_key("1.9")
    assert version_key("v2") == version_key("2.0") == (2,)
    arabic_indic_ten = chr(0x661) + chr(0x660)  # digits, but not ASCII ones
    assert [version_key(v) for v in ("2a", "draft", "", None, "1..2", arabic_indic_ten)] == [None] * 6


def test_a_listing_inside_the_checked_folder_is_refused(tmp_path: Path, capsys) -> None:
    unified(tmp_path, "SITE-PROC-A", "Tk a")
    assert book_check([str(tmp_path), "--listing", str(tmp_path / "listing.jsonl")]) == 2
    assert "outside the folder" in capsys.readouterr().err
