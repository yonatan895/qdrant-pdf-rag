"""The unified Markdown form: render from lines + roles, the word check, the structure report.

Render adds only closed scaffolding: Markdown marks, the list labels the extraction computed
from Word's numbering, the two image markers, footnote marks, table pipes, and the header
block's field names. The word check proves the body holds every source word, in order, and
nothing else; it compares with the extraction, not with the .docx.
"""

from __future__ import annotations

import re
import unicodedata
from collections import Counter
from datetime import date
from difflib import SequenceMatcher
from typing import Any

from mainframe_rag.regexes import DOCNO_RE
from mainframe_rag.tools.docx_unify.extract import LINES_FORMAT, MARGINAL, Refused, earlier_key
from mainframe_rag.tools.docx_unify.structure import (
    PARAGRAPH_ROLES,
    ROLES,
    TABLE_ROLES,
    Role,
)

# Corpus text: changing either marker changes every document, so neither is a setting.
IMAGE_NO_TEXT = "[image without text: the instruction in this image is not available as text]"
IMAGE_ALT = "[image, alternative text:"
NOT_STATED = "not stated"
KINDS = ("procedure", "runbook", "reference", "form")
STATUSES = ("current", "superseded", "unknown")
TITLE_MAX_CHARS = 200  # a citation field's bound (retrieve/query.py CITE_TITLE_MAX_CHARS)
# The header block's lines, exactly as render writes them (docs/install_and_ops.md, "The header
# block"): a value is one or more characters with no blank at either end and no run of three
# blanks (check_field refuses any other), Kind and Status are closed lists, a date is YYYY-MM-DD.
_VALUE = r"[^ ](?:(?! {3}).)*?(?<! )"
_DATE = rf"\d{{4}}-\d{{2}}-\d{{2}}|{NOT_STATED}"


def _one_of(words: tuple[str, ...]) -> str:
    return "|".join(map(re.escape, (*words, NOT_STATED)))


_FIELD_LINES = (
    re.compile(rf"Document: (?P<doc_id>\S+)   Kind: (?P<kind>{_one_of(KINDS)})   Area: (?P<area>{_VALUE})"),
    re.compile(rf"Audience: (?P<audience>{_VALUE})   Owner: (?P<owner>{_VALUE})   Status: (?P<status>{_one_of(STATUSES)})"),
    re.compile(rf"Reviewed: (?P<reviewed>{_DATE})   Review by: (?P<review_by>{_DATE})   Source: (?P<name>{_VALUE}), "
               rf"sha256 (?P<sha>[0-9a-f]{{64}}), migrated (?P<migrated>{_DATE})"),
    re.compile(rf"Version: (?P<version>{_VALUE})"),
    re.compile(rf"English title: (?P<english_title>{_VALUE})"),
    re.compile(rf"English summary: (?P<english_summary>{_VALUE})"),
)
# a property name has no blank at either end and holds no colon before a blank nor ends in one (render
# refuses any other), so the first ': ' ends it
_CARRIED = re.compile(rf"Property (?P<rest>(?P<prop>[^ ](?:(?!: ).)*?(?<![ :])): (?P<value>{_VALUE}))"
                      rf"|(?:Header|Footer): (?P<head>{_VALUE})")
# The stem shape citations treat as a leading doc id (mainframe_rag/agent/cites.py,
# _GENERIC_STEM_LED_RE). Kept here so the tool never loads the agent package; a test pins the two
# patterns equal.
STEM_LED_RE = re.compile(r"^[A-Za-z0-9]+(?:[-_.][A-Za-z0-9]+)+\s+")
_ROLE_LINE = re.compile(r"(\d+) (\S+) (\S+) (explicit|inferred) ([^|]+?)(?: \| .*)?")
_TOKEN = re.compile(r"\w+")
_WORDLIKE = re.compile(r"\w")
_NOTE_MARK = re.compile(r"\[\^\d+\]:?")
_ALT_MARK = re.compile(r"\[image, alternative text: (.*?)\]")
_ESCAPE_START = ("#", "```", "~~~", ">", "|")

# ---- what the ingest text reader does before it reads any structure (its documentation: docs/ingest.md,
# section 2, "Text documents", as the text entry adds it), restated here because the tool never
# imports ingest; a test pins both lists to the documented ones. Each escape below is decided on the text as the reader will see it.
# Removed: these code points, and a terminal escape sequence as a whole (ESC, '[', parameter bytes,
# intermediate bytes, one final byte). A ligature U+FB00-FB06 is spelled out, which never makes or
# unmakes a mark, so the escapes need not see it.
READER_REMOVED = ((0x0000, 0x0008), (0x000B, 0x000C), (0x000E, 0x001F), (0x007F, 0x007F), (0x200B, 0x200D),
                  (0x202A, 0x202E), (0x2066, 0x2069), (0xFEFF, 0xFEFF))
_READER_REMOVED_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|["
                                + "".join(f"{re.escape(chr(a))}-{re.escape(chr(b))}" for a, b in READER_REMOVED) + "]")
# Line ends: the reader ends a line at each of these wherever it stands, so none is written inside a
# line (a line break inside a paragraph, and any of these inside a run, is written as one blank).
READER_LINE_ENDS = "\n\r" + chr(0x85) + chr(0x2028) + chr(0x2029)
_LINE_ENDS_TO_BLANK = str.maketrans(dict.fromkeys(READER_LINE_ENDS, " "))
# The direction marks the reader keeps (LRM, RLM, ALM): allowed in a header value and in the title.
KEPT_MARKS = (chr(0x200E), chr(0x200F), chr(0x61C))
# What a header value the reader reads as empty is made of (docs/ingest.md, "Empty values"): blanks,
# the no-break spaces U+00A0, U+2007 and U+202F, and the direction marks.
READER_EMPTY_VALUE = " \t" + chr(0xA0) + chr(0x2007) + chr(0x202F) + "".join(KEPT_MARKS)
# Commas a citation rewrites (retrieve/query.py _cite_part): a blank before one, or two with only blanks between.
_COMMAS = "," + chr(0xFF0C)
_CITE_COMMA_RE = re.compile(rf"\s[{_COMMAS}]|[{_COMMAS}]\s*[{_COMMAS}]")

