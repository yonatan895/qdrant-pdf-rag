"""Cross-reference listing of a snapshot: 80-column text, one file per entity part.

Each part repeats the snapshot date, the library and member counts, the unresolved
and not-parsed counts, "PART n OF m" and its entity's totals, so a reader of one
part knows what it is not seeing. Parts are sized so that the text converter and
ingest make exactly one chunk of each; the operator procedure and
tests/test_estate_map.py compare the counts the converter prints.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass, field

from mainframe_rag.tools.estate_map.cards import (
    COMMENT,
    CONTROL,
    DATA,
    JES,
    STATEMENT,
    UNDECIDED,
    name_of,
    runs,
)
from mainframe_rag.tools.estate_map.relations import (
    CLASS_COUNTS,
    COMMENT_FIELDS,
    EXPRESSION,
    IN_STREAM_LIBRARY,
    MEMBER_NAME,
    MODEL_OPERANDS,
    SYMBOL_STATEMENTS,
    UNRESOLVED,
    EstateError,
    Manifest,
    Ref,
    Row,
    Snapshot,
    is_member_name,
    is_unresolved,
)

WIDTH = 80
# Ingest closes a section block at 3,500 characters, counting each item plus two; counting
# every non-blank line plus two is an upper bound of that sum, so a part within this budget
# is one chunk.
PART_BUDGET = 3400
PART_BUDGET_MIN = 800
# The converter takes at most 20,000 members a document.
DOCUMENT_PARTS = 10_000
DOCUMENT_PARTS_MAX = 20_000
EVIDENCE_LINES_MAX = 24
# Libraries not read that a part's header names; the coverage report and an empty answer name all.
UNREAD_SHOWN = 4
FILE_NAME_MAX = 52
NAME_PREFIX = "SITE-XREF"
TITLE = "Generated cross-reference of site libraries - snapshot {date} (not IBM documentation)"
LISTINGS = {
    "DATASETS": "DATASET", "PROCS": "PROC", "PROGRAMS": "PROGRAM", "INCLUDES": "INCLUDE",
    "SYMBOLS": "SYMBOL", "JOBS": "JOB", "UNRESOLVED": "UNRESOLVED", "COVERAGE": "COVERAGE",
}
QUERY_KINDS = {
    "dataset": "DATASETS", "proc": "PROCS", "program": "PROGRAMS", "include": "INCLUDES",
    "symbol": "SYMBOLS", "job": "JOBS",
}
INDENT = "      "
RULE_WORDS = {"jcllib": "BY JCLLIB", "declared_order": "BY THE DECLARED ORDER", "instream": "IN-STREAM"}
ROLE_WORDS = {
    "statement": "AT", "disp": "DISP AT", "overrides": "OVERRIDES", "call": "CALLED AT",
    "include": "INCLUDED AT", "symbol": "SYMBOL", "target": "REFERS TO", "selection": "JES SELECTION AT",
}
# A statement of a read member that no job's expansion reached is listed as its member names it.
NOT_EXPANDED_NOTE = f"{INDENT}AS CODED IN THE MEMBER: NO EXPANDED JOB REACHED THIS STATEMENT"
# Hand-written expectation, not checked against a system: a DD coded after the last data set a
# procedure concatenates is added at the end of that concatenation.
BEYOND_NOTE = (f"{INDENT}ADDED AFTER THE LAST DATA SET THE PROCEDURE CONCATENATES:",
               f"{INDENT}A CONVENTION NOT YET CHECKED AT THE SITE")
# A name a statement codes that no other entry of that name cites (a DD overridden in every
# call, a DUMMY or SYSOUT DD, a JCLLIB library, a procedure library member's JOB statement).
CODED_NOTE = f"{INDENT}AS CODED IN THE MEMBER: NO OTHER ENTRY OF THIS NAME CITES THIS LINE"
# A data set an operand names as a model or a reference (MODEL_OPERANDS), and a symbol in an IF
# expression: coded there, and nothing more is stated.
MODEL_NOTE = f"{INDENT}NAMED AS A MODEL OR A REFERENCE: NO USE AND NO DISPOSITION IS STATED"
EXPRESSION_NOTE = f"{INDENT}IN AN IF EXPRESSION: NO SUBSTITUTION IS STATED"
CODED_LISTINGS = {"dataset": "DATASETS", "program": "PROGRAMS", "proc": "PROCS", "include": "INCLUDES", "job": "JOBS",
                  "symbol": "SYMBOLS"}
# The states of a library not read (libraries_not_read), in the order they are named.
NOT_DECLARED, ROLE_OTHER, NOT_EXPORTED = "NOT DECLARED", "ROLE OTHER", "NOT EXPORTED"
WITH_SYMBOL = "WRITTEN WITH A SYMBOL"
CONCATENATION = "CONCATENATION "
# The only words that state an absence, always with everything that was searched (Cover.not_found).
NOT_FOUND = "NOT FOUND"
# An answer for a name no entry is filed under names at most this many places; one for a library
# not read names at most this many of those who name it.
PLACES_SHOWN = 24
NAMED_BY_SHOWN = 8
# The record classes no answer searches, in the order the absence sentence counts them.
NOT_SEARCHED = (DATA, COMMENT, JES, CONTROL, UNDECIDED)
NOT_ONE_NAME = "the name is not one name: it is empty or holds a blank, a comma, an equals sign or an apostrophe"
NOT_REACHED = "READ, NOT EXPANDED: NO EXPANDED JOB REACHED IT"
NO_JOB_STATEMENT = "READ, NOT EXPANDED: IT HOLDS NO JOB STATEMENT"
_FILE_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789@#$")


@dataclass(frozen=True, slots=True)
class Cover:
    """What every part and every query answer states about the snapshot."""

    date: str
    oldest: str
    libraries: tuple[str, ...]  # the libraries read: role jobs or procs
    members: int  # members of the libraries read
    unresolved: int
    not_parsed: int
    not_expanded: int = 0  # members read and reached by no job
    in_stream: int = 0  # in-stream records not read
    not_read: tuple[tuple[str, str], ...] = ()  # (name, state) of each library not read: libraries_not_read
    expanded: int = 0  # members some job's expansion reached
    without_statement: int = 0  # members read that hold no statement
    records: int = 0  # records of the members read
    # Records of the members read by class (cards.RECORD_CLASSES); statement records holding text
    # after their operands; statements holding a symbol.
    classes: tuple[tuple[str, int], ...] = ()
    comment_fields: int = 0
    symbols: int = 0
    # Who names each library not read (as not_read): "JOB <id>", "MEMBER <LIB(MEMBER)>", "THE MANIFEST".
    named_by: tuple[tuple[str, ...], ...] = ()

    def counted(self, place: str) -> int:
        return dict(self.classes).get(place, 0)

    def unread(self, limit: int = 0, first: Iterable[tuple[str, str]] = ()) -> str:
        """The libraries not read, `first` ones first and never cut; past `limit` of them (or
        past the first ones), how many more the coverage report names."""
        leading = set(first)
        items = [item for item in self.not_read if item in leading]
        items += [item for item in self.not_read if item not in leading]
        names = [f"{name} ({state})" for name, state in items]
        keep = max(limit, len(leading))
        if limit and len(names) > keep:
            names = [*names[:keep], f"{len(names) - keep} MORE IN THE COVERAGE REPORT"]
        return ", ".join(names) or "NONE"

    def lines(self) -> list[str]:
        out = wrap(f"SNAPSHOT {self.date}  {len(self.libraries)} LIBRARIES READ  {self.members} MEMBERS READ")
        out += wrap(f"{self.expanded} MEMBERS EXPANDED  {self.not_expanded} MEMBERS READ BUT NOT EXPANDED"
                    f"  {self.without_statement} WITH NO STATEMENT")
        # What no answer searches, counted: each record class other than statements, and the
        # statement records whose comments field or columns 72-80 hold text.
        out += wrap(f"{self.unresolved} UNRESOLVED  {self.not_parsed} NOT PARSED  NOT SEARCHED:"
                    f" {self.counted(DATA)} IN-STREAM DATA, {self.counted(COMMENT)} COMMENT AND JES3,"
                    f" {self.counted(JES)} JES2 AND DELIMITER, {self.counted(CONTROL)} CNTL GROUP,"
                    f" {self.counted(UNDECIDED)} UNDECIDED RECORDS, COMMENT FIELDS OF {self.comment_fields}"
                    " STATEMENT RECORDS")
        if self.not_read:
            out += wrap(f"LIBRARIES NOT READ: {self.unread(UNREAD_SHOWN)}")
        if self.oldest != self.date:
            out.append(f"LIBRARY EXPORT DATES {self.oldest} TO {self.date}")
        return out

    def not_found(self, name: str) -> list[str]:
        """The one sentence of an empty answer: the text index (relations.Snapshot.seen) holds the
        characters of `name` in no place, so no statement record of the members read, no member
        name, no manifest value and no relation value holds them; then what was not searched, each
        with its count (records of the other classes, comment fields, names written with a symbol
        as a substitution would form them), and the libraries not read."""
        skipped = ", ".join(f"{self.counted(place)} {place}" for place in NOT_SEARCHED)
        return wrap(
            f"{NOT_FOUND} IN THE SNAPSHOT OF {self.date}: NO STATEMENT OF THE {self.members} MEMBERS READ"
            f" ({self.counted(STATEMENT)} STATEMENT RECORDS) OF {', '.join(self.libraries) or 'NO LIBRARY'}, NO MEMBER"
            f" NAME, NO VALUE OF THE MANIFEST AND NO VALUE OF A RELATION HOLDS THE CHARACTERS {name}. NOT SEARCHED:"
            f" {skipped}, THE COMMENT FIELDS AND COLUMNS 72-80 OF {self.comment_fields} STATEMENT RECORDS, AND NAMES"
            f" WRITTEN WITH A SYMBOL IN {self.symbols} STATEMENTS EXCEPT AS CODED AND AS A JOB SUBSTITUTED THEM;"
            f" LIBRARIES NOT READ: {self.unread()}.")

    def not_read_lines(self, name: str) -> list[str]:
        """For a name the libraries not read hold (a concatenation also by its selection key): that
        it was not read, and who names it."""
        out: list[str] = []
        for (library, state), who in zip(self.not_read, self.named_by, strict=True):
            keys = {library, library.rpartition("=")[2]} if library.startswith(CONCATENATION) else {library}
            if name in keys:
                names = ", ".join([*who[:NAMED_BY_SHOWN], *([f"{len(who) - NAMED_BY_SHOWN} MORE"]
                                                            if len(who) > NAMED_BY_SHOWN else [])])
                out += wrap(f"{library} IS A LIBRARY NOT READ ({state}), NAMED BY {names}.")
        return out


@dataclass(frozen=True, slots=True)
class Entry:
    kind: str
    lines: tuple[str, ...]
    job: str = ""
    cites: frozenset[tuple[str, str, int]] = frozenset()  # (library, member, line) of its statement records


@dataclass(slots=True)
class Entity:
    listing: str
    name: str
    entries: list[Entry] = field(default_factory=list)
    aliases: set[str] = field(default_factory=set)
    note: str = ""
    # Libraries not read that its unresolved calls would have searched, and how many such calls.
    unread: set[tuple[str, str]] = field(default_factory=set)
    unread_calls: int = 0

    def total(self) -> str:
        counts: dict[str, int] = {}
        for entry in self.entries:
            counts[entry.kind] = counts.get(entry.kind, 0) + 1
        jobs = len({entry.job for entry in self.entries if entry.job})
        text = f"TOTAL {len(self.entries)} ENTRIES" + (f" IN {jobs} JOBS" if jobs else "")
        return text + ": " + ", ".join(f"{n} {kind}" for kind, n in sorted(counts.items()))

    def summary(self) -> list[str]:
        """The total line, and the note when there is one."""
        return [*wrap(self.total()), *(wrap(self.note) if self.note else [])]

    def head(self) -> list[str]:
        return wrap(f"{LISTINGS[self.listing]} {self.name}")


@dataclass(frozen=True, slots=True)
class Part:
    file_name: str
    lines: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class Document:
    doc_id: str
    title: str
    listing: str
    parts: tuple[Part, ...]


def wrap(line: str, width: int = WIDTH) -> list[str]:
    """The line cut at blanks to `width` columns; continuation lines are indented."""
    out: list[str] = []
    while len(line) > width:
        cut = line.rfind(" ", len(INDENT) + 1, width + 1)
        if cut <= len(INDENT):
            cut = width
            out.append(line[:cut])
            line = INDENT + line[cut:]
        else:
            out.append(line[:cut])
            line = INDENT + line[cut + 1 :]
    out.append(line)
    return out


def cost(lines: Iterable[str]) -> int:
    return sum(len(line) + 2 for line in lines if line.strip())


def base_name(dataset: str) -> str:
    """A data set name without its member or generation."""
    return dataset.split("(", 1)[0]


def libraries_not_read(manifest: Manifest, orders: Iterable[str], symbol_orders: Iterable[str],
                       selections: Iterable[str]) -> tuple[tuple[str, str], ...]:
    """(name, state) of every library whose members a statement or a lookup may need and the
    snapshot did not read, from what the jobs code (each JCLLIB ORDER entry as a job resolves it,
    the JES selections) and what the manifest declares: a selection no concatenation is declared
    for (NOT DECLARED), a library of role other (ROLE OTHER), a library a search order names that
    the manifest does not list (NOT EXPORTED), a JCLLIB entry written with a symbol not resolved
    where it stands, as coded (WRITTEN WITH A SYMBOL)."""
    libraries = manifest.libraries
    declared = manifest.jes_proclib_selections
    named = {*manifest.default_order, *(lib for order in declared.values() for lib in order), *orders}
    return (*((f"{CONCATENATION}{name}", NOT_DECLARED) for name in sorted(set(selections) - set(declared))),
            *((name, ROLE_OTHER) for name in sorted(name for name, lib in libraries.items() if lib.role == "other")),
            *((name, NOT_EXPORTED) for name in sorted(name for name in named if name not in libraries)),
            *((name, WITH_SYMBOL) for name in sorted(set(symbol_orders))))


def named_by(snapshot: Snapshot, not_read: tuple[tuple[str, str], ...]) -> tuple[tuple[str, ...], ...]:
    """Who names each library not read: the jobs whose JCLLIB entry or JES selection names it,
    the members no job expanded whose JCLLIB names it, and the manifest when its order, a
    declared concatenation or a library's role names it."""
    manifest = snapshot.manifest
    declared = {*manifest.default_order, *(lib for order in manifest.jes_proclib_selections.values() for lib in order)}
    selecting: dict[str, set[str]] = {}
    for row in snapshot.rows.get("jes_selection", {}):
        selecting.setdefault(f"{CONCATENATION}{row[1]}", set()).add(f"JOB {row[0]}")
    out = []
    for library, state in not_read:
        who = {*snapshot.orders.get(library, ()), *snapshot.symbol_orders.get(library, ()), *selecting.get(library, ())}
        manifest_names = state == ROLE_OTHER or (state == NOT_EXPORTED and library in declared)
        out.append((*sorted(who), *(("THE MANIFEST",) if manifest_names else ())))
    return tuple(out)


