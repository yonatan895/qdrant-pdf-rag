"""The relations file: one SQLite file per estate snapshot, replaced whole on every build.

Tables: snapshot (what was read), relation and evidence (every row and the records
that establish it), line (the text of each cited record, as read), not_parsed, and
entity, alias and entry (the listing's entries, so an offline query prints exactly
what the listing says). Rows are written in sorted order in one transaction, so the
same input gives the same file.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from mainframe_rag.tools.estate_map import listing
from mainframe_rag.tools.estate_map.cards import RECORD_CLASSES
from mainframe_rag.tools.estate_map.listing import Cover, Entity, cover_of
from mainframe_rag.tools.estate_map.relations import (
    CLASS_COUNTS,
    COMMENT_FIELDS,
    JCLLIB_RESOLVED,
    JOINED,
    MANIFEST_VALUES,
    MEMBER_NAME,
    SYMBOL_STATEMENTS,
    EstateError,
    Row,
    Snapshot,
    is_unresolved,
)

# Layout 6: the text index and the stored records hold statement records only (layout 5 held every
# record of every class).
SCHEMA_VERSION = 6
# The order an answer names the places of the text index in: a member's statement records, its
# joined statements, its name and its JCLLIB entries as resolved, by library and member; then the
# manifest; then the relations.
_PLACE_ORDER = (*RECORD_CLASSES[:1], JOINED, *RECORD_CLASSES[1:], MEMBER_NAME, JCLLIB_RESOLVED, MANIFEST_VALUES)
_SCHEMA = (
    "CREATE TABLE snapshot (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    "CREATE TABLE relation (id INTEGER PRIMARY KEY, type TEXT NOT NULL, fields TEXT NOT NULL, resolved INTEGER NOT NULL)",
    (
        "CREATE TABLE evidence (relation INTEGER NOT NULL, n INTEGER NOT NULL, role TEXT NOT NULL,"
        " library TEXT NOT NULL, member TEXT NOT NULL, line INTEGER NOT NULL, token TEXT NOT NULL,"
        " PRIMARY KEY (relation, n))"
    ),
    (
        "CREATE TABLE line (library TEXT NOT NULL, member TEXT NOT NULL, line INTEGER NOT NULL,"
        " text TEXT NOT NULL, PRIMARY KEY (library, member, line))"
    ),
    "CREATE TABLE not_parsed (library TEXT NOT NULL, member TEXT NOT NULL, line INTEGER NOT NULL, what TEXT NOT NULL)",
    "CREATE TABLE entity (listing TEXT NOT NULL, name TEXT NOT NULL, total TEXT NOT NULL, PRIMARY KEY (listing, name))",
    (
        "CREATE TABLE alias (listing TEXT NOT NULL, alias TEXT NOT NULL, name TEXT NOT NULL,"
        " PRIMARY KEY (listing, alias, name))"
    ),
    (
        "CREATE TABLE entry (listing TEXT NOT NULL, name TEXT NOT NULL, n INTEGER NOT NULL,"
        " text TEXT NOT NULL, PRIMARY KEY (listing, name, n))"
    ),
    "CREATE INDEX relation_type ON relation (type)",
    # The text index (relations.Snapshot.seen): each run once, each place once, and which records
    # (or values) of a place hold a run, as their numbers joined by commas.
    "CREATE TABLE name_run (id INTEGER PRIMARY KEY, text TEXT NOT NULL UNIQUE)",
    (
        "CREATE TABLE name_place (id INTEGER PRIMARY KEY, library TEXT NOT NULL, member TEXT NOT NULL,"
        " class TEXT NOT NULL)"
    ),
    (
        "CREATE TABLE name_seen (run INTEGER NOT NULL, place INTEGER NOT NULL, at TEXT NOT NULL,"
        " PRIMARY KEY (run, place)) WITHOUT ROWID"
    ),
)


def _place_key(place: tuple[str, str, str]) -> tuple[bool, str, str, int, str]:
    library, member, name = place
    rank = _PLACE_ORDER.index(name) if name in _PLACE_ORDER else len(_PLACE_ORDER)
    return not library, library, member, rank, name


def _write_index(db: sqlite3.Connection, snapshot: Snapshot) -> None:
    seen = snapshot.seen
    run_ids = {run: n for n, run in enumerate(sorted({key[0] for key in seen}), 1)}
    place_ids = {place: n for n, place in enumerate(sorted({key[1:] for key in seen}, key=_place_key), 1)}
    db.executemany("INSERT INTO name_run VALUES (?, ?)", [(n, run) for run, n in run_ids.items()])
    db.executemany("INSERT INTO name_place VALUES (?, ?, ?, ?)", [(n, *place) for place, n in place_ids.items()])
    db.executemany("INSERT INTO name_seen VALUES (?, ?, ?)", sorted(
        (run_ids[key[0]], place_ids[key[1:]], ",".join(str(n) for n in sorted(numbers)))
        for key, numbers in seen.items()))


def _sort_key(row: Row) -> tuple[tuple[int, int, str], ...]:
    return tuple((0, item, "") if isinstance(item, int) else (1, 0, item) for item in row)


def write(snapshot: Snapshot, entities: list[Entity], path: Path) -> None:
    """Write the relations file beside `path` and move it into place."""
    cover = cover_of(snapshot)
    staged = path.with_name(path.name + ".tmp")
    staged.unlink(missing_ok=True)
    with closing(sqlite3.connect(staged)) as db:
        db.execute("PRAGMA page_size = 4096")
        db.execute("PRAGMA journal_mode = OFF")
        db.execute("BEGIN")
        for statement in _SCHEMA:
            db.execute(statement)
        db.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
        manifest = snapshot.manifest
        facts = {
            "snapshot_date": cover.date,
            "oldest_library_date": cover.oldest,
            "libraries": json.dumps([[lib.name, lib.role, lib.exported] for _, lib in sorted(manifest.libraries.items())]),
            "default_order": json.dumps(list(manifest.default_order)),
            "members": str(cover.members),
            "unresolved": str(cover.unresolved),
            "not_parsed": str(cover.not_parsed),
            "not_expanded": str(cover.not_expanded),
            "expanded": str(cover.expanded),
            "without_statement": str(cover.without_statement),
            "not_read": json.dumps([list(item) for item in cover.not_read]),
            "not_read_by": json.dumps([list(who) for who in cover.named_by]),
            "in_stream_not_read": str(cover.in_stream),
            "counts": json.dumps(snapshot.counts, sort_keys=True),
        }
        db.executemany("INSERT INTO snapshot VALUES (?, ?)", sorted(facts.items()))
        number = 0
        for kind in sorted(snapshot.rows):
            rows = snapshot.rows[kind]
            for row in sorted(rows, key=_sort_key):
                number += 1
                db.execute("INSERT INTO relation VALUES (?, ?, ?, ?)",
                           (number, kind, json.dumps(row), 0 if is_unresolved(row) else 1))
                db.executemany("INSERT INTO evidence VALUES (?, ?, ?, ?, ?, ?, ?)",
                               [(number, n, *ref) for n, ref in enumerate(rows[row])])
        db.executemany("INSERT INTO line VALUES (?, ?, ?, ?)",
                       [(*key, text) for key, text in sorted(snapshot.lines.items())])
        _write_index(db, snapshot)
        db.executemany("INSERT INTO not_parsed VALUES (?, ?, ?, ?)", snapshot.not_parsed)
        for entity in entities:
            db.execute("INSERT INTO entity VALUES (?, ?, ?)", (entity.listing, entity.name, "\n".join(entity.summary())))
            db.executemany("INSERT INTO alias VALUES (?, ?, ?)",
                           [(entity.listing, alias, entity.name) for alias in sorted(entity.aliases | {entity.name})])
            db.executemany("INSERT INTO entry VALUES (?, ?, ?, ?)",
                           [(entity.listing, entity.name, n, "\n".join(entry.lines))
                            for n, entry in enumerate(entity.entries)])
        db.commit()
    os.replace(staged, path)


def _open(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise EstateError(f"{path.name}: no relations file")
    db = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        version = db.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.DatabaseError as exc:
        db.close()
        raise EstateError(f"{path.name}: not a relations file") from exc
    if version != SCHEMA_VERSION:
        db.close()
        raise EstateError(f"{path.name}: not a relations file of this version; build the snapshot again with this"
                          " version (build --replace)")
    return db


def read_cover(db: sqlite3.Connection) -> Cover:
    facts = dict(db.execute("SELECT key, value FROM snapshot"))
    libraries = json.loads(facts["libraries"])
    counts = json.loads(facts["counts"])
    return Cover(facts["snapshot_date"], facts["oldest_library_date"],
                 tuple(name for name, role, _ in libraries if role != "other"), int(facts["members"]),
                 int(facts["unresolved"]), int(facts["not_parsed"]), int(facts["not_expanded"]),
                 int(facts["in_stream_not_read"]), tuple((name, state) for name, state in json.loads(facts["not_read"])),
                 int(facts["expanded"]), int(facts["without_statement"]), int(counts.get("records", 0)),
                 tuple((place, int(counts.get(key, 0))) for place, key in CLASS_COUNTS.items()),
                 int(counts.get(COMMENT_FIELDS, 0)), int(counts.get(SYMBOL_STATEMENTS, 0)),
                 tuple(tuple(who) for who in json.loads(facts["not_read_by"])))


def _entities(db: sqlite3.Connection, kind: str, name: str) -> list[tuple[str, str, list[str]]]:
    """(entity, total line, entry lines) of each entity of a listing that a name or alias matches."""
    found = []
    names = [row[0] for row in db.execute(
        "SELECT DISTINCT name FROM alias WHERE listing = ? AND alias = ? ORDER BY name", (kind, name))]
    for entity in names:
        total = db.execute("SELECT total FROM entity WHERE listing = ? AND name = ?", (kind, entity)).fetchone()[0]
        lines: list[str] = []
        for (text,) in db.execute("SELECT text FROM entry WHERE listing = ? AND name = ? ORDER BY n", (kind, entity)):
            if lines:
                lines.append("")
            lines += text.split("\n")
        found.append((entity, total, lines))
    return found


def _seen(db: sqlite3.Connection, name: str) -> listing.Seen:
    """Every run of the text index that holds the name, with each place that holds it."""
    return [(run, library, member, place, frozenset(int(n) for n in at.split(",")))
            for run, library, member, place, at in db.execute(
                "SELECT r.text, p.library, p.member, p.class, s.at FROM name_run r"
                " JOIN name_seen s ON s.run = r.id JOIN name_place p ON p.id = s.place"
                " WHERE instr(r.text, ?) > 0 ORDER BY p.id, r.text", (name,))]


@contextmanager
def reader(path: Path) -> Iterator[Callable[[str, str], list[str]]]:
    """A query function over one relations file: (query kind, name as asked) -> answer lines."""
    with closing(_open(path)) as db:
        cover = read_cover(db)

        def answer(kind: str, asked: str) -> list[str]:
            chosen = listing.QUERY_KINDS[kind]
            name = listing.query_name(asked)
            keys = {key: listing.base_name(name) if key == "DATASETS" else name for key in listing.LISTINGS}
            found = _entities(db, chosen, keys[chosen])
            if found:
                return listing.answer(chosen, keys[chosen], found, cover)
            elsewhere = [key for key in listing.LISTINGS if key != chosen and db.execute(
                "SELECT 1 FROM alias WHERE listing = ? AND alias = ? LIMIT 1", (key, keys[key])).fetchone()]
            return listing.answer(chosen, name, [], cover, _seen(db, name), elsewhere)

        yield answer


def sample(path: Path, count: int, seed: int) -> list[str]:
    """`count` relations picked by a hash of the seed and the row, each with its evidence
    records as they were read, for a person to check against the members."""
    with closing(_open(path)) as db:
        cover = read_cover(db)
        picked = sorted(
            db.execute("SELECT id, type, fields FROM relation"),
            key=lambda r: hashlib.sha256(f"{seed}|{r[1]}|{r[2]}".encode()).hexdigest(),
        )[: max(count, 0)]
        total = db.execute("SELECT count(*) FROM relation").fetchone()[0]
        out = [*cover.lines(), f"AUDIT SAMPLE {len(picked)} OF {total} RELATIONS, SEED {seed}"]
        for number, kind, fields in picked:
            out += ["", f"RELATION {kind.upper()}: " + " | ".join(str(item) for item in json.loads(fields))]
            for role, library, member, line, token in db.execute(
                    "SELECT role, library, member, line, token FROM evidence WHERE relation = ? ORDER BY n", (number,)):
                text = db.execute("SELECT text FROM line WHERE library = ? AND member = ? AND line = ?",
                                  (library, member, line)).fetchone()
                # Only statement records are stored, as read: no comment field, no columns 72-80.
                out.append(f"  {role.upper()} {library}({member}) LINE {line}" + (f" HOLDS {token}" if token else ""))
                out.append(f"    {text[0] if text else '(RECORD NOT STORED)'}")
        return out


def relations(path: Path) -> dict[str, list[list[object]]]:
    """Every row by type, as stored; the JSON form the tests compare."""
    with closing(_open(path)) as db:
        out: dict[str, list[list[object]]] = {}
        for kind, fields in db.execute("SELECT type, fields FROM relation ORDER BY id"):
            out.setdefault(kind, []).append(json.loads(fields))
        return out