# The rules propose writes (structure.py), and "person" and "model", the rules the roles file asks a
# person or a model to write: the closed list a report names. A rule that carries a Word style name
# is named by its kind alone; any other rule is reported as "other".
RULE_CODES = frozenset((
    "precondition label", "steps label", "emphasised line that opens like a prohibition", "outline level",
    "typed number on an emphasised line with numbered lines under it", "all capitals", "whole line bold and short",
    "same text as the title", "title property, repeated by the first heading", "title property", "title style",
    "text box at the top", "page header", "first heading-like line", "property line", "header line", "footer line",
    "footnote line", "endnote line", "warning label", "numbered list item",
    "numbered list item (numbering from the style)", "numbered list item (number not printed)",
    "numbered list item (numbering from the style) (number not printed)", "typed step number",
    "typed decimal number under a numbered heading", "typed sub-step label", "typed letter directly under a heading",
    "follows a precondition label", "plain text", "one-cell table", "header row names a step column",
    "first column holds step numbers", "no borders or one row of two cells", "table with borders",
    "the kept roles name another title", "person", "model"))
_RULE_KINDS = ("style map", "heading_style", "based_on_style", "title_style")


def rule_code(rule: str) -> str:
    """The closed name a report gives a role's rule."""
    if rule in RULE_CODES:
        return rule
    kind, sep, _ = rule.partition(": ")
    if sep and kind in _RULE_KINDS:
        return kind
    if re.fullmatch(r"font size [0-9.]+ pt against body [0-9.]+ pt", rule):
        return "font size"
    return "other"


def reader_view(text: str) -> str:
    """The text as the ingest reader sees it when it reads structure: without what it removes."""
    return _READER_REMOVED_RE.sub("", text)


def _kept(text: str) -> list[int]:
    """The positions of the characters the reader keeps, in order."""
    if not _READER_REMOVED_RE.search(text):
        return list(range(len(text)))
    gone = {i for m in _READER_REMOVED_RE.finditer(text) for i in range(m.start(), m.end())}
    return [i for i in range(len(text)) if i not in gone]


def _start_mark(line: str) -> int | None:
    """Where a line, as the reader sees it, starts (after at most three spaces) with a mark it reads
    as structure, or with a backslash it removes (one before such a mark or before another
    backslash): the position of that character in the line. None for every other line."""
    keep = _kept(line)
    seen = "".join(line[i] for i in keep)
    rest = seen.lstrip(" ")
    lead = len(seen) - len(rest)
    if lead > 3 or not rest:
        return None
    if rest.startswith(_ESCAPE_START) or (rest[0] == "\\" and rest[1:].startswith((*_ESCAPE_START, "\\"))):
        return keep[lead]
    return None


def _heading_end(text: str) -> int | None:
    """Where a heading's words, as the reader sees them, end in a blank, then backslashes and a run of
    number signs (which it would read as a closing run, or as its heading-end escape): the position of
    the first backslash or number sign of that ending. None otherwise."""
    keep = _kept(text)
    seen = "".join(text[i] for i in keep).rstrip(" \t")
    run = seen.rstrip("#")
    words = run.rstrip("\\")
    if run == seen or not words or words[-1] not in " \t":
        return None
    return keep[len(words)]


def _heading_escaped(text: str) -> str:
    """One backslash before a heading's final run (blank, backslashes, number signs), so the reader
    keeps the run as words; _heading_unescaped is its exact inverse."""
    at = _heading_end(text)
    return text if at is None else text[:at] + "\\" + text[at:]


def _heading_unescaped(text: str) -> str:
    at = _heading_end(text)
    return text if at is None else text[:at] + text[at + 1:]


def check_doc_id(doc_id: str) -> None:
    """The doc id is an ASCII file stem of the shape ingest and citations take (letters and
    digits joined by - _ or ., at least two parts, at most 100 characters) and holds no IBM
    form number. Stricter than or equal to the Markdown converter's check."""
    led = STEM_LED_RE.match(doc_id + " ")
    if led is None or led.end() != len(doc_id) + 1 or len(doc_id) > 100:
        raise Refused("doc id must be letters and digits joined by - _ or . (at least two parts, "
                      "at most 100 characters), e.g. SITE-PROC-BACKUP-2026")
    if DOCNO_RE.search(doc_id) or re.search(r"[A-Z]{2,4}\d{2}-\d{4}", doc_id.upper()):
        raise Refused("doc id must not contain an IBM form number")


def title_problem(title: str) -> str | None:
    """Why a citation would show the title differently, or None. Every refusal reason here is
    a superset of what the citation rules strip or rewrite (retrieve/query.py clean_cite_field
    and _cite_part), so a title that passes is cited exactly as written, less the direction marks
    the reader keeps in the stored title (KEPT_MARKS), which a citation drops: they are invisible.
    A comma is carried: the citation keeps it unless a blank stands before it, another follows it
    with only blanks between, or it stands at either end (_cite_part rewrites those)."""
    if not title or not any(ch.isalnum() for ch in title):
        return "has no letter or digit"
    if len(title) > TITLE_MAX_CHARS:
        return f"is longer than {TITLE_MAX_CHARS} characters"
    if _CITE_COMMA_RE.search(title) or title[:1] in _COMMAS or title[-1:] in _COMMAS:
        return "has a comma a citation rewrites (a blank before it, two in a row, or one at either end)"
    if any(ch.isspace() and ch != " " for ch in title) or "  " in title or title != title.strip():
        return "has spacing a citation collapses"
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp") and ch not in KEPT_MARKS for ch in title):
        return "contains control or format characters a citation drops"
    if re.search(r"\b[Pp]{1,2}\.", title):
        return "contains a page mark (p. or pp.)"
    if DOCNO_RE.search(title) or re.search(r"[A-Z]{2,4}\d{2}-\d{4}", title):
        return "contains an IBM form number"
    if " > " in title:
        return "contains ' > ', the heading path separator"
    return None


def check_field(name: str, value: str) -> None:
    if (not value.strip(READER_EMPTY_VALUE) or "   " in value or value != value.strip()
            or any(not ch.isprintable() and ch not in KEPT_MARKS for ch in value) or len(value) > 200):
        raise Refused(f"header field {name}: one line of printable text (not direction marks alone), no blank at "
                      "either end, no run of three spaces, at most 200 characters")
    if name == "kind" and value not in (*KINDS, NOT_STATED):
        raise Refused(f"header field kind: one of {', '.join(KINDS)}")
    if name == "status" and value not in (*STATUSES, NOT_STATED):
        raise Refused(f"header field status: one of {', '.join(STATUSES)}")
    if name in ("reviewed", "review_by", "migrated") and value != NOT_STATED:
        try:
            valid = bool(re.fullmatch(r"\d{4}-\d{2}-\d{2}", value)) and bool(date.fromisoformat(value))
        except ValueError:
            valid = False
        if not valid:
            raise Refused(f"header field {name}: a date YYYY-MM-DD")