def cover_of(snapshot: Snapshot) -> Cover:
    manifest = snapshot.manifest
    libraries = manifest.libraries
    counts = snapshot.counts
    not_read = libraries_not_read(manifest, snapshot.orders, snapshot.symbol_orders,
                                  (str(row[1]) for row in snapshot.rows.get("jes_selection", {})))
    return Cover(snapshot.snapshot_date, snapshot.oldest_date,
                 tuple(sorted(name for name, lib in libraries.items() if lib.role != "other")),
                 counts.get("members", 0) - counts.get("members_not_read", 0), snapshot.unresolved_rows(),
                 len(snapshot.not_parsed), counts.get("members_not_expanded", 0), counts.get("in_stream_records", 0),
                 not_read, counts.get("members_expanded", 0), counts.get("members_without_statement", 0),
                 counts.get("records", 0),
                 tuple((place, counts.get(key, 0)) for place, key in CLASS_COUNTS.items()),
                 counts.get(COMMENT_FIELDS, 0), counts.get(SYMBOL_STATEMENTS, 0), named_by(snapshot, not_read))


def split_job(job: str) -> tuple[str, int]:
    """("LIB(MEMBER)", n) of a job id; n is 0 when the member holds one job."""
    base, mark, number = job.rpartition(")#")
    return (base + ")", int(number)) if mark else (job, 0)


