"""Cross-reference listing of a snapshot: 80-column text, one file per entity part.

Each part repeats the snapshot date, the library and member counts, the unresolved
and not-parsed counts, "PART n OF m" and its entity's totals, so a reader of one
part knows what it is not seeing. Parts are sized so that the text converter and
ingest make exactly one chunk of each; the operator procedure and
tests/test_estate_map.py compare the counts the converter prints.
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from mainframe_rag.tools.estate_map.relations import (
    IN_STREAM_LIBRARY,
    UNRESOLVED,
    EstateError,
    Ref,
    Row,
    Snapshot,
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
NOT_REACHED = "READ, NOT EXPANDED: NO EXPANDED JOB REACHED IT"
NO_JOB_STATEMENT = "READ, NOT EXPANDED: IT HOLDS NO JOB STATEMENT"
_FILE_SAFE = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789@#$")


@dataclass(frozen=True, slots=True)
class Cover:
    """What every part and every query answer states about the snapshot."""

    date: str
    oldest: str
    libraries: tuple[str, ...]  # the libraries read: role jobs or procs
    members: int
    unresolved: int
    not_parsed: int
    not_expanded: int = 0  # members read and reached by no job
    in_stream: int = 0  # in-stream records not read
    not_read: tuple[str, ...] = ()  # libraries with role other

    def lines(self) -> list[str]:
        count = len(self.libraries) + len(self.not_read)
        counts = f"{count} LIBRARIES  {self.members} MEMBERS"
        out = wrap(f"SNAPSHOT {self.date}  {counts}  {self.unresolved} UNRESOLVED  {self.not_parsed} NOT PARSED")
        out += wrap(f"{self.not_expanded} MEMBERS READ BUT NOT EXPANDED  {self.in_stream} IN-STREAM RECORDS NOT READ")
        if self.oldest != self.date:
            out.append(f"LIBRARY EXPORT DATES {self.oldest} TO {self.date}")
        return out

    def not_found(self) -> list[str]:
        """Absence over what was read, with what was read and not expanded and what was not read."""
        text = (f"NOT FOUND IN THE SNAPSHOT OF {self.date} COVERING {', '.join(self.libraries) or 'NO LIBRARY'};"
                f" {self.not_expanded} MEMBERS READ BUT NOT EXPANDED, {self.in_stream} IN-STREAM RECORDS NOT READ")
        if self.not_read:
            text += f"; NOT READ: {', '.join(self.not_read)}"
        return wrap(text)


@dataclass(frozen=True, slots=True)
class Entry:
    kind: str
    lines: tuple[str, ...]
    job: str = ""


@dataclass(slots=True)
class Entity:
    listing: str
    name: str
    entries: list[Entry] = field(default_factory=list)
    aliases: set[str] = field(default_factory=set)

    def total(self) -> str:
        counts: dict[str, int] = {}
        for entry in self.entries:
            counts[entry.kind] = counts.get(entry.kind, 0) + 1
        jobs = len({entry.job for entry in self.entries if entry.job})
        text = f"TOTAL {len(self.entries)} ENTRIES" + (f" IN {jobs} JOBS" if jobs else "")
        return text + ": " + ", ".join(f"{n} {kind}" for kind, n in sorted(counts.items()))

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


def cover_of(snapshot: Snapshot) -> Cover:
    libraries = snapshot.manifest.libraries
    return Cover(snapshot.snapshot_date, snapshot.oldest_date,
                 tuple(sorted(name for name, lib in libraries.items() if lib.role != "other")),
                 snapshot.counts.get("members", 0), snapshot.unresolved_rows(), len(snapshot.not_parsed),
                 snapshot.counts.get("members_not_expanded", 0), snapshot.counts.get("in_stream_records", 0),
                 tuple(sorted(name for name, lib in libraries.items() if lib.role == "other")))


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
        self.entities: dict[tuple[str, str], Entity] = {}
        # Job names of each member in the order of their JOB statements.
        self.job_names: dict[str, list[str]] = {}
        cards = snapshot.rows.get("job_card", {})
        for row in sorted(cards, key=lambda r: (str(r[0]), str(r[1]), cards[r][0].line)):
            self.job_names.setdefault(f"{row[0]}({row[1]})", []).append(str(row[2]))
        # (job, step, ddname) of procedure DDs: an "added" row there lies beyond the concatenation.
        self.beyond = {row[:3] for row in snapshot.rows.get("dd", {}) if row[6] in ("proc", "override")}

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
        self.entity(listing, name).entries.append(Entry(kind, tuple(lines), job))

    def unresolved(self, word: str, job: str, what: str, value: str, refs: tuple[Ref, ...], who: str = "") -> None:
        reason, detail = _reason(value)
        head = [f"{word:<5} {who or self.job(job)[0]} {what}", f"{INDENT}{reason}" + (f" {detail}" if detail else "")]
        self.add("UNRESOLVED", reason, word, head, refs, job)

    def build(self) -> list[Entity]:
        self.datasets()
        self.procedures()
        self.programs()
        self.includes()
        self.symbols()
        self.jobs()
        self.coverage()
        return [self.entities[key] for key in sorted(self.entities, key=lambda k: (list(LISTINGS).index(k[0]), k[1]))]

    def datasets(self) -> None:
        for row, refs in self.rows("dd"):
            job, path, ddname, index, dataset, disp, origin = (str(item) for item in row)
            what = f"STEP {path} DD {ddname}+{index}"
            if dataset.startswith(UNRESOLVED):
                self.unresolved("DD", job, what, dataset, refs)
                continue
            if dataset.startswith("&&"):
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
            if dataset.startswith("&&"):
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
                continue
            if library == IN_STREAM_LIBRARY:
                entity = f"{name} IN-STREAM IN {job}"
            else:
                entity = f"{library}({name})"
            given = " ".join(overrides.get((job, path), [])) or "NONE"
            head = [f"USE   {self.job(job)[0]} STEP {path} {RULE_WORDS[rule]}", *(INDENT + x for x in self.job(job)[1:]),
                    f"{INDENT}SYMBOLS GIVEN {given}"]
            self.add("PROCS", entity, "USE", head, refs, job)
            self.entity("PROCS", entity).aliases.add(name)
        self.not_reached("PROCS")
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
                continue
            head = [f"USE   {self.job(job)[0]} {where} {RULE_WORDS[rule]}", *(INDENT + x for x in self.job(job)[1:])]
            self.add("INCLUDES", f"{library}({name})", "USE", head, refs, job)
            self.entity("INCLUDES", f"{library}({name})").aliases.add(name)
        self.not_reached("INCLUDES")

    def not_reached(self, listing: str) -> None:
        """A procedures-library member no job reached: listed as a procedure and as an INCLUDE
        group, since nothing that ran says which it is."""
        for row, refs in self.rows("member_not_expanded"):
            library, member, reason = (str(item) for item in row)
            if reason == "not_reached":
                self.add(listing, f"{library}({member})", "MEMBER", [f"MEMBER {library}({member}) {NOT_REACHED}"], refs)
                self.entity(listing, f"{library}({member})").aliases.add(member)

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
        for (listing, _), entity in self.entities.items():
            if listing == "JOBS":
                entity.entries.sort(key=lambda e: _JOB_ORDER.index(e.kind))

    def coverage(self) -> None:
        entity = self.entity("COVERAGE", "COVERAGE")
        for kind, text in coverage_lines(self.snapshot):
            entity.entries.append(Entry(kind, tuple(wrap(text))))


_JOB_ORDER = ["NAME", "NOTE", "LIB", "STEP", "RUN", "PROC", "GIVEN", "INCL", "DD", "OTHER", "COND", "ORPHN"]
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
    head = [*entity.head(), *cover.lines(), "PART 00000 OF 00000", *wrap(entity.total())]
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


def answer(listing: str, name: str, found: list[tuple[str, str, list[str]]], cover: Cover) -> list[str]:
    """The lines of a query answer: the same header lines as a listing part, then every entry;
    `found` holds (entity, total line, entry lines) per matching entity."""
    label = LISTINGS[listing]
    if not found:
        return [*wrap(f"{label} {name}"), *cover.lines(), *cover.not_found()]
    out: list[str] = []
    for entity, total, lines in found:
        if out:
            out.append("")
        out += [*wrap(f"{label} {entity}"), *cover.lines(), *wrap(total), "", *lines]
    return out