def _name_key(name: str) -> str:
    return " ".join(name.split()).casefold()


def property_fields(doc: dict[str, Any], mapping: dict[str, list[str]]) -> tuple[dict[str, str], dict[str, dict[str, Any]]]:
    """The header values document properties supply, and where each came from. Per field, the
    names of its list are tried in order and the first property the document holds with a value
    check_field accepts wins: a custom property (or a carried core one) by its name, any case and
    blanks collapsed; "core:NAME" from the core properties the extraction read. A value that
    check_field refuses is passed over and counted. Nothing is read from the body.

    The origin names the list position (1-based) and the kind (core or custom), never the
    property's name: a custom property's name is document text."""
    carried: dict[str, str] = {}
    for line in doc["lines"]:
        if line["where"] == "property" and line.get("name"):
            carried.setdefault(_name_key(line["name"]), " ".join(line["text"].split()))
    core = doc.get("core_properties") or {}
    values: dict[str, str] = {}
    origin: dict[str, dict[str, Any]] = {}
    for field, names in mapping.items():
        unusable = 0
        for position, name in enumerate(names, 1):
            is_core = name.startswith("core:")
            value = core.get(name[len("core:"):], "") if is_core else carried.get(_name_key(name), "")
            if not value:
                continue
            try:
                check_field(field, value)
            except Refused:
                unusable += 1
                continue
            values[field] = value
            origin[field] = {"position": position, "kind": "core" if is_core else "custom", "unusable": unusable}
            break
        else:
            origin[field] = {"position": None, "kind": None, "unusable": unusable}
    return values, origin


# ---- the roles file
def parse_roles(text: str, doc: dict[str, Any], name: str) -> dict[int, Role]:
    """Every line of the extraction gets exactly one valid role. Anything else is refused."""
    if doc.get("format") != LINES_FORMAT:
        raise Refused("lines file: not a docx-unify lines file of this version; extract the .docx again with this "
                      "version")
    lines = {line["n"]: line for line in doc["lines"]}
    roles: dict[int, Role] = {}
    for number, raw in enumerate(text.splitlines(), 1):
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        where = f"{name} line {number}"
        m = _ROLE_LINE.fullmatch(raw.rstrip())
        if m is None:
            raise Refused(f"{where}: not 'number key ROLE explicit|inferred rule | preview'")
        n, key, role, mark, rule = int(m.group(1)), m.group(2), m.group(3), m.group(4), m.group(5).strip()
        line = lines.get(n)
        if line is None:
            raise Refused(f"{where}: line {n} does not exist in the lines file")
        if key != line["key"]:
            raise Refused(f"{where}: key does not match line {n}; rerun propose with --keep")
        if role not in ROLES:
            raise Refused(f"{where}: role outside the closed list")
        if line["kind"] == "tbl" and role not in TABLE_ROLES:
            raise Refused(f"{where}: a paragraph role on table line {n}")
        if line["kind"] == "p" and role not in PARAGRAPH_ROLES:
            raise Refused(f"{where}: a table role on paragraph line {n}")
        if line["where"] in MARGINAL and role not in ("TEXT", "TITLE"):
            raise Refused(f"{where}: a {line['where']} line takes TEXT or TITLE only")
        if not rule or len(rule) > 80:
            raise Refused(f"{where}: the rule that gave the role is missing or longer than 80 characters")
        if n in roles:
            raise Refused(f"{where}: a second role for line {n}")
        roles[n] = (role, rule, mark == "explicit")
    if missing := sorted(set(lines) - set(roles)):
        raise Refused(f"{name}: no role for lines {', '.join(map(str, missing[:20]))}"
                      + (" ..." if len(missing) > 20 else ""))
    if len({_title_text(lines[n]) for n, r in roles.items() if r[0] == "TITLE"}) > 1:
        raise Refused(f"{name}: TITLE lines with different text; the document has one title")
    return roles


def keep_roles(old_text: str, doc: dict[str, Any],
               proposed: dict[int, Role]) -> tuple[dict[int, Role], int, int, list[int]]:
    """Carry corrected roles over to a new extraction by line key (an unchanged line keeps its
    key when lines around it move). Lines with identical text share a key base; their roles are
    carried only when the number of copies is unchanged and every copy had one role, so a
    correction can never move to another copy. Otherwise the run is refused, naming the lines.
    A roles file of the previous lines format is matched by the key that format gave
    (extract.earlier_key). Returns the roles, the number kept, the number whose line no longer
    exists, and the earlier roles file's line numbers among those whose role a person set (rule
    person, model or one a person typed): never dropped silently."""
    new_groups: dict[str, list[dict[str, Any]]] = {}
    earlier: dict[str, list[dict[str, Any]]] = {}
    for line in doc["lines"]:
        new_groups.setdefault(line["key"].split(".")[0], []).append(line)
        earlier.setdefault(earlier_key(line), []).append(line)
    old_groups: dict[str, list[tuple[str, Role]]] = {}
    for raw in old_text.splitlines():
        if raw.lstrip().startswith("#") or not raw.strip():
            continue
        m = _ROLE_LINE.fullmatch(raw.rstrip())
        if m is None:
            raise Refused("roles to keep: a line is not 'number key ROLE explicit|inferred rule | preview'")
        old_groups.setdefault(m.group(2).split(".")[0], []).append(
            (m.group(1), (m.group(3), m.group(5).strip(), m.group(4) == "explicit")))
    out = dict(proposed)
    kept = gone = 0
    person_gone: list[int] = []
    for base, olds in old_groups.items():
        news = new_groups.get(base) or earlier.get(base, [])
        if not news:
            gone += len(olds)
            person_gone += [int(n) for n, role in olds if role[2] and rule_code(role[1]) in ("person", "model", "other")]
            continue
        if len(olds) != len(news) or len({role for _, role in olds}) > 1:
            raise Refused(f"roles to keep: lines {', '.join(n for n, _ in olds[:10])} hold text that occurs "
                          "more than once and its copies changed in number or role; their roles cannot be "
                          "carried by key: run propose without --keep and set them again")
        role = olds[0][1]
        for line in news:
            fits = role[0] in (TABLE_ROLES if line["kind"] == "tbl" else PARAGRAPH_ROLES) and (
                line["where"] not in MARGINAL or role[0] in ("TEXT", "TITLE"))
            if not fits:
                raise Refused(f"roles to keep: line {olds[0][0]} has a role that does not fit it")
            out[line["n"]] = role
            kept += 1
    lines = {line["n"]: line for line in doc["lines"]}
    kept_titles = {_title_text(lines[n]) for n, r in out.items() if r[0] == "TITLE" and proposed.get(n) != r}
    for n, role in list(out.items()):  # a title a person chose wins over the rules' title
        if kept_titles and role[0] == "TITLE" and role == proposed.get(n) and _title_text(lines[n]) not in kept_titles:
            out[n] = ("TEXT", "the kept roles name another title", True)
    return out, kept, gone, sorted(person_gone)