def member_of(job: str) -> str:
    key = split_job(job)[0]
    return key[key.index("(") + 1 : -1]


def disp_words(disp: str) -> str:
    return shown(disp) if disp else "NOT CODED"


def _where(ref: Ref) -> str:
    return f"{ref.library}({ref.member}) LINE {ref.line}"


def evidence_lines(refs: tuple[Ref, ...], first_only: bool = False) -> list[str]:
    """One line per evidence record, the statement first; long chains end with a count."""
    if first_only:
        return wrap(f"{INDENT}AT {_where(refs[0])}") if refs else []
    out: list[str] = []
    for shown, ref in enumerate(refs):
        if shown == EVIDENCE_LINES_MAX and len(refs) > EVIDENCE_LINES_MAX + 1:
            out.append(f"{INDENT}{len(refs) - shown} MORE EVIDENCE RECORDS IN THE RELATIONS FILE")
            break
        word = ROLE_WORDS.get(ref.role, ref.role.upper())
        if ref.role == "symbol":
            word = f"SYMBOL {ref.token.rstrip('=')} FROM"
        out += wrap(f"{INDENT}{word} {_where(ref)}")
    return out


def _sort_key(row: Row) -> tuple[tuple[int, int, str], ...]:
    return tuple((0, item, "") if isinstance(item, int) else (1, 0, item) for item in row)


