"""Command line: extract, propose, render, check. Local files only; no network. Every printed
line is counts, file names and line numbers; never document text."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from mainframe_rag.tools.docx_unify import structure, unified
from mainframe_rag.tools.docx_unify.extract import LINES_FORMAT, Refused, extract, shown_name


def _write(path: Path, data: str, replace: bool) -> str:
    """Write atomically. An existing file with other content is kept unless --replace: a
    corrected roles file or an edited Markdown document is never overwritten by accident."""
    raw = data.encode("utf-8")
    if path.exists():
        if path.read_bytes() == raw:
            return "unchanged"
        if not replace:
            raise Refused(f"{shown_name(path.name)}: exists with different content; pass --replace to overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(raw)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return "written"


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


def load_lines(path: Path) -> dict[str, Any]:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise Refused(f"{shown_name(path.name)}: not a readable lines file") from exc
    if not isinstance(doc, dict) or doc.get("format") != LINES_FORMAT:
        raise Refused(f"{shown_name(path.name)}: not a docx-unify lines file of this version; extract the .docx "
                      "again with this version")
    return doc


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused(f"{shown_name(path.name)}: not a readable text file") from exc


def cmd_extract(args: argparse.Namespace) -> dict[str, Any]:
    settings = structure.load_settings(args.settings)
    doc = extract(args.src, chrome_patterns=settings["header_footer_drop_patterns"],
                  tracked_changes=settings["tracked_changes"], allow_secret_like=args.allow_secret_like,
                  junk_titles=settings["junk_titles"], core_properties=structure.mapped_core(settings))
    state = _write(args.out, _json(doc), args.replace)
    counts = doc["counts"]
    return {"lines_file": args.out.name, "state": state, "lines": len(doc["lines"]), "images": counts["images"],
            "dropped": counts["dropped"], "tracked_changes": counts["tracked_changes"]}


def cmd_propose(args: argparse.Namespace) -> dict[str, Any]:
    settings = structure.load_settings(args.settings)
    doc = load_lines(args.lines)
    roles = structure.propose(doc, settings)
    kept = gone = 0
    person_gone: list[int] = []
    if args.keep is not None:
        roles, kept, gone, person_gone = unified.keep_roles(_read(args.keep), doc, roles)
    text = structure.roles_text(doc, roles)
    unified.parse_roles(text, doc, args.out.name)  # what render will accept
    state = _write(args.out, text, args.replace)
    inferred = sum(1 for r in roles.values() if not r[2])
    receipt = {"roles_file": args.out.name, "state": state, "lines": len(roles), "inferred": inferred,
               "kept": kept, "kept_lines_gone": gone}
    if person_gone:  # written, and exit 1: a role a person set was not carried; set it again
        receipt.update(result="fail", person_roles_not_kept_at_lines=person_gone[:50])
    return receipt


def _fields(args: argparse.Namespace, settings: dict[str, Any],
            doc: dict[str, Any]) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """The header values and, for each field a property may supply, where its value came from.
    Precedence, highest first: the field's flag on this command line (the one statement made for
    this document alone), the first mapped document property (header_properties), the settings'
    header_defaults (a family-wide fallback), else 'not stated'. A property never overrides a flag;
    it does override header_defaults."""
    fields = dict(settings["header_defaults"])
    mapped, origin = unified.property_fields(doc, settings["header_properties"])
    header_from: dict[str, dict[str, Any]] = {}
    for name, how in origin.items():
        if name in mapped:
            fields[name] = mapped[name]
            header_from[name] = {"from": "property", **how}
        else:
            header_from[name] = {"from": "settings" if name in fields else "none", **how}
    for name in structure.HEADER_FIELDS:
        if (value := getattr(args, name)) is not None:
            fields[name] = value
            if name in header_from:
                header_from[name] = {**header_from[name], "from": "flag"}
    for name, value in fields.items():
        unified.check_field(name, value)
    return fields, header_from


def cmd_render(args: argparse.Namespace) -> dict[str, Any]:
    settings = structure.load_settings(args.settings)
    doc = load_lines(args.lines)
    roles = unified.parse_roles(_read(args.roles), doc, args.roles.name)
    unified.check_doc_id(args.doc_id)
    fields, header_from = _fields(args, settings, doc)
    title_line = next((x["n"] for x in doc["lines"] if roles[x["n"]][0] == "TITLE"), None)
    title, _ = unified.title_of(doc, roles, args.doc_id)
    if (problem := unified.title_problem(title)) is not None:
        where = f"line {title_line}" if title_line is not None else "the doc id"
        raise Refused(f"{args.lines.name}: the title ({where}) {problem}; correct it in the source or "
                      "mark another line TITLE in the roles file")
    markdown = unified.render(doc, roles, args.doc_id, fields)
    md_name = f"{args.doc_id}.md"
    check = unified.word_check(markdown, md_name, doc, roles)
    if (check["missing"] or check["extra"] or check["lines_wrong"] or check["header_block_problems_at_markdown_lines"]
            or check["labels_mismatched"]):
        raise Refused(f"{md_name}: render self-check failed ({check['missing']} words missing, "
                      f"{check['extra']} extra, {check['lines_wrong']} on a wrong line); the document was not written")
    compare = args.compare_dir or args.lines.resolve().parent
    others = {}
    for path in sorted(compare.glob("*.lines.json")):
        if path.resolve() != args.lines.resolve():
            try:
                others[path.name] = load_lines(path)
            except Refused:
                continue
    neighbours = unified.near_duplicates(doc, others, settings["near_duplicate_threshold"])
    rep = unified.report(doc, roles, args.doc_id, check, neighbours, header_from)
    md_path, rep_path = args.out_dir / md_name, args.out_dir / f"{args.doc_id}.report.json"
    state = _write(md_path, markdown, args.replace)
    _write(rep_path, _json(rep), args.replace)
    return {"markdown": md_name, "report": rep_path.name, "state": state,
            "result": "pass" if doc["counts"]["census"]["balanced"] else "fail",
            "sha256": hashlib.sha256(markdown.encode("utf-8")).hexdigest(),
            "words": check["document_words"], "needs_person": rep["needs_person"],
            "needs_person_because": rep["needs_person_because"],
            "header_from": {name: how["from"] for name, how in header_from.items()}}


def cmd_check(args: argparse.Namespace) -> dict[str, Any]:
    doc = load_lines(args.lines)
    roles = unified.parse_roles(_read(args.roles), doc, args.roles.name)
    return unified.word_check(_read(args.markdown), args.markdown.name, doc, roles)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mainframe_rag.tools.docx_unify",
        description="Word procedure documents into the unified Markdown form (local files only).")
    sub = parser.add_subparsers(dest="command", required=True)
    settings = argparse.ArgumentParser(add_help=False)
    settings.add_argument("--settings", type=Path, help="site settings JSON (unknown keys are refused)")
    replace = argparse.ArgumentParser(add_help=False)
    replace.add_argument("--replace", action="store_true", help="overwrite an existing output with other content")
    ex = sub.add_parser("extract", parents=[settings, replace], help=".docx -> numbered lines (lines.json)")
    ex.add_argument("src", type=Path, help="the .docx file")
    ex.add_argument("--out", type=Path, required=True, help="NAME.lines.json")
    ex.add_argument("--allow-secret-like", action="store_true",
                    help="extract although lines look like literal credentials (after review)")
    pr = sub.add_parser("propose", parents=[settings, replace], help="lines -> roles file from the rules")
    pr.add_argument("lines", type=Path, help="NAME.lines.json")
    pr.add_argument("--out", type=Path, required=True, help="NAME.roles.txt")
    pr.add_argument("--keep", type=Path, help="an earlier roles file whose roles win for unchanged lines")
    re_ = sub.add_parser("render", parents=[settings, replace], help="lines + roles -> DOC-ID.md and DOC-ID.report.json")
    re_.add_argument("lines", type=Path, help="NAME.lines.json")
    re_.add_argument("--roles", type=Path, required=True, help="NAME.roles.txt")
    re_.add_argument("--doc-id", required=True, help="ASCII file stem = doc id, e.g. SITE-PROC-BACKUP-2026")
    re_.add_argument("--out-dir", type=Path, required=True, help="where DOC-ID.md and DOC-ID.report.json go")
    re_.add_argument("--compare-dir", type=Path,
                     help="folder of other lines files for near-duplicates (default: the lines file's folder)")
    for name in structure.HEADER_FIELDS:
        re_.add_argument("--" + name.replace("_", "-"), dest=name,
                         help=f"header field {name.replace('_', ' ')} (default: settings, else 'not stated')")
    ck = sub.add_parser("check", help="the word check of a rendered document; prints a text-free receipt")
    ck.add_argument("markdown", type=Path, help="DOC-ID.md")
    ck.add_argument("--lines", type=Path, required=True, help="NAME.lines.json it was rendered from")
    ck.add_argument("--roles", type=Path, required=True, help="NAME.roles.txt it was rendered with")
    return parser


COMMANDS = {"extract": cmd_extract, "propose": cmd_propose, "render": cmd_render, "check": cmd_check}


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        result = COMMANDS[args.command](args)
    except Refused as exc:
        print(f"docx_unify: refused: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001 - a fixed message, never a traceback or document text
        print(f"docx_unify: internal error ({type(exc).__name__})", file=sys.stderr)
        return 3
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 1 if result.get("result") == "fail" else 0