# ---- render
def _clean(text: str) -> str:
    """One line: every character the reader ends a line at is a blank."""
    return text.translate(_LINE_ENDS_TO_BLANK)


def _title_text(line: dict[str, Any]) -> str:
    """The title as the title line writes it: one line, without the characters the reader removes
    (they are not the author's words: dropped and counted, never a reason to refuse), its blanks
    collapsed, as the reader's title and a citation show it."""
    return " ".join(reader_view(_clean(line["text"])).split())


def _images(images: list[str | None]) -> str:
    return "".join(" " + (f"{IMAGE_ALT} {_clean(a)}]" if a else IMAGE_NO_TEXT) for a in images)


def _escaped(text: str, indent: str = "") -> str:
    """One backslash where the line (indent, then text) starts, as the reader sees it, with a mark
    it reads as structure or a backslash it removes: before that character, after at most three
    spaces. The decision is made on the text without the characters the reader removes, so a removed
    character before a mark never hides it. _unescape is the exact inverse."""
    at = _start_mark(indent + text)
    if at is None:
        return text
    at -= len(indent)
    return text[:at] + "\\" + text[at:]


def title_of(doc: dict[str, Any], roles: dict[int, Role], doc_id: str) -> tuple[str, str]:
    """The H1 and where it came from."""
    line = next((x for x in doc["lines"] if roles[x["n"]][0] == "TITLE"), None)
    if line is None:
        return doc_id, "none"
    source = {"property": "core_property", "header": "header", "footer": "footer", "textbox": "textbox"}.get(
        line["where"], "title_style" if line["heading_level"] == 0 else "body_line")
    return _title_text(line), source


def render(doc: dict[str, Any], roles: dict[int, Role], doc_id: str, fields: dict[str, str]) -> str:
    """The unified document. The header block's classification fields are the given values or
    'not stated'; nothing is inferred into them."""
    title, _ = title_of(doc, roles, doc_id)
    f = {k: fields.get(k) or NOT_STATED for k in ("kind", "area", "audience", "owner", "status",
                                                  "reviewed", "review_by", "migrated", "version",
                                                  "english_title", "english_summary")}
    src = doc["source"]
    name = src["name"]
    check_field("source file name", name)  # the same rule as every other field value
    if ", sha256 " in name or ", migrated " in name:
        raise Refused("header field source file name: holds ', sha256 ' or ', migrated ', the Source field's own "
                      "separators; rename the .docx")
    out = [f"# {_heading_escaped(title)}",
           f"Document: {doc_id}   Kind: {f['kind']}   Area: {f['area']}",
           f"Audience: {f['audience']}   Owner: {f['owner']}   Status: {f['status']}",
           (f"Reviewed: {f['reviewed']}   Review by: {f['review_by']}   Source: {name}, "
            f"sha256 {src['sha256']}, migrated {f['migrated']}"),
           f"Version: {f['version']}",
           f"English title: {f['english_title']}",
           f"English summary: {f['english_summary']}"]
    for line in doc["lines"]:
        if line["where"] in ("property", "header", "footer") and roles[line["n"]][0] != "TITLE":
            if line["where"] == "property" and (not line["name"] or ": " in line["name"] or line["name"].endswith(":")
                                                or not line["name"].isprintable() or line["name"][:1].isspace()):
                raise Refused(f"line {line['n']}: a document property's name is empty, starts with a blank, holds a "
                              "colon before a blank or ends in one, or holds a character that is not printable, so "
                              "the header block cannot write it as a field; rename the property in Word")
            label = {"property": f"Property {line['name']}:", "header": "Header:",
                     "footer": "Footer:"}[line["where"]]
            out.append(f"{label} {_clean(line['text'])}")
    out.append("")
    body, _ = _body(doc, roles)
    return "\n".join(out + body).rstrip("\n") + "\n"


# Roles whose Markdown form is one line: a line end inside such a paragraph is written as one blank.
ONE_LINE_ROLES = ("TITLE", "SECTION", "PROC", "PRE_LABEL", "STEP_LABEL")
# Table roles whose rows are one line each: a cell's paragraphs and line breaks are joined by one blank.
WRAPPED_TABLE_ROLES = ("T_STEPS", "T_DATA")


def _lead(text: str) -> bool:
    """A line that starts, as the reader sees it, with blanks before its first visible character."""
    seen = reader_view(text)
    return seen[:1].isspace() and bool(seen.strip())


def _segments(text: str) -> list[str]:
    """A paragraph's or a cell's lines as the extraction holds them (one at least)."""
    return text.split("\n") if text else [""]


def _with_images(lines: list[str], images: list[str | None]) -> list[str]:
    """The image markers of a paragraph or cell, at the end of its last line."""
    marks = _images(images).strip()
    return [*lines[:-1], " ".join(x for x in (lines[-1], marks) if x)] if marks else lines


class _Writer:
    """The body as Markdown lines, and the changes its forms made, counted by closed reason.

    The ingest reader stores a line as written, but its chunker drops the blanks a paragraph (the
    lines between empty lines) starts with. A block whose first line starts with the author's blanks
    is therefore written directly under the block before it when that block is lines of text (the
    reader then keeps the indent: an in-stream JCL card typed as its own paragraph); any other line
    whose author's blanks start a paragraph is counted (`leading_blanks_dropped`)."""

    def __init__(self) -> None:
        self.out: list[str] = []
        self.changes: Counter[str] = Counter()
        self.open = False  # the block written last is lines of text a block may continue

    def block(self, rows: list[tuple[str, str | None]], *, attach: bool = False, open_after: bool = False) -> None:
        """rows: (the Markdown line, the author's text when nothing visible stands before it on the
        line, else None). An empty Markdown line inside a block is an empty line the author wrote."""
        if not rows:
            return
        first = rows[0][1]
        if attach and self.open and first is not None and _lead(first) and self.out and self.out[-1] == "":
            self.out.pop()
        for md, author in rows:
            starts = not self.out or self.out[-1] == ""
            if md and starts and author is not None and _lead(author):
                self.changes["leading_blanks_dropped"] += 1
            self.out.append(md)
        self.out.append("")
        self.open = open_after