def _reason(value: str) -> tuple[str, str]:
    reason, _, detail = value[len(UNRESOLVED) :].partition(":")
    return reason.upper(), detail


def shown(value: object) -> str:
    """A row value as the listing prints it: an unresolved one in words."""
    text = str(value)
    if not text.startswith(UNRESOLVED):
        return text
    reason, detail = _reason(text)
    return f"UNRESOLVED {reason}" + (f" {detail}" if detail else "")


class _Builder:
    def __init__(self, snapshot: Snapshot) -> None:
        self.snapshot = snapshot
        self.cover = cover_of(snapshot)
        self.entities: dict[tuple[str, str], Entity] = {}
        # Job names of each member in the order of their JOB statements.
        self.job_names: dict[str, list[str]] = {}
        cards = snapshot.rows.get("job_card", {})
        for row in sorted(cards, key=lambda r: (str(r[0]), str(r[1]), cards[r][0].line)):
            self.job_names.setdefault(f"{row[0]}({row[1]})", []).append(str(row[2]))
        # (job, step, ddname) of procedure DDs: an "added" row there lies beyond the concatenation.
        self.beyond = {row[:3] for row in snapshot.rows.get("dd", {}) if row[6] in ("proc", "override")}
        # The JES selections each job codes.
        self.selections: dict[str, set[str]] = {}
        for row in snapshot.rows.get("jes_selection", {}):
            self.selections.setdefault(str(row[0]), set()).add(str(row[1]))

    def entity(self, listing: str, name: str) -> Entity:
        return self.entities.setdefault((listing, name), Entity(listing, name))

    def rows(self, kind: str) -> list[tuple[Row, tuple[Ref, ...]]]:
        table = self.snapshot.rows.get(kind, {})
        return [(row, table[row]) for row in sorted(table, key=_sort_key)]

    def names(self, job: str) -> list[str]:
        key, number = split_job(job)
        names = self.job_names.get(key, [])
        return names[number - 1 : number] if number else names

    def job(self, job: str) -> list[str]:
        """"JOB lib(member)", and the job name where it is not the member name."""
        names = self.names(job)
        return [f"JOB {job}"] + ([f"JOB NAME {'/'.join(names)}"] if names != [member_of(job)] else [])

    def add(self, listing: str, name: str, kind: str, head: list[str], refs: tuple[Ref, ...], job: str = "",
            first_only: bool = False) -> None:
        lines = [line for item in head for line in wrap(item)] + evidence_lines(refs, first_only)
        cites = frozenset((ref.library, ref.member, ref.line) for ref in refs if ref.role == "statement")
        self.entity(listing, name).entries.append(Entry(kind, tuple(lines), job, cites))

    def unresolved(self, word: str, job: str, what: str, value: str, refs: tuple[Ref, ...], who: str = "") -> None:
        reason, detail = _reason(value)
        head = [f"{word:<5} {who or self.job(job)[0]} {what}", f"{INDENT}{reason}" + (f" {detail}" if detail else "")]
        self.add("UNRESOLVED", reason, word, head, refs, job)

    def call(self, listing: str, name: str, job: str, what: str, value: str, refs: tuple[Ref, ...]) -> None:
        """A job's call whose lookup is unresolved, filed under the name it calls beside the
        calls that were resolved, so a query by that name lists every caller."""
        if not is_member_name(name):
            return  # not a name: the UNRESOLVED listing states it
        reason, detail = _reason(value)
        head = [f"UNRESOLVED {self.job(job)[0]} {what}", *(INDENT + x for x in self.job(job)[1:]),
                f"{INDENT}{reason}" + (f" {detail}" if detail else "")]
        self.add(listing, name, "UNRESOLVED", head, refs, job)
        # The libraries not read this call would have searched: the concatenations its job
        # selects and the manifest does not declare.
        wanted = ({f"{CONCATENATION}{selection}" for selection in self.selections.get(job, ())}
                  if reason == "JES_PROCLIB_SELECTION" else set())
        unread = {item for item in self.cover.not_read if item[0] in wanted}
        if unread:
            entity = self.entity(listing, name)
            entity.unread |= unread
            entity.unread_calls += 1

    def member_calls(self, listing: str, kind: str, word: str) -> None:
        """A procedure call or INCLUDE statement no expanded job reached, as its member codes it."""
        for row, refs in self.rows(kind):
            library, member, step, name = (str(item) for item in row)
            who, what = f"MEMBER {library}({member})", f"STEP {step or '(NONE)'}"
            if name.startswith(UNRESOLVED):
                self.unresolved(word, "", what, name, refs, who)
                continue
            self.add(listing, name, "MEMBER", [f"{who} {what}", NOT_EXPANDED_NOTE], refs)

    def build(self) -> list[Entity]:
        self.datasets()
        self.procedures()
        self.programs()
        self.includes()
        self.symbols()
        self.jobs()
        self.coded()
        self.notes()
        for (listing, _), entity in self.entities.items():
            if listing == "JOBS":
                entity.entries.sort(key=lambda e: _JOB_ORDER.index(e.kind))
        self.coverage()
        return [self.entities[key] for key in sorted(self.entities, key=lambda k: (list(LISTINGS).index(k[0]), k[1]))]

    def datasets(self) -> None:
        for row, refs in self.rows("dd"):
            job, path, ddname, index, dataset, disp, origin = (str(item) for item in row)
            what = f"STEP {path} DD {ddname}+{index}"
            if dataset.startswith(UNRESOLVED):
                self.unresolved("DD", job, what, dataset, refs)
                continue
            if disp.startswith(UNRESOLVED):
                self.unresolved("DISP", job, what, disp, refs)
            head = [f"DD    {self.job(job)[0]} {what}", *(INDENT + x for x in self.job(job)[1:]),
                    f"{INDENT}NAME {dataset} DISP {disp_words(disp)} ORIGIN {origin.upper()}"]
            if origin == "added" and row[:3] in self.beyond:
                head += BEYOND_NOTE
            self.add("DATASETS", base_name(dataset), "DD", head, refs, job)
        for row, refs in self.rows("member_dd"):
            library, member, step, ddname, index, dataset, disp = (str(item) for item in row)
            who = f"MEMBER {library}({member})"
            what = f"STEP {step or '(NONE)'} DD {ddname or '(NO NAME)'}+{index}"
            if dataset.startswith(UNRESOLVED):
                self.unresolved("DD", "", what, dataset, refs, who)
                continue
            head = [f"{who} {what}", f"{INDENT}NAME {dataset} DISP {disp_words(disp)}", NOT_EXPANDED_NOTE]
            self.add("DATASETS", base_name(dataset), "MEMBER", head, refs)

    def procedures(self) -> None:
        overrides: dict[tuple[str, str], list[str]] = {}
        for row, refs in self.rows("proc_override"):
            job, path, symbol, value = (str(item) for item in row)
            overrides.setdefault((job, path), []).append(f"{symbol}={shown(value)}")
            if value.startswith(UNRESOLVED):
                self.unresolved("SET", job, f"STEP {path} SYMBOL {symbol}", value, refs)
        for row, refs in self.rows("proc_use"):
            job, path, name, library, rule = (str(item) for item in row)
            if library.startswith(UNRESOLVED):
                self.unresolved("PROC", job, f"STEP {path} PROC {name}", library, refs)
                self.call("PROCS", name, job, f"STEP {path}", library, refs)
                continue
            found = RULE_WORDS[rule] if library == IN_STREAM_LIBRARY else f"FROM {library} {RULE_WORDS[rule]}"
            given = " ".join(overrides.get((job, path), [])) or "NONE"
            head = [f"USE   {self.job(job)[0]} STEP {path}", *(INDENT + x for x in self.job(job)[1:]),
                    f"{INDENT}{found}", f"{INDENT}SYMBOLS GIVEN {given}"]
            self.add("PROCS", name, "USE", head, refs, job)
            if library != IN_STREAM_LIBRARY:
                self.entity("PROCS", name).aliases.add(f"{library}({name})")
        self.not_reached("PROCS")
        self.member_calls("PROCS", "member_proc", "PROC")
        for row, refs in self.rows("override_orphan"):
            job, path, name = (str(item) for item in row)
            head = [f"DD    {self.job(job)[0]} STEP {path} OVERRIDING DD {name}",
                    f"{INDENT}NO SUCH STEP IN THE PROCEDURE"]
            self.add("UNRESOLVED", "OVERRIDE_ORPHAN", "DD", head, refs, job)

    def programs(self) -> None:
        for row, refs in self.rows("program_run"):
            job, path, sequence, program = (str(item) for item in row)
            if program.startswith(UNRESOLVED):
                self.unresolved("PGM", job, f"STEP {path}", program, refs)
                continue
            head = [f"RUN   {self.job(job)[0]} STEP {path} SEQUENCE {int(sequence) + 1}",
                    *(INDENT + x for x in self.job(job)[1:])]
            self.add("PROGRAMS", program, "RUN", head, refs, job)
        for row, refs in self.rows("member_program"):
            library, member, step, program = (str(item) for item in row)
            who, what = f"MEMBER {library}({member})", f"STEP {step or '(NONE)'}"
            if program.startswith(UNRESOLVED):
                self.unresolved("PGM", "", what, program, refs, who)
                continue
            self.add("PROGRAMS", program, "MEMBER", [f"{who} {what}", NOT_EXPANDED_NOTE], refs)

    def includes(self) -> None:
        for row, refs in self.rows("include_use"):
            job, path, name, library, rule = (str(item) for item in row)
            where = f"STEP {path}" if path else "BEFORE THE FIRST STEP"
            if library.startswith(UNRESOLVED):
                self.unresolved("INCL", job, f"{where} INCLUDE {name}", library, refs)
                self.call("INCLUDES", name, job, where, library, refs)
                continue
            head = [f"USE   {self.job(job)[0]} {where}", *(INDENT + x for x in self.job(job)[1:]),
                    f"{INDENT}FROM {library} {RULE_WORDS[rule]}"]
            self.add("INCLUDES", name, "USE", head, refs, job)
            self.entity("INCLUDES", name).aliases.add(f"{library}({name})")
        self.not_reached("INCLUDES")
        self.member_calls("INCLUDES", "member_include", "INCL")

    def not_reached(self, listing: str) -> None:
        """A procedures-library member no job reached: listed as a procedure and as an INCLUDE
        group, since nothing that ran says which it is."""
        for row, refs in self.rows("member_not_expanded"):
            library, member, reason = (str(item) for item in row)
            if reason == "not_reached":
                self.add(listing, member, "MEMBER", [f"MEMBER {library}({member}) {NOT_REACHED}"], refs)
                self.entity(listing, member).aliases.add(f"{library}({member})")

    def symbols(self) -> None:
        for row, refs in self.rows("symbol_def"):
            library, member, symbol, kind, value = (str(item) for item in row)
            head = [f"DEF   {library}({member}) LINE {refs[0].line} {kind} {symbol}={value}"]
            self.entity("SYMBOLS", symbol).entries.append(Entry("DEF", tuple(x for h in head for x in wrap(h))))
        for row, refs in self.rows("symbol_use"):
            library, member, symbol = (str(item) for item in row)
            head = [f"USE   {library}({member}) LINE {refs[0].line}"]
            self.entity("SYMBOLS", symbol).entries.append(Entry("USE", tuple(x for h in head for x in wrap(h))))

    def jobs(self) -> None:
        def add(job: str, kind: str, text: str, refs: tuple[Ref, ...]) -> None:
            self.add("JOBS", job, kind, [f"{kind:<5} {text}"], refs, first_only=True)
            entity = self.entity("JOBS", job)
            entity.aliases.add(member_of(job))
            entity.aliases.update(self.names(job))

        for row, refs in self.rows("job_card"):
            add(f"{row[0]}({row[1]})", "NAME", str(row[2]), refs)
        for row, refs in self.rows("multi_job_member"):
            add(f"{row[0]}({row[1]})", "NOTE", f"MORE THAN ONE JOB IN THIS MEMBER, EACH EXPANDED AS {row[0]}({row[1]})#n",
                refs)
        for row, refs in self.rows("member_not_expanded"):
            if row[2] == "no_job_statement":
                add(f"{row[0]}({row[1]})", "NOTE", f"MEMBER {NO_JOB_STATEMENT}", refs)
        for row, refs in self.rows("jes_selection"):
            undeclared = str(row[1]) not in self.snapshot.manifest.jes_proclib_selections
            add(str(row[0]), "JES", f"SELECTS {row[1]}" + (", NOT DECLARED IN THE MANIFEST" if undeclared else ""), refs)
        for row, refs in self.rows("jcllib"):
            add(f"{row[0]}({row[1]})", "LIB", f"JCLLIB {int(row[2]) + 1} {row[3]}", refs)
        for row, refs in self.rows("job_step"):
            add(str(row[0]), "STEP", f"{int(row[1]) + 1:03d} {row[2] or '(NO NAME)'} {row[3]} {row[4]}", refs)
        for row, refs in self.rows("program_run"):
            add(str(row[0]), "RUN", f"{int(row[2]) + 1:03d} {row[1]} PROGRAM {shown(row[3])}", refs)
        for row, refs in self.rows("proc_use"):
            rule = RULE_WORDS.get(str(row[4]), "")
            add(str(row[0]), "PROC", f"{row[1]} USES {row[2]} FROM {shown(row[3])} {rule}".rstrip(), refs)
        for row, refs in self.rows("proc_override"):
            add(str(row[0]), "GIVEN", f"{row[1]} {row[2]}={shown(row[3])}", refs)
        for row, refs in self.rows("include_use"):
            add(str(row[0]), "INCL", f"{row[1] or '(BEFORE THE FIRST STEP)'} {row[2]} FROM {shown(row[3])}", refs)
        for row, refs in self.rows("dd"):
            origin = str(row[6]).upper() + (", UNVERIFIED CONVENTION" if row[6] == "added" and row[:3] in self.beyond else "")
            text = f"{row[1]} {row[2]}+{row[3]} DISP {disp_words(str(row[5]))} {shown(row[4])} ({origin})"
            add(str(row[0]), "DD", text, refs)
        for row, refs in self.rows("dd_other"):
            add(str(row[0]), "OTHER", f"{row[1]} {row[2]} {str(row[3]).upper()}", refs)
        for row, refs in self.rows("cond_ctx"):
            text = " ".join(x for x in (f"COND {row[2]}" if row[2] else "", str(row[3])) if x)
            add(str(row[0]), "COND", f"{row[1]} {text}", refs)
        for row, refs in self.rows("override_orphan"):
            add(str(row[0]), "ORPHN", f"{row[1]} OVERRIDING DD {row[2]} NAMES NO STEP OF THE PROCEDURE", refs)

    def coded(self) -> None:
        """Every name a statement codes, in the listing of its kind: when no entry reached by
        that name cites the statement's record (a DD every call overrides, a DUMMY or SYSOUT
        DD, a JCLLIB library, a JOB statement in a procedures library), a CODED entry does."""
        reach: dict[tuple[str, str], list[Entity]] = {}
        for (listing, name), entity in self.entities.items():
            for key in {name, *entity.aliases}:
                reach.setdefault((listing, key), []).append(entity)
        for row, refs in self.rows("name_coded"):
            library, member, operation, operand, kind, coded = (str(row[i]) for i in (0, 1, 3, 4, 5, 6))
            target = CODED_LISTINGS[kind]
            key = base_name(coded) if target == "DATASETS" else coded
            record = (library, member, int(row[2]))
            entities = reach.setdefault((target, key), [])
            if any(record in entry.cites for entity in entities for entry in entity.entries):
                continue
            if operand in MODEL_OPERANDS:
                head = [f"CODED {operation} STATEMENT, OPERAND {operand}=", CODED_NOTE, MODEL_NOTE]
            elif operand == EXPRESSION:
                head = [f"CODED {operation} STATEMENT, IN ITS EXPRESSION", CODED_NOTE, EXPRESSION_NOTE]
            else:
                head = [f"CODED {operation} STATEMENT", CODED_NOTE]
            self.add(target, key, "CODED", head, refs)
            if self.entity(target, key) not in entities:
                entities.append(self.entity(target, key))

    def notes(self) -> None:
        """A procedure or INCLUDE name no call found and no library read holds as a member:
        its entity says so, and names the libraries that were not read, those its calls would
        have searched first. Any other entity some of whose calls would have searched a library
        not read names those libraries."""
        held = {member for _, member in self.snapshot.members_read}
        for (listing, name), entity in self.entities.items():
            if listing not in ("PROCS", "INCLUDES"):
                continue
            if name not in held and not any(entry.kind == "USE" for entry in entity.entries):
                unread = self.cover.unread(UNREAD_SHOWN, entity.unread)
                entity.note = f"NO LIBRARY READ HOLDS A MEMBER {name}; LIBRARIES NOT READ: {unread}"
            elif entity.unread:
                unread = ", ".join(f"{n} ({state})" for n, state in self.cover.not_read if (n, state) in entity.unread)
                entity.note = f"{entity.unread_calls} CALLS SEARCH LIBRARIES NOT READ: {unread}"

    def coverage(self) -> None:
        entity = self.entity("COVERAGE", "COVERAGE")
        for kind, text in coverage_lines(self.snapshot):
            entity.entries.append(Entry(kind, tuple(wrap(text))))


