"""The site book check: a read-only look at a folder of unified documents (docs/install_and_ops.md,
"The site book check"). It runs on the operator's machine, reads local files only and is never an
ingest gate: ingest reads whatever is in the corpus folder, as before.

    python3 -m mainframe_rag.tools.book_check FOLDER --listing FILE [--settings SITE.json]

Every .md and .txt file under FOLDER is read with ingest's own reader (text_doc), so a header
block counts exactly when ingest would store its fields. Per document: its owner, version and
status as the stored header will hold them, where the owner and the version came from (the
Word tool's report beside the document says when a value came from a document property;
otherwise a value the header states came from the header table; else it is missing), and its
Source file name.

The same procedure. Two documents are taken for one procedure when their titles are equal, or
their Source file names are equal (each compared in any case with its blanks collapsed), and
the relation is followed through (a shares a title with b, b a file name with c: one group).
A document whose title is its file stem (no title line) is grouped by its file name only. It
fails both ways: two procedures that share a generic title or a Word file name are put in one
group (the listing shows the group, so a person sees it); a procedure renamed and retitled
between versions is not. When two or more documents of one procedure are present, the one with
the highest version is current and the others are superseded; the receipt counts them and the
listing names them, a finding to fix before ingest. A version is ordered only when it reads as
numbers joined by dots (an optional leading v): 1.10 is after 1.9, and 2 equals 2.0. Any other
version, or none, leaves its group not ordered, counted, never guessed.

Output: one JSON receipt on standard output with counts only (no title, name or value), and the
listing FILE, one JSON object per document, which holds titles, owners and versions and stays on
the operator's machine. Exit 0: every document is in the form and no procedure is present twice.
Exit 1: any finding. Exit 2: refused (fixed message).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mainframe_rag.ingest.text_doc import TextDocumentNotUtf8, read_header, text_document
from mainframe_rag.ingest.walk import MARKDOWN_SUFFIX, is_text_document
from mainframe_rag.tools.docx_unify.extract import Refused as SettingsRefused
from mainframe_rag.tools.docx_unify.structure import load_settings
from mainframe_rag.tools.text_check import header_block

NOT_STATED = "not stated"
# The fields the check reads from the stored header, by the payload key ingest stores.
FIELD_KEYS = {"owner": "header_owner", "version": "header_version"}
STATUSES = ("current", "superseded", "unknown", NOT_STATED)
_VERSION_RE = re.compile(r"[vV]?(\d{1,9}(?:\.\d{1,9})*)")
_PROPERTY = "Property "


class Refused(Exception):
    """A fixed refusal; the message carries no path or document text."""


def version_key(version: str | None) -> tuple[int, ...] | None:
    """The order of a version that reads as numbers joined by dots, trailing zeros aside; else None."""
    match = _VERSION_RE.fullmatch(version or "")
    if match is None:
        return None
    parts = [int(part) for part in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def _key(text: str) -> str:
    return " ".join(text.split()).casefold()


def _stated(value: str | None) -> str | None:
    return None if value is None or value == NOT_STATED else value


def _carried_properties(head: Sequence[str]) -> dict[str, str]:
    """The header block's Property lines: name (any case, blanks collapsed) -> value."""
    out: dict[str, str] = {}
    for line in head:
        if line.startswith(_PROPERTY):
            name, sep, value = line[len(_PROPERTY):].partition(": ")
            if sep and value.strip():
                out.setdefault(_key(name), value.strip())
    return out