def _body(doc: dict[str, Any], roles: dict[int, Role]) -> tuple[list[str], Counter[str]]:
    """The body's Markdown lines and the changes its forms made (counted, by closed reason). A
    paragraph is written one Markdown line per line its author wrote, in every kind that can hold
    lines; a kind that holds one line (a heading, a label, a data or steps table row) joins them
    with one blank, counted."""
    lines = doc["lines"]
    w = _Writer()
    has_sections = any(roles[x["n"]][0] == "SECTION" for x in lines)
    in_section, section_level = False, None
    for line in lines:
        role = roles[line["n"]][0]
        if role == "TITLE" or line["where"] in ("property", "header", "footer"):
            continue
        marks = "".join(f" [^{k}]" for k in line["notes"])
        if line["kind"] == "tbl":
            _table(line, role, w)
            if marks:
                w.block([(marks.strip(), None)])
            continue
        label = line["num_label"]
        lab = "-" if label == "" else (label or "")
        segs = _segments(line["text"])
        if role in ONE_LINE_ROLES:
            w.changes["line_ends_as_blank"] += line["text"].count("\n")
            joined = " ".join(segs)
            body = " ".join(x for x in (lab, joined, _images(line["images"]).strip()) if x)
            if role in ("SECTION", "PROC"):
                if not any(ch.isalnum() for ch in reader_view(body)):
                    raise Refused(f"line {line['n']}: a {role} line has no letter or digit, so ingest would read it as "
                                  "text with its marks; give it another role")
                if role == "SECTION":
                    head = "## "
                    in_section, section_level = True, _level(line)
                else:  # under the section before it, unless both are headings of the same level
                    level = _level(line)
                    nested = has_sections and in_section and (
                        level is None or section_level is None or level > section_level)
                    head = "### " if nested else "## "
                if not lab and _lead(joined):  # the reader's heading words start at the first visible one
                    w.changes["leading_blanks_dropped"] += 1
                w.block([(head + _heading_escaped(body), None)])
            else:
                w.block([(f"#### {body}", None)])
            continue
        texts = _with_images([" ".join(x for x in (lab, segs[0]) if x), *segs[1:]], line["images"])
        author = segs[0] if not lab else None
        rest = [(_escaped(t), t) for t in texts[1:]]
        if line["where"] in ("footnote", "endnote"):
            first = line is next(x for x in lines if x.get("note") == line["note"])
            opening = (f"[^{line['note']}]: {texts[0]}", None) if first else (_escaped(texts[0]), author)
            w.block([opening, *rest])
        else:
            sub = role == "SUB"  # a sub-step's first line is indented; the indent is the form's, not text
            rows = [(("   " + _escaped(texts[0], "   ")) if sub else _escaped(texts[0]), author), *rest]
            rows[-1] = (rows[-1][0] + marks, rows[-1][1])
            w.block(rows, attach=not sub, open_after=True)
    return w.out, w.changes


def _level(line: dict[str, Any]) -> int | None:
    """The author's heading level (style or outline), None when the heading was inferred."""
    if line["heading_level"] is not None:
        return int(line["heading_level"])
    return int(line["outline"]) + 1 if line["outline"] is not None else None


def _table(line: dict[str, Any], role: str, w: _Writer) -> None:
    cells = [[(c, line["cell_images"][r][i]) for i, c in enumerate(row)] for r, row in enumerate(line["rows"])]
    if role not in WRAPPED_TABLE_ROLES:  # unwrapped to text in reading order: one line per line of a cell
        for row in cells:
            for text, images in row:
                texts = _with_images(_segments(text), images)
                if any(texts):
                    w.block([(_escaped(t), t) for t in texts], attach=True, open_after=True)
        return
    rows = []
    for row in cells:
        written = []
        for text, images in row:
            w.changes["cell_lines_joined"] += text.count("\n")
            cell = " ".join(x for x in (" ".join(_segments(text)), _images(images).strip()) if x)
            written.append(cell.replace("|", "\\|"))
        rows.append("| " + " | ".join(written) + " |")
    if role == "T_STEPS":  # one row, one paragraph: the chunker never cuts inside a row
        for row_line in rows:
            w.block([(row_line, None)])
    else:
        w.block([(row_line, None) for row_line in rows])
    w.open = False


# ---- the word check
Seg = tuple[int, ...]  # the source line a word stands on, as render writes it

def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text)


def _chunks(text: str) -> list[str]:
    """The words of a text as written: whitespace-separated, punctuation kept, so a changed
    dataset name, member name or operand (SYS1.PARMLIB(IEASYS00), RC=0) is a changed word. A
    chunk with no letter or digit (a dash, a pipe, Markdown marks) is not compared."""
    return [c for c in text.split() if _WORDLIKE.search(c)]


def source_words(doc: dict[str, Any], roles: dict[int, Role]) -> list[tuple[str, int]]:
    """(word, line number) for every word the unified document must hold, in order: carried
    header lines first, then the body. List labels count as words of their line (the label
    check proves what they say)."""
    return [(w, n) for w, n, _, _ in _tagged_source_words(doc, roles)]


def _template_chunks(template: str) -> list[str]:
    """A level text's words as a printed label's words: a chunk holding a number always counts."""
    return [c for c in template.split() if _WORDLIKE.search(re.sub(r"%[1-9]", "1", c))]


def _line_words(text: str) -> list[str]:
    """The words of one written line: its chunks with a letter or digit; a line with none (a JCL
    end card '/*', a null card '//') is compared by all its chunks, so it is never lost or moved
    unseen."""
    return _chunks(text) or text.split()