_JOB_ORDER = ["NAME", "NOTE", "JES", "LIB", "STEP", "RUN", "PROC", "GIVEN", "INCL", "DD", "OTHER", "COND", "ORPHN", "CODED"]
_COUNT_WORDS = (
    ("jobs", "JOBS EXPANDED"),
    ("members_with_more_than_one_job", "MEMBERS WITH MORE THAN ONE JOB, EACH JOB EXPANDED"),
    ("members_not_expanded", "MEMBERS READ BUT NOT EXPANDED"),
    ("members_not_read", "MEMBERS OF LIBRARIES WITH ROLE OTHER, NOT READ"),
    ("records", "RECORDS READ"),
    ("statements", "STATEMENTS READ"),
    ("in_stream_records", "IN-STREAM RECORDS NOT READ (DATA AND UTILITY CONTROL STATEMENTS)"),
)


def coverage_lines(snapshot: Snapshot) -> Iterator[tuple[str, str]]:
    """(kind, line) of the coverage report: what was read, what was not, and why."""
    manifest = snapshot.manifest
    for name in sorted(manifest.libraries):
        library = manifest.libraries[name]
        yield "LIBRARY", f"LIBRARY {name} ROLE {library.role.upper()} EXPORTED {library.exported}"
    jobs = Counter(str(row[1]) for row in snapshot.rows.get("jes_selection", {}))
    for name, state in cover_of(snapshot).not_read:
        if state == NOT_EXPORTED:
            yield "LIBRARY", f"LIBRARY {name} NOT EXPORTED, NAMED IN A SEARCH ORDER"
        elif state == WITH_SYMBOL:
            yield "LIBRARY", f"LIBRARY {name} WRITTEN WITH A SYMBOL, NAMED IN A JCLLIB ORDER"
        elif state == NOT_DECLARED:
            selected = jobs[name.removeprefix(CONCATENATION)]
            yield "LIBRARY", f"{name} NOT DECLARED IN THE MANIFEST, SELECTED BY {selected} JOBS"
    order = ", ".join(manifest.default_order) or "NONE"
    yield "ORDER", f"DECLARED SEARCH ORDER {order}"
    for key, words in _COUNT_WORDS:
        yield "COUNT", f"COUNT {snapshot.counts.get(key, 0)} {words}"
    for lib, member, reason in sorted(snapshot.rows.get("member_not_expanded", {}), key=_sort_key):
        words = NO_JOB_STATEMENT if reason == "no_job_statement" else NOT_REACHED
        yield "NOT EXPANDED", f"MEMBER {lib}({member}) {words}"
    reasons: dict[str, int] = {}
    relations = 0
    for rows in snapshot.rows.values():
        relations += len(rows)
        for row in rows:
            if is_unresolved(row):
                value = next(str(item) for item in row if isinstance(item, str) and item.startswith(UNRESOLVED))
                reasons[_reason(value)[0]] = reasons.get(_reason(value)[0], 0) + 1
    orphans = len(snapshot.rows.get("override_orphan", {}))
    yield "COUNT", f"COUNT {relations} RELATIONS"
    for reason, count in sorted(reasons.items()):
        yield "UNRESOLVED", f"UNRESOLVED {count} {reason}"
    if orphans:
        yield "UNRESOLVED", f"UNRESOLVED {orphans} OVERRIDE_ORPHAN (NOT IN THE UNRESOLVED COUNT)"
    for where, member, line, what in snapshot.not_parsed:
        yield "NOT PARSED", f"NOT PARSED {where}({member}) LINE {line}: {what.upper()}"