def _tool_report(path: Path) -> dict[str, Any]:
    """header_from of the Word tool's report beside the document (DOC-ID.report.json), or {}."""
    try:
        report = json.loads(path.with_name(f"{path.stem}.report.json").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    found = report.get("header_from") if isinstance(report, dict) else None
    return found if isinstance(found, dict) else {}


def read_document(path: Path, root: Path, mapping: dict[str, list[str]]) -> dict[str, Any]:
    """One document's listing entry."""
    entry: dict[str, Any] = {"path": path.relative_to(root).as_posix(), "doc_id": path.stem}
    raw = path.read_bytes()
    try:
        text = text_document(raw, path, header=False)
    except TextDocumentNotUtf8:
        return {**entry, "form": "not_utf8"}
    head = text.head
    parsed = read_header(text).parsed
    fields = dict(parsed.header_fields)
    if path.suffix.lower() != MARKDOWN_SUFFIX:
        entry["form"] = "plain_text"
    else:
        block = header_block(head, parsed.header_fields)
        entry["form"] = "in_form" if block == "recognised" else block
    entry["title"] = None if parsed.title_from_name else parsed.title
    entry["status"] = fields.get("header_status")
    entry["source_file"] = fields.get("header_source_file")
    carried = _carried_properties(head)
    told = _tool_report(path)
    for field, key in FIELD_KEYS.items():
        value = _stated(fields.get(key))
        entry[field] = value
        if value is None:
            entry[f"{field}_from"] = "missing"
            # a value the document's properties hold that the header does not state: render again
            entry[f"{field}_in_property_line_only"] = any(
                not name.startswith("core:") and _key(name) in carried for name in mapping.get(field, ()))
        else:
            how = told.get(field)
            entry[f"{field}_from"] = "property" if isinstance(how, dict) and how.get("from") == "property" else "header"
    return entry


def _groups(entries: list[dict[str, Any]]) -> list[list[int]]:
    """Indexes of documents taken for one procedure (equal title or equal Source file name), two or more each."""
    parent = list(range(len(entries)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    seen: dict[tuple[str, str], int] = {}
    for i, entry in enumerate(entries):
        if entry["form"] != "in_form":
            continue
        for kind in ("title", "source_file"):
            if entry.get(kind):
                first = seen.setdefault((kind, _key(entry[kind])), i)
                parent[find(i)] = find(first)
    members: dict[int, list[int]] = {}
    for i, entry in enumerate(entries):
        if entry["form"] == "in_form":
            members.setdefault(find(i), []).append(i)
    return [group for group in members.values() if len(group) > 1]


def judge(entries: list[dict[str, Any]]) -> list[list[int]]:
    """Mark each document of a group: highest_version, superseded (with superseded_by), same_version
    (two hold the highest) or not_compared (a version in the group is missing or not ordered)."""
    groups = _groups(entries)
    for number, group in enumerate(groups, 1):
        keys = {i: version_key(entries[i]["version"]) for i in group}
        ordered = all(key is not None for key in keys.values())
        top = max(k for k in keys.values() if k is not None) if ordered else None
        best = [i for i in group if keys[i] == top] if ordered else []
        for i in group:
            entries[i]["group"] = number
            entries[i]["same_procedure_as"] = sorted(entries[j]["doc_id"] for j in group if j != i)
            if not ordered:
                entries[i]["currency"] = "not_compared"
            elif i in best:
                entries[i]["currency"] = "same_version" if len(best) > 1 else "highest_version"
            else:
                entries[i]["currency"] = "superseded"
                entries[i]["superseded_by"] = sorted(entries[j]["doc_id"] for j in best)
    return groups


def receipt(entries: list[dict[str, Any]], groups: list[list[int]], listing: str) -> dict[str, Any]:
    """Counts only: never a title, a name or a value."""
    in_form = [e for e in entries if e["form"] == "in_form"]
    status = Counter(e["status"] if e["status"] in STATUSES else "other" for e in in_form)
    currency = Counter(e.get("currency") for e in entries)
    out: dict[str, Any] = {
        "check": "site_book",
        "documents": len(entries),
        "form": dict(sorted(Counter(e["form"] for e in entries).items())),
        "not_in_form": len(entries) - len(in_form),
        "status": {s: status.get(s, 0) for s in (*STATUSES, "other")},
        "owned": sum(1 for e in in_form if e["owner"]),
        "versioned": sum(1 for e in in_form if e["version"]),
        "owner_from": dict(sorted(Counter(e["owner_from"] for e in in_form).items())),
        "version_from": dict(sorted(Counter(e["version_from"] for e in in_form).items())),
        "in_property_line_only": {f: sum(1 for e in in_form if e.get(f"{f}_in_property_line_only"))
                                  for f in FIELD_KEYS},
        "same_procedure_groups": len(groups),
        "documents_in_groups": sum(len(g) for g in groups),
        "superseded_by_version": currency.get("superseded", 0),
        "same_version": currency.get("same_version", 0),
        "groups_not_ordered": sum(1 for g in groups if entries[g[0]]["currency"] == "not_compared"),
        "stated_current_but_superseded": sum(
            1 for e in entries if e.get("currency") == "superseded" and e["status"] == "current"),
        "listing": listing,
    }
    out["result"] = "findings" if (groups or out["not_in_form"]) else "ok"
    return out


def _write(path: Path, data: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as out:
            out.write(data)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def run(folder: Path, listing: Path, settings: Path | None = None) -> dict[str, Any]:
    if not folder.is_dir():
        raise Refused("the folder cannot be read")
    root = folder.resolve()
    if listing.resolve().is_relative_to(root):
        raise Refused("the listing must be written outside the folder checked")
    try:
        mapping = load_settings(settings)["header_properties"]
    except SettingsRefused as exc:
        raise Refused(str(exc)) from None
    try:
        files = sorted(p for p in root.rglob("*") if p.is_file() and not p.is_symlink() and is_text_document(p))
        entries = [read_document(p, root, mapping) for p in files]
    except OSError:
        raise Refused("a file under the folder cannot be read") from None
    groups = judge(entries)
    _write(listing, "".join(json.dumps(e, ensure_ascii=False, sort_keys=True) + "\n" for e in entries))
    return receipt(entries, groups, listing.name)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m mainframe_rag.tools.book_check",
        description="Read-only check of a folder of unified documents: owners, versions, status, the same "
                    "procedure present twice. Counts on standard output; names and values in the listing only.")
    parser.add_argument("folder", type=Path, help="the folder of unified documents (.md, .txt), read recursively")
    parser.add_argument("--listing", type=Path, required=True,
                        help="where the per-document listing (JSON lines) is written; outside the folder")
    parser.add_argument("--settings", type=Path,
                        help="the Word tool's site settings, for its header_properties (default: the tool's list)")
    args = parser.parse_args(argv)
    try:
        result = run(args.folder, args.listing, args.settings)
    except Refused as exc:
        print(f"book_check: refused: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - a fixed message, never a traceback or document text
        print(f"book_check: internal error ({type(exc).__name__})", file=sys.stderr)
        return 3
    print(json.dumps(result, sort_keys=True))
    return 0 if result["result"] == "ok" else 1


if __name__ == "__main__":
    raise SystemExit(main())