def _tagged_source_words(doc: dict[str, Any], roles: dict[int, Role]) -> list[tuple[str, int, int | None, Seg]]:
    """source_words, each word tagged with the numbering record whose printed label it is part of,
    and with the line of the Markdown it must stand on (render's forms: every line of a lines kind
    and of an unwrapped cell is its own Markdown line; a one-line kind and a wrapped table row are
    one; the label stands on the first line, the image markers on the last)."""
    recs: dict[int, list[tuple[int, dict[str, Any]]]] = {}
    for i, rec in enumerate(doc.get("numbering", [])):
        if isinstance(rec.get("n"), int):
            recs.setdefault(rec["n"], []).append((i, rec))
    marginal: list[tuple[str, int, int | None, Seg]] = []
    body: list[tuple[str, int, int | None, Seg]] = []
    for line in doc["lines"]:
        n = line["n"]
        role = roles[n][0]
        if role == "TITLE":
            continue
        words: list[tuple[str, int, int | None, Seg]] = []
        if line["kind"] == "tbl":
            wrapped = role in WRAPPED_TABLE_ROLES
            for r, row in enumerate(line["rows"]):
                for c, text in enumerate(row):
                    here = [(i, rec) for i, rec in recs.get(n, []) if rec.get("cell") == [r, c]]
                    chunks = [(m.group(), m.start()) for m in re.finditer(r"\S+", text) if _WORDLIKE.search(m.group())]
                    tags: dict[int, int] = {}
                    for i, rec in here:  # the label's words: the template's count, from where it starts
                        first = next((k for k, (_, at) in enumerate(chunks) if at >= rec.get("at", -1)), len(chunks))
                        for k in range(first, min(first + len(_template_chunks(rec["template"] or "")), len(chunks))):
                            tags[k] = i
                    shown_alts = " ".join(a for a in line["cell_images"][r][c] if a)
                    alts = _chunks(shown_alts)
                    if wrapped:
                        words += [(w, n, tags.get(k), (n, r)) for k, (w, _) in enumerate(chunks)]
                        words += [(w, n, None, (n, r)) for w in alts]
                        continue
                    segs = _segments(text)
                    at_seg = [text.count("\n", 0, at) for _, at in chunks]
                    for s, seg in enumerate(segs):
                        written = " ".join((seg, shown_alts if s == len(segs) - 1 else ""))
                        if not _WORDLIKE.search(written):
                            words += [(w, n, None, (n, r, c, s)) for w in written.split()]
                            alts = [] if s == len(segs) - 1 else alts
                        words += [(w, n, tags.get(k), (n, r, c, s)) for k, (w, _) in enumerate(chunks) if at_seg[k] == s]
                    words += [(w, n, None, (n, r, c, len(segs) - 1)) for w in alts]
        elif line["where"] == "property":
            words = [(w, n, None, (n, 0)) for w in _chunks(f"{line['name']}: {line['text']}")]
        else:
            own = next((i for i, rec in recs.get(n, []) if "cell" not in rec), None)
            label = line["num_label"]
            segs = _segments(line["text"])
            one = role in ONE_LINE_ROLES or line["where"] in ("header", "footer")
            shown_alts = " ".join(a for a in line["images"] if a)
            alts = _chunks(shown_alts)
            for s, seg in enumerate(segs):
                key = (n, 0) if one else (n, s)
                last = s == len(segs) - 1
                lab = ("-" if label == "" else (label or "")) if s == 0 else ""
                written = " ".join((lab, seg, shown_alts if last else ""))
                if not one and not _WORDLIKE.search(written):
                    words += [(w, n, None, key) for w in written.split()]
                    alts = [] if last else alts
                    continue
                words += [(w, n, own, key) for w in _chunks(label or "")] if s == 0 else []
                words += [(w, n, None, key) for w in _chunks(seg)]
            words += [(w, n, None, (n, 0) if one else (n, len(segs) - 1)) for w in alts]
        (marginal if line["where"] in ("property", "header", "footer") else body).extend(words)
    return marginal + body


def _unescape(line: str) -> str:
    """Undo render's Markdown escapes exactly, as the ingest reader reads them: on a table row every
    escaped vertical bar; on a heading line of level 1 to 3 the backslash before its final run; on any
    other line the one backslash _escaped put before its first character."""
    at = _start_mark(line)
    if at is None:
        return line
    if line[at] == "|":
        return line.replace("\\|", "|")
    if line[at] == "\\":
        return line[:at] + line[at + 1:]
    level = re.match(r"#{1,3} ", line[at:])
    if level is not None:
        start = at + level.end()
        return line[:start] + _heading_unescaped(line[start:])
    return line


def document_words(markdown: str) -> tuple[str, list[tuple[str, int]], list[int], str | None]:
    """(H1 text, (word, Markdown line number) after the closed scaffolding is removed, header
    block lines out of form, sha256 named in the Source field)."""
    md = markdown.split("\n")
    problems: list[int] = []
    title = _heading_unescaped(md[0][2:]) if md and md[0].startswith("# ") else ""
    if not title:
        problems.append(1)
    words: list[tuple[str, int]] = []
    sha = None
    i = 1
    for pattern in _FIELD_LINES:
        m = pattern.fullmatch(md[i]) if i < len(md) else None
        if m is None:
            problems.append(i + 1)
        elif "sha" in pattern.groupindex:
            sha = m.group("sha")
        i += 1
    while i < len(md) and md[i]:
        m = _CARRIED.fullmatch(md[i])
        if m is None:
            problems.append(i + 1)
        else:
            words += [(w, i + 1) for w in _chunks(m.group("rest") or m.group("head"))]
        i += 1
    for number in range(i, len(md)):
        text = _unescape(md[number]).replace(IMAGE_NO_TEXT, " ")
        text = _NOTE_MARK.sub(" ", _ALT_MARK.sub(lambda m: f" {m.group(1)} ", text))
        structure = md[number].startswith("|") or re.match(r" {0,3}#{1,6}(?: |$)", md[number])
        words += [(w, number + 1) for w in (_chunks(text) if structure else _line_words(text))]
    return title, words, problems, sha


# ---- the label check: independent of the formatter that printed the labels
_ROMAN_RE = re.compile(r"M{0,3}(?:CM|CD|D?C{0,3})(?:XC|XL|L?X{0,3})(?:IX|IV|V?I{0,3})")
_ROMAN_VALUE = {"I": 1, "V": 5, "X": 10, "L": 50, "C": 100, "D": 500, "M": 1000}
# Hebrew letters with their numeral values (alef 1 .. tav 400), written out apart from the
# formatter's table.
_HEBREW_VALUE = dict(zip("אבגדהוזחטיכלמנסעפצקרשת",
                         (1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 20, 30, 40, 50, 60, 70, 80, 90, 100, 200, 300, 400),
                         strict=True))