def entities(snapshot: Snapshot) -> list[Entity]:
    """Every entity of every listing with its entries, in listing and name order."""
    return _Builder(snapshot).build()


def file_name(entity: str) -> str:
    """A part file name stem the converter accepts as a bookmark: only A-Z 0-9 @ # $ and _."""
    safe = "".join(ch if ch in _FILE_SAFE else "_" for ch in entity.upper())
    if len(safe) > FILE_NAME_MAX:
        digest = hashlib.sha256(entity.encode("utf-8")).hexdigest()[:8].upper()
        safe = f"{safe[: FILE_NAME_MAX - 9]}_{digest}"
    return safe


def parts(entity: Entity, cover: Cover, budget: int = PART_BUDGET, cap: int = 0) -> list[list[str]]:
    """The lines of each part of an entity. A capped entity shows its first `cap` entries and
    says so in every part."""
    shown = entity.entries[:cap] if cap else entity.entries
    head = [*entity.head(), *cover.lines(), "PART 00000 OF 00000", *entity.summary()]
    if len(shown) < len(entity.entries):
        head.append(f"FIRST {len(shown)} OF {len(entity.entries)} ENTRIES, FULL LIST IN THE RELATIONS FILE")
    room = budget - cost(head)
    groups: list[list[Entry]] = [[]]
    used = 0
    for entry in shown:
        need = cost(entry.lines)
        if need > room:
            raise EstateError(f"{LISTINGS[entity.listing]} {entity.name}: one entry does not fit a part of {budget}")
        if groups[-1] and used + need > room:
            groups.append([])
            used = 0
        groups[-1].append(entry)
        used += need
    out = []
    for number, group in enumerate(groups, 1):
        lines = [line if not line.startswith("PART 00000") else f"PART {number} OF {len(groups)}" for line in head]
        for entry in group:
            lines.append("")
            lines.extend(entry.lines)
        out.append(lines)
    return out


