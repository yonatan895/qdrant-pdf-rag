"""Command line of the estate map: build, query, audit and check.

  build   read exported libraries and a manifest; write the relations file, the listing
          folders, the coverage report and the retire list
  query   answer one closed form from a relations file, offline
  audit   print sampled relations with their records, for a person to check
  check   compare what the text converter printed for each listing document with the parts
          the build wrote; unequal counts fail
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from collections.abc import Sequence
from pathlib import Path

from mainframe_rag.tools.estate_map import listing, store
from mainframe_rag.tools.estate_map.relations import EstateError, build_snapshot

RELATIONS_FILE = "relations.sqlite"
DOCUMENTS_FILE = "documents.json"
COVERAGE_FILE = "coverage.txt"
RETIRE_FILE = "retire.txt"
LISTINGS_DIR = "listings"


def _load_documents(path: Path) -> list[dict[str, object]]:
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise EstateError(f"{path.name}: not a documents list of a build") from exc
    if not isinstance(loaded, list) or not all(isinstance(d, dict) and "doc_id" in d and "parts" in d for d in loaded):
        raise EstateError(f"{path.name}: not a documents list of a build")
    return loaded


def build(args: argparse.Namespace) -> int:
    out: Path = args.out
    previous = _load_documents(args.previous) if args.previous else []
    ours = [out / name for name in (RELATIONS_FILE, DOCUMENTS_FILE, COVERAGE_FILE, RETIRE_FILE, LISTINGS_DIR)]
    if out.exists() and any(out.iterdir()):
        if not args.replace:
            raise EstateError(f"{out}: not empty; a build is written whole, pass --replace to write over the last one")
        if {p.name for p in out.iterdir()} - {p.name for p in ours}:
            raise EstateError(f"{out}: holds files that are not a build's; choose another folder")
    snapshot = build_snapshot(args.manifest, args.src, args.encoding)
    entities = listing.entities(snapshot)
    cover = listing.cover_of(snapshot)
    chosen = tuple(name.strip().upper() for name in args.listings.split(",") if name.strip())
    documents = listing.documents(entities, cover, budget=args.part_chars, cap=args.entity_cap,
                                  document_parts=args.document_parts, prefix=args.name_prefix, listings=chosen)
    out.mkdir(parents=True, exist_ok=True)
    shutil.rmtree(out / LISTINGS_DIR, ignore_errors=True)
    store.write(snapshot, entities, out / RELATIONS_FILE)
    described = []
    for document in documents:
        folder = out / LISTINGS_DIR / document.doc_id
        folder.mkdir(parents=True)
        for part in document.parts:
            (folder / part.file_name).write_text("\n".join(part.lines) + "\n", encoding="utf-8")
        described.append({"doc_id": document.doc_id, "title": document.title, "listing": document.listing,
                          "folder": f"{LISTINGS_DIR}/{document.doc_id}", "parts": len(document.parts)})
    (out / DOCUMENTS_FILE).write_text(json.dumps(described, indent=1) + "\n", encoding="utf-8")
    coverage = next(e for e in entities if e.listing == "COVERAGE")
    report = [*coverage.head(), *cover.lines(), *listing.wrap(coverage.total()), ""]
    report += [line for entry in coverage.entries for line in entry.lines]
    (out / COVERAGE_FILE).write_text("\n".join(report) + "\n", encoding="utf-8")
    current = {document.doc_id for document in documents}
    retire = sorted(str(d["doc_id"]) for d in previous if d["doc_id"] not in current)
    (out / RETIRE_FILE).write_text("".join(f"{doc_id}\n" for doc_id in retire), encoding="utf-8")
    print(json.dumps({
        "snapshot": cover.date, "libraries": len(cover.libraries), "members": cover.members,
        "relations": sum(len(rows) for rows in snapshot.rows.values()), "unresolved": cover.unresolved,
        "not_parsed": cover.not_parsed, "not_expanded": cover.not_expanded, "documents": len(documents),
        "parts": sum(len(d.parts) for d in documents), "retire": len(retire),
    }, sort_keys=True))
    return 0


def query(args: argparse.Namespace) -> int:
    kind = listing.QUERY_KINDS[args.kind]
    name = args.name.upper()
    if kind == "DATASETS":
        name = listing.base_name(name)
    cover, found = store.lookup(args.relations, kind, name)
    print("\n".join(listing.answer(kind, name, found, cover)))
    return 0


def audit(args: argparse.Namespace) -> int:
    print("\n".join(store.sample(args.relations, args.sample, args.seed)))
    return 0


def check(args: argparse.Namespace) -> int:
    """Fail unless the converter reported, for every listing document of the build, as many
    bookmarks and as many chunks as the build wrote parts."""
    wanted = {str(d["doc_id"]): int(str(d["parts"])) for d in _load_documents(args.out / DOCUMENTS_FILE)}
    seen: dict[str, tuple[object, object]] = {}
    for source in args.converted:
        text = sys.stdin.read() if str(source) == "-" else source.read_text(encoding="utf-8")
        for raw in text.splitlines():
            if not raw.strip():
                continue
            try:
                line = json.loads(raw)
            except ValueError as exc:
                raise EstateError("the converter output holds a line that is not JSON") from exc
            if isinstance(line, dict) and "doc_id" in line:
                seen[str(line["doc_id"])] = (line.get("bookmarks"), line.get("chunks"))
    problems = []
    for doc_id, parts in sorted(wanted.items()):
        if doc_id not in seen:
            problems.append(f"{doc_id}: not converted")
        elif seen[doc_id] != (parts, parts):
            bookmarks, chunks = seen[doc_id]
            problems.append(f"{doc_id}: {parts} parts, {bookmarks} bookmarks, {chunks} chunks")
    problems += [f"{doc_id}: not a document of this build" for doc_id in sorted(set(seen) - set(wanted))]
    for problem in problems:
        print(f"estate_map: {problem}", file=sys.stderr)
    print(json.dumps({"documents": len(wanted), "parts": sum(wanted.values()), "problems": len(problems)},
                     sort_keys=True))
    return 2 if problems else 0


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m mainframe_rag.tools.estate_map",
        description="Relations of exported JCL libraries and their cross-reference listing. Local files only.",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build", help="read libraries and a manifest, write relations and listings")
    b.add_argument("--manifest", type=Path, required=True, help="the manifest: libraries, roles, dates, search order")
    b.add_argument("--src", type=Path, required=True, help="folder holding one folder per exported library")
    b.add_argument("--out", type=Path, required=True, help="output folder of this snapshot")
    b.add_argument("--encoding", default="utf-8", help="member encoding (default utf-8)")
    b.add_argument("--part-chars", type=int, default=listing.PART_BUDGET,
                   help=f"size of a listing part ({listing.PART_BUDGET_MIN}-{listing.PART_BUDGET}, default the largest)")
    b.add_argument("--entity-cap", type=int, default=0,
                   help="list at most this many entries per entity (default 0: all)")
    b.add_argument("--document-parts", type=int, default=listing.DOCUMENT_PARTS,
                   help=f"parts per listing document (default {listing.DOCUMENT_PARTS})")
    b.add_argument("--name-prefix", default=listing.NAME_PREFIX,
                   help=f"start of each listing document id (default {listing.NAME_PREFIX})")
    b.add_argument("--listings", default=",".join(listing.LISTINGS),
                   help="listings to write, comma-separated (default all: %(default)s)")
    b.add_argument("--previous", type=Path, help="documents.json of the previous snapshot, for the retire list")
    b.add_argument("--replace", action="store_true", help="write over the last build in --out")
    b.set_defaults(run=build)
    q = sub.add_parser("query", help="answer one closed form from a relations file")
    q.add_argument("--relations", type=Path, required=True, help="relations.sqlite of a build")
    q.add_argument("kind", choices=sorted(listing.QUERY_KINDS))
    q.add_argument("name", help="exact name: a data set, a member, a program, a symbol or a job name")
    q.set_defaults(run=query)
    a = sub.add_parser("audit", help="print sampled relations with their records")
    a.add_argument("--relations", type=Path, required=True, help="relations.sqlite of a build")
    a.add_argument("--sample", type=int, required=True, help="how many relations to print")
    a.add_argument("--seed", type=int, default=0, help="selects another sample (default 0)")
    a.set_defaults(run=audit)
    c = sub.add_parser("check", help="compare the converter's counts with the parts of a build")
    c.add_argument("--out", type=Path, required=True, help="output folder of the build")
    c.add_argument("converted", type=Path, nargs="+", help="files of the converter's printed lines, or - for stdin")
    c.set_defaults(run=check)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        return int(args.run(args))
    except EstateError as exc:
        print(f"estate_map: refused: {exc}", file=sys.stderr)
        return 2