def decode_number(piece: str, fmt: str) -> int | None:
    """The value a printed number stands for in a format, read back from the text."""
    if fmt == "decimal":
        return int(piece) if re.fullmatch(r"0|[1-9][0-9]*", piece) else None
    if fmt == "decimalZero":
        return int(piece) if re.fullmatch(r"0[1-9]|[1-9][0-9]+", piece) else None
    if fmt in ("lowerLetter", "upperLetter"):
        letters = "abcdefghijklmnopqrstuvwxyz"
        letters = letters if fmt == "lowerLetter" else letters.upper()
        if not piece or piece[0] not in letters or piece != piece[0] * len(piece):
            return None
        return letters.index(piece[0]) + 1 + 26 * (len(piece) - 1)
    if fmt == "hebrew1":
        # Hebrew numerals: the letters' values, largest first; 15 and 16 are tet-vav and tet-zayin
        if not piece or any(c not in _HEBREW_VALUE for c in piece) or piece in ("יה", "יו"):
            return None
        values = [_HEBREW_VALUE[c] for c in piece]
        if piece not in ("טו", "טז") and values != sorted(values, reverse=True):
            return None
        return sum(values)
    if fmt == "hebrew2":
        # U+200F, then one tav for every 22 taken away, then the letter of what is left (1 to 22)
        letters = "".join(_HEBREW_VALUE)
        body = piece[1:] if piece[:1] and ord(piece[0]) == 0x200F else None
        if not body or body[-1] not in letters or body[:-1] != "ת" * (len(body) - 1):
            return None
        return 22 * (len(body) - 1) + letters.index(body[-1]) + 1
    if fmt in ("lowerRoman", "upperRoman"):
        upper = piece.upper()
        if not piece or piece != (piece.lower() if fmt == "lowerRoman" else upper) or not _ROMAN_RE.fullmatch(upper):
            return None
        values = [_ROMAN_VALUE[c] for c in upper]
        return sum(-v if i + 1 < len(values) and v < values[i + 1] else v for i, v in enumerate(values))
    return None


def label_check(doc: dict[str, Any], printed: dict[int, list[str] | None]) -> dict[str, int]:
    """Every list label as the Markdown prints it, read back against its level text with a
    decoder that shares nothing with the formatter, gives the numbers the extraction counted.
    `printed` holds, per numbering record, the Markdown's words where the source has the label
    (None when they are not there: a word check failure). A label that does not read back is a
    mismatch. The numbers themselves are the extraction's count, which this check does not redo."""
    checked = mismatched = 0
    records = doc.get("numbering", [])
    for i, words in sorted(printed.items()):
        rec = records[i]
        checked += 1
        template = _template_chunks(rec["template"] or "")
        groups: list[str] | None = [] if words is not None and len(words) == len(template) else None
        for chunk, word in zip(template, words or [], strict=False):
            pieces = re.split(r"%([1-9])", chunk)
            pattern = "".join(re.escape(p) if j % 2 == 0 else "(.*?)" for j, p in enumerate(pieces))
            m = re.fullmatch(pattern, word)
            if m is None or groups is None:
                groups = None
                break
            groups += m.groups()
        ok = (groups is not None and len(groups) == len(rec["values"]) == len(rec["formats"])
              and all(decode_number(g, f) == v for g, f, v in zip(groups, rec["formats"], rec["values"], strict=True)))
        mismatched += not ok
    return {"checked": checked, "mismatched": mismatched}


def word_check(markdown: str, md_name: str, doc: dict[str, Any], roles: dict[int, Role]) -> dict[str, Any]:
    """Counts and line numbers only: missing words by source line, extra words by Markdown
    line. A moved word shows as one missing and one extra. The extraction's census and the
    label check are part of the result: an unbalanced census or a label that does not read back
    fails the check."""
    title, got, problems, sha = document_words(markdown)
    doc_id = md_name.removesuffix(".md")
    tagged = _tagged_source_words(doc, roles)
    want = [(w, n) for w, n, _, _ in tagged]
    if title != title_of(doc, roles, doc_id)[0]:
        problems.append(1)
    if not markdown.startswith(f"# {_heading_escaped(title)}\nDocument: {doc_id}   "):
        problems.append(2)
    if sha != doc["source"]["sha256"]:
        problems.append(4)
    missing: list[int] = []
    extra: list[int] = []
    a, b = [w for w, _ in want], [w for w, _ in got]
    shown: dict[int, int] = {}  # source word -> the Markdown word aligned with it
    for op, i1, i2, j1, j2 in SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
        if op == "equal":
            shown.update(zip(range(i1, i2), range(j1, j2), strict=True))
        if op in ("delete", "replace"):
            missing += [want[k][1] for k in range(i1, i2)]
        if op in ("insert", "replace"):
            extra += [got[k][1] for k in range(j1, j2)]
    # every word on the Markdown line its source line puts it on: the words of one line on one line,
    # each next line on a later one (a line removed, joined, split or moved is a wrong line)
    wrong: list[int] = []
    before: tuple[Seg, int] | None = None
    for k in sorted(shown):
        seg, at = tagged[k][3], got[shown[k]][1]
        if before is not None and (at != before[1] if seg == before[0] else at <= before[1]):
            wrong.append(want[k][1])
        before = (seg, at)
    printed: dict[int, list[str] | None] = {}
    for k, (_, _, rec, _) in enumerate(tagged):
        if rec is None:
            continue
        words = printed.setdefault(rec, [])
        if words is not None:
            printed[rec] = words + [b[shown[k]]] if k in shown else None
    census = doc["counts"]["census"]
    labels = label_check(doc, printed)
    passed = not (missing or extra or problems or wrong) and census["balanced"] and not labels["mismatched"]
    return {"file": md_name, "result": "pass" if passed else "fail",
            "source_words": len(a), "document_words": len(b), "missing": len(missing), "extra": len(extra),
            "lines_wrong": len(wrong), "missing_at_source_lines": sorted(set(missing))[:50],
            "extra_at_markdown_lines": sorted(set(extra))[:50], "lines_wrong_at_source_lines": sorted(set(wrong))[:50],
            "header_block_problems_at_markdown_lines": sorted(set(problems)),
            "census": "balanced" if census["balanced"] else "unbalanced",
            "census_unaccounted": census["unaccounted"], "census_counted_twice": census["counted_twice"],
            "labels_checked": labels["checked"], "labels_mismatched": labels["mismatched"]}