def documents(all_entities: list[Entity], cover: Cover, *, budget: int = PART_BUDGET, cap: int = 0,
              document_parts: int = DOCUMENT_PARTS, prefix: str = NAME_PREFIX,
              listings: tuple[str, ...] = tuple(LISTINGS)) -> list[Document]:
    """The listing documents: one per listing in `listings`, more when a listing has more
    parts than a document may hold. Raises EstateError when two parts would get one file name."""
    unknown = sorted(set(listings) - set(LISTINGS))
    if unknown or not listings:
        raise EstateError(f"listings are chosen from {', '.join(LISTINGS)}")
    if not PART_BUDGET_MIN <= budget <= PART_BUDGET:
        raise EstateError(f"the part size must be {PART_BUDGET_MIN}-{PART_BUDGET} characters")
    if not 1 <= document_parts <= DOCUMENT_PARTS_MAX:
        raise EstateError(f"a document holds 1-{DOCUMENT_PARTS_MAX} parts")
    out: list[Document] = []
    date = cover.date.replace("-", "")
    title = TITLE.format(date=cover.date)
    for listing in (name for name in LISTINGS if name in listings):
        made: list[Part] = []
        names: dict[str, str] = {}
        for entity in (e for e in all_entities if e.listing == listing):
            stem = file_name(entity.name)
            if names.setdefault(stem, entity.name) != entity.name:
                raise EstateError(f"{entity.name} and {names[stem]} would get the same part file name")
            pieces = parts(entity, cover, budget, cap)
            width = max(4, len(str(len(pieces))))
            made += [Part(f"{stem}_P{number:0{width}d}", tuple(lines)) for number, lines in enumerate(pieces, 1)]
        groups = [made[start : start + document_parts] for start in range(0, len(made), document_parts)]
        for number, group in enumerate(groups, 1):
            doc_id = f"{prefix}-{listing}-{date}" + (f"-{number:02d}" if len(groups) > 1 else "")
            out.append(Document(doc_id, title, listing, tuple(group)))
    return out