# ---- the structure report
def _trigrams(doc: dict[str, Any]) -> set[tuple[str, ...]]:
    words = [w.lower() for line in doc["lines"]
             for text in ([line["text"]] if line["kind"] == "p" else [c for r in line["rows"] for c in r])
             for w in _tokens(text)]
    return set(zip(words, words[1:], words[2:], strict=False))


def near_duplicates(doc: dict[str, Any], others: dict[str, dict[str, Any]], threshold: float) -> list[dict[str, Any]]:
    """Other extractions in the folder whose word 3-gram sets are similar (Jaccard)."""
    mine = _trigrams(doc)
    out = []
    for name, other in sorted(others.items()):
        if other["source"]["sha256"] == doc["source"]["sha256"]:
            continue
        theirs = _trigrams(other)
        similarity = len(mine & theirs) / max(1, len(mine | theirs))
        if similarity >= threshold:
            out.append({"lines_file": name, "similarity": round(similarity, 3)})
    return out


def report(doc: dict[str, Any], roles: dict[int, Role], doc_id: str, check: dict[str, Any],
           neighbours: list[dict[str, Any]], header_from: dict[str, dict[str, Any]] | None = None) -> dict[str, Any]:
    """Counts, rule names and line numbers only; never document text."""
    lines = doc["lines"]
    counts = doc["counts"]
    _, title_source = title_of(doc, roles, doc_id)
    title_line = next((x for x in lines if roles[x["n"]][0] == "TITLE"), None)
    changed_blanks: Counter[str] = Counter(counts["census"].get("changed_blanks", {}))
    if title_line is not None:
        one_line = _clean(title_line["text"])
        kept = reader_view(one_line)
        changed_blanks["line_ends_as_blank"] += title_line["text"].count("\n")
        changed_blanks["title_removed_characters"] += len(one_line) - len(kept)
        if _title_text(title_line) != kept:
            changed_blanks["title_blanks_collapsed"] = 1
    _, body_changes = _body(doc, roles)
    changed_blanks.update(body_changes)
    changed_blanks = Counter({k: v for k, v in changed_blanks.items() if v})
    heads = [roles[x["n"]] for x in lines if roles[x["n"]][0] in ("SECTION", "PROC")]
    inferred_heads = [x["n"] for x in lines if roles[x["n"]][0] in ("SECTION", "PROC") and not roles[x["n"]][2]]
    image_only = [x["n"] for x in lines if x["kind"] == "p" and x["images"] and not x["text"]]
    first_proc = next((x["n"] for x in lines if roles[x["n"]][0] == "PROC"), None)
    loose_steps = [x["n"] for x in lines if roles[x["n"]][0] in ("STEP", "T_STEPS")
                   and (first_proc is None or x["n"] < first_proc)]
    prop_title = next((x["n"] for x in lines if x["where"] == "property" and x.get("name") == "title"), None)
    pending = {k: v for k, v in counts["tracked_changes"].items() if k != "formatting"}
    reasons = {
        "inferred_headings": bool(inferred_heads),
        "title_not_from_an_author_signal": title_source in ("none", "body_line", "header", "footer", "textbox"),
        "title_property_not_used": prop_title is not None and roles[prop_title][0] != "TITLE",
        "image_only_lines": bool(image_only),
        "pending_tracked_changes": bool(pending),
        "steps_outside_a_procedure": bool(loose_steps),
        "near_duplicates": bool(neighbours),
        "unknown_elements": bool(counts["unknown_elements"]),
        "text_not_carried": bool(counts["census"]["flagged"]),
        "census_unbalanced": not counts["census"]["balanced"],
        "unrendered_numbering": bool(counts["unrendered_numbering"]),
        "empty_numbered_items": bool(counts["empty_numbered_items"]),
        "unterminated_fields": bool(counts["dropped"].get("unterminated_fields")),
        "word_check_failed": check["result"] != "pass",
        # a header block value written with blanks inside it other than the document holds them
        "header_block_value_changed": bool(changed_blanks.get("running_head_blanks_collapsed")
                                           or changed_blanks.get("property_blanks_collapsed")),
        # lines the author wrote apart, written as one line (a heading, a label, a data or steps table row)
        "lines_joined": bool(changed_blanks.get("line_ends_as_blank") or changed_blanks.get("cell_lines_joined")),
        # a line's indent the Markdown form cannot keep (the first line of a reader paragraph, a heading)
        "leading_blanks_dropped": bool(changed_blanks.get("leading_blanks_dropped")),
    }
    return {
        "document": doc_id, "source_sha256": doc["source"]["sha256"], "title_source": title_source,
        "headings": {"explicit": len(heads) - len(inferred_heads), "inferred": len(inferred_heads),
                     "inferred_at_lines": inferred_heads},
        "roles": dict(sorted(Counter(r[0] for r in roles.values()).items())),
        "rules": dict(sorted(Counter(f"{'explicit' if r[2] else 'inferred'}: {rule_code(r[1])}"
                                     for r in roles.values()).items())),
        "changed_blanks": dict(sorted(changed_blanks.items())),
        "images": counts["images"], "image_only_lines": image_only,
        "tracked_changes": counts["tracked_changes"], "comments": counts["dropped"].get("comments", 0),
        "dropped": counts["dropped"], "read": counts["read"],
        "unknown_elements": counts["unknown_elements"], "unrendered_numbering": counts["unrendered_numbering"],
        "empty_numbered_items": counts["empty_numbered_items"],
        "census": {k: counts["census"][k] for k in ("balanced", "text", "picture", "unaccounted", "counted_twice",
                                                    "flagged")},
        "right_to_left_lines": sum(1 for x in lines if x["kind"] == "p" and x["rtl"]),
        "steps_outside_a_procedure_at_lines": loose_steps,
        "near_duplicates": neighbours,
        "word_check": {k: check[k] for k in ("result", "source_words", "document_words", "missing", "extra",
                                             "lines_wrong", "labels_checked", "labels_mismatched")},
        "needs_person": any(reasons.values()),
        "needs_person_because": sorted(k for k, v in reasons.items() if v),
        # where each property-mapped header field came from (flag, property, settings or none),
        # with the property's list position and kind; never a name or a value
        "header_from": header_from or {},
    }