def query_name(text: str) -> str:
    """The name a query asks for, cut by the rule the text index was cut by (cards.runs): one run,
    as cards.name_of reads it. Anything else is refused."""
    found = runs(text)
    if len(found) != 1:
        raise EstateError(NOT_ONE_NAME)
    return name_of(found[0])


# (run, library, member, place, numbers of the records or values of the place that hold the run)
Seen = Sequence[tuple[str, str, str, str, frozenset[int]]]


def _place_lines(places: dict[tuple[str, str, str], set[int]]) -> list[str]:
    """One line per place, in the order given, at most PLACES_SHOWN of them."""
    out = []
    for library, member, place in list(places)[:PLACES_SHOWN]:
        count = len(places[(library, member, place)])
        if place == MEMBER_NAME:
            out.append(f"{INDENT}{library}({member}) {place}")
        elif library:
            out.append(f"{INDENT}{library}({member}) {count} {place}")
        else:
            out.append(f"{INDENT}{count} {place}")
    if len(places) > PLACES_SHOWN:
        out.append(f"{INDENT}{len(places) - PLACES_SHOWN} MORE PLACES")
    return out


def occurrences(listing: str, name: str, seen: Seen, elsewhere: Iterable[str], unread: Sequence[str] = ()) -> list[str]:
    """What an answer says of a name no entry of the listing is filed under and that the text
    index, another listing or the libraries not read hold: the other listings, that it is a
    library not read and who names it, the places that hold it as a whole name, and how many
    longer names hold it in the other places. Never a run of the text: only the name asked,
    members, place words and counts. `seen` holds every run that contains the name, in place order."""
    out = wrap(f"NO ENTRY OF THE {listing} LISTING IS FILED UNDER {name}.")
    others = list(elsewhere)
    if others:
        out += wrap(f"OTHER LISTINGS WITH ENTRIES UNDER {name}: {', '.join(others)}")
    out += unread
    whole: dict[tuple[str, str, str], set[int]] = {}
    for run, library, member, place, numbers in seen:
        if name_of(run) == name:
            whole.setdefault((library, member, place), set()).update(numbers)
    # A place that holds the name whole is not named again for the longer names it holds.
    inside: dict[tuple[str, str, str], set[int]] = {}
    longer: set[str] = set()
    for run, library, member, place, numbers in seen:
        named = name_of(run)
        if named != name and (library, member, place) not in whole:
            longer.add(named if name in named else run)
            inside.setdefault((library, member, place), set()).update(numbers)
    if whole:
        out += [*wrap(f"{name} OCCURS AS A WHOLE NAME IN {len(whole)} PLACES:"), *_place_lines(whole)]
    if inside:
        out += [*wrap(f"{name} OCCURS INSIDE {len(longer)} LONGER NAMES IN {len(inside)} PLACES:"),
                *_place_lines(inside)]
    return out


def answer(listing: str, name: str, found: list[tuple[str, str, list[str]]], cover: Cover, seen: Seen = (),
           elsewhere: Iterable[str] = ()) -> list[str]:
    """The lines of a query answer: the same header lines as a listing part, then every entry;
    `found` holds (entity, total line, entry lines) per matching entity. With none, what the text
    index and the other listings hold of the name, or, when they hold nothing, the one sentence of
    an absence."""
    label = LISTINGS[listing]
    unread = cover.not_read_lines(name)
    if not found:
        head = [*wrap(f"{label} {name}"), *cover.lines()]
        others = list(elsewhere)
        held = seen or others or unread
        return [*head, *(occurrences(listing, name, seen, others, unread) if held else cover.not_found(name))]
    out: list[str] = []
    for entity, total, lines in found:
        if out:
            out.append("")
        summary = [line for text in total.split("\n") for line in wrap(text)]
        # A library not read is said to be one, with who names it, after the first cover.
        out += [*wrap(f"{label} {entity}"), *cover.lines(), *([] if len(out) else unread), *summary, "", *lines]
    return out
