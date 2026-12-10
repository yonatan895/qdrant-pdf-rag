"""Deterministic .docx extraction (zipfile + ElementTree): numbered lines with the author's
signals, and counts of everything read and everything dropped, by reason. No structure is
inferred here. The output is the lines.json seam every later step reads.

The census is the extraction's own invariant: every text element and every picture of every
XML part of the package (docProps/ and customXml/ aside) is either carried into the lines or
counted under one named reason, and the two sums equal the package's total. A difference is a
failed check that names element kinds and counts, never text. Reasons that mean "text the
reader saw but did not carry" (SmartArt, imported chunks, charts, math, an unknown element)
flag the document for a person.
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET
from xml.parsers import expat

from mainframe_rag.tools.credential_lines import secret_lines
from mainframe_rag.tools.docx_unify.numbering import (
    Numbering,
    format_number,  # noqa: F401  (re-exported: the formats the tool prints)
)

LINES_FORMAT = "docx-unify-lines/4"
# Input bounds. An XML part is parsed into memory (about 50 bytes of memory per byte of XML), so
# the bound is on XML bytes and elements, not on the file: pictures are never read.
MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_PARTS = 10_000
MAX_PART_BYTES = 16 * 1024 * 1024
MAX_XML_BYTES = 48 * 1024 * 1024
MAX_ELEMENTS = 1_000_000
MAX_DEPTH = 200

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
WP14 = "{http://schemas.microsoft.com/office/word/2010/wordprocessingDrawing}"
V = "{urn:schemas-microsoft-com:vml}"
O = "{urn:schemas-microsoft-com:office:office}"
PIC = "{http://schemas.openxmlformats.org/drawingml/2006/picture}"
A = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
C = "{http://schemas.openxmlformats.org/drawingml/2006/chart}"
M = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"
R = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}"
W14 = "{http://schemas.microsoft.com/office/word/2010/wordml}"
DC = "{http://purl.org/dc/elements/1.1/}"
CP = "{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}"
CUSTOM = "{http://schemas.openxmlformats.org/officeDocument/2006/custom-properties}"
CT = "{http://schemas.openxmlformats.org/package/2006/content-types}"
RELS = "{http://schemas.openxmlformats.org/package/2006/relationships}"
MAIN_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

# Where a line comes from. Marginal lines are carried in the unified header block (or, for
# notes, after the line that refers to them) and take only the TEXT or TITLE role.
MARGINAL = ("property", "header", "footer", "footnote", "endnote")
CORE_PROPERTIES = (DC + "title", DC + "subject", DC + "description", CP + "keywords", CP + "category")
AUTHOR_PROPERTIES = (DC + "creator", CP + "lastModifiedBy")
# Core properties never carried as lines, read only so the header mapping may name them
# (structure.py "header_properties", as "core:" and the local name): the lines file holds, under
# "core_properties" and apart from the lines and the census, the value of each one the settings'
# mapping names, and of no other (creator and lastModifiedBy are people's names).
MAPPABLE_CORE_PROPERTIES = (DC + "creator", CP + "lastModifiedBy", CP + "revision", CP + "version")

# ---- the census vocabulary (closed: these names, and nothing taken from the document, reach
# the lines file's counts and the report)
CARRIED = "carried"
EXPECTED_REASONS = (
    "deleted_text", "moved_from_text", "field_codes", "toc_cached_text", "fallback_copies",
    "hidden_text", "comments", "placeholder_text", "header_footer_pattern", "header_footer_repeats",
    "header_footer_images", "unreferenced_notes", "glossary_building_blocks", "smartart_drawing_copy",
    "smartart_definitions", "hidden_field_result", "form_field_default", "form_list_entries",
    "control_list_entries", "control_values", "numbering_definitions")
FLAGGED_REASONS = (
    "smartart_text", "imported_chunks", "chart_text", "math_text", "wordart_text",
    "unknown_element_text", "unknown_part_text", "unterminated_field_text", "field_shown_not_carried",
    "unknown_field_text")
# Elements whose character data is a number, a formula or field data, never document text.
NOT_TEXT = {WP + "posOffset", WP + "align", WP14 + "pctWidth", WP14 + "pctHeight", C + "f", C + "formatCode",
            W + "fldData"}

# ---- fields: what Word shows of a field depends on its kind, the first word of its instruction
# (ECMA-376 Part 1, 17.16.5, and the fields Word adds). The census reason of any text inside a field
# comes from this table; a kind not in it is counted and flagged.
RESULT, TOC, INSTRUCTION, FORM, COMPUTED, HIDDEN, UNKNOWN = (
    "result", "toc", "instruction", "form", "computed", "hidden", "unknown")
FIELD_KINDS: dict[str, str] = {
    # the cached result is shown, the instruction is not
    **dict.fromkeys((
        "ADDRESSBLOCK", "AUTHOR", "AUTOTEXT", "AUTOTEXTLIST", "BARCODE", "BIBLIOGRAPHY", "CITATION",
        "COMMENTS", "COMPARE", "CREATEDATE", "DATABASE", "DATE", "DDE", "DDEAUTO", "DISPLAYBARCODE",
        "DOCPROPERTY", "DOCVARIABLE", "EDITTIME", "EMBED", "FILENAME", "FILESIZE", "FILLIN", "GREETINGLINE",
        "HYPERLINK", "IF", "INCLUDEPICTURE", "INCLUDETEXT", "INDEX", "INFO", "KEYWORDS", "LASTSAVEDBY",
        "LINK", "MERGEBARCODE", "MERGEFIELD", "MERGEREC", "MERGESEQ", "NOTEREF", "NUMCHARS", "NUMPAGES",
        "NUMWORDS", "PAGE", "PAGEREF", "PRINTDATE", "QUOTE", "REF", "REVNUM", "SAVEDATE", "SECTION",
        "SECTIONPAGES", "SEQ", "SHAPE", "STYLEREF", "SUBJECT", "TEMPLATE", "TIME", "TITLE", "TOA",
        "USERADDRESS", "USERINITIALS", "USERNAME", "="), RESULT),
    # not among the field definitions of 17.16.5: Word shows its result (where reference managers keep
    # citations and bibliographies) and hides its instruction (the add-in's data)
    "ADDIN": RESULT,
    # a table of contents: its cached lines are counted, not carried
    "TOC": TOC,
    # field-argument-2 of the instruction is what Word shows (17.16.5.23, 17.16.5.34)
    "MACROBUTTON": INSTRUCTION, "GOTOBUTTON": INSTRUCTION,
    # legacy form fields: the shown value comes from the field's ffData (17.16.17)
    "FORMTEXT": FORM, "FORMDROPDOWN": FORM, "FORMCHECKBOX": FORM,
    # Word computes what it shows; the file need not hold it
    **dict.fromkeys(("AUTONUM", "AUTONUMLGL", "AUTONUMOUT", "BIDIOUTLINE", "EQ", "LISTNUM", "SYMBOL"), COMPUTED),
    # Word shows nothing
    # Word shows nothing ("Field Value: None", 17.16.5). DATA is not defined there, so it is a kind not in
    # the table: counted and flagged.
    **dict.fromkeys(("ADVANCE", "ASK", "NEXT", "NEXTIF", "PRINT", "PRIVATE", "RD", "SET", "SKIPIF", "TA", "TC",
                     "XE"), HIDDEN),
}
CHECK_BOX = {True: "[check box: checked]", False: "[check box: not checked]"}
PLAIN: dict[str, Any] = {"b": None, "sz": None, "caps": None, "u": False}


def field_kind(instruction: str) -> str:
    """The kind of a field: the leading letters of its instruction, or '=' for a formula."""
    m = re.match(r"\s*(=|[A-Za-z]+)", instruction)
    return m.group(1).upper() if m else ""


def field_class(instruction: str) -> str:
    return FIELD_KINDS.get(field_kind(instruction), UNKNOWN)


def button_text(instruction: str) -> str | None:
    """What a MACROBUTTON or GOTOBUTTON shows: field-argument-2, the instruction after the kind
    and the first argument, blanks collapsed. None when the tool cannot settle it (a quote or a
    backslash in the instruction)."""
    if '"' in instruction or "\\" in instruction:
        return None
    words = instruction.split()
    return " ".join(words[2:])
PICTURES = (PIC + "pic", V + "imagedata")
_PREFIXES = {
    W: "w", MC: "mc", WP: "wp", WP14: "wp14", V: "v", O: "o", PIC: "pic", A: "a", C: "c", M: "m", R: "r",
    "{http://schemas.microsoft.com/office/word/2010/wordml}": "w14",
    "{http://schemas.microsoft.com/office/word/2012/wordml}": "w15",
    "{http://schemas.microsoft.com/office/word/2010/wordprocessingShape}": "wps",
    "{http://schemas.microsoft.com/office/word/2010/wordprocessingGroup}": "wpg",
    "{http://schemas.openxmlformats.org/drawingml/2006/diagram}": "dgm",
    "{http://schemas.microsoft.com/office/drawing/2008/diagram}": "dsp",
}
# Parts reached by relationship from the main document that the reader does not walk: the
# reason their text and pictures are counted under. Anything else that holds text is
# unknown_part_text.
_PART_REASONS = {
    "comments": "comments", "glossaryDocument": "glossary_building_blocks",
    "diagramData": "smartart_text", "diagramDrawing": "smartart_drawing_copy",
    "diagramLayout": "smartart_definitions", "diagramQuickStyle": "smartart_definitions",
    "diagramColors": "smartart_definitions", "chart": "chart_text", "chartUserShapes": "chart_text",
    "numbering": "numbering_definitions",  # picture bullets; level texts are attributes
}
_IGNORED_BLOCK = {W + t for t in (
    "pPr", "sectPr", "tcPr", "tblPr", "tblGrid", "trPr", "tblPrEx", "proofErr", "bookmarkStart",
    "bookmarkEnd", "commentRangeStart", "commentRangeEnd", "permStart", "permEnd",
    "moveFromRangeStart", "moveFromRangeEnd", "moveToRangeStart", "moveToRangeEnd",
    "customXmlInsRangeStart", "customXmlInsRangeEnd", "customXmlDelRangeStart", "customXmlDelRangeEnd",
    "customXmlMoveFromRangeStart", "customXmlMoveFromRangeEnd", "customXmlMoveToRangeStart",
    "customXmlMoveToRangeEnd", "customXmlPr", "sdtPr", "sdtEndPr")}
_IGNORED_INLINE = _IGNORED_BLOCK | {W + "rPr"}
_IGNORED_RUN = {W + t for t in (
    "rPr", "lastRenderedPageBreak", "annotationRef", "footnoteRef", "endnoteRef",
    "softHyphen", "separator", "continuationSeparator", "pgNum", "dayShort", "monthShort",
    "yearShort", "dayLong", "monthLong", "yearLong")}
# Run content Word shows as a number or a date between two texts; the file holds no text for it.
_SHOWN_GLYPHS = {W + t for t in ("pgNum", "dayShort", "monthShort", "yearShort", "dayLong", "monthLong", "yearLong")}
# Where the reader meets something Word shows between two texts that the lines do not carry as text
# (a symbol, an inline picture, a note reference, an equation, a field the tool cannot place): one
# blank when it stands between two characters that are not blanks (letters, digits, punctuation,
# Hebrew points, a geresh), so two words are never joined; nothing next to a blank. XML 1.0 forbids U+0000 in a part, so it never comes from a document.
_SEP = "\x00"
_SEP_RE = re.compile(r"(?<=[^\s\x00])\x00+(?=[^\s\x00])")


def _in_line(el: ET.Element) -> bool:
    """A drawing, picture or object Word places in the line of text (a picture inline): not a
    floating one (an anchored drawing, a VML shape or text box positioned absolutely)."""
    if el.tag == W + "drawing":
        return el.find(WP + "inline") is not None
    if el.tag == W + "pict":
        return not any("position:absolute" in (x.get("style") or "").replace(" ", "") for x in el.iter())
    return True


def shown_name(name: str) -> str:
    """A file name for a message: every character that is not printable written as an escape, so a
    name never carries a control sequence to the terminal."""
    return "".join(ch if ch.isprintable() else (f"\\x{ord(ch):02x}" if ord(ch) < 0x100 else f"\\u{ord(ch):04x}")
                   for ch in name)


class Refused(Exception):
    """A refused input. The message names files, parts and line numbers, never document text."""


class _Bound(Exception):
    """A part over one of the parse bounds; becomes a Refused naming the part."""


def on(el: ET.Element | None) -> bool:
    """A toggle property (w:b, w:caps, w:vanish): present and not switched off."""
    return el is not None and el.get(W + "val", "true") not in ("0", "false", "off")


def mostly_upper(text: str) -> bool:
    """All capitals counts only in a cased script: a Hebrew line holding an upper-case
    identifier is not a capitals heading."""
    alpha = [c for c in text if c.isalpha()]
    cased = [c for c in alpha if c.upper() != c.lower()]
    return len(cased) >= 4 and len(cased) >= 0.8 * len(alpha) and all(c == c.upper() for c in cased)


def _int(el: ET.Element | None, default: int | None = None) -> int | None:
    if el is None:
        return default
    try:
        return int(el.get(W + "val", ""))
    except ValueError:
        return default


def kind_of(tag: str) -> str:
    """An element kind for a report: prefix:name for an element this reader names (a closed list),
    prefix:other for any other element of a known namespace, else 'other'. No name a document chose
    reaches a report."""
    ns, _, local = tag.rpartition("}")
    prefix = _PREFIXES.get(ns + "}") if ns else None
    if prefix is None:
        return "other"
    return f"{prefix}:{local}" if tag in _NAMED else f"{prefix}:other"


# Part names a message may carry: the ones Word itself writes (a closed pattern). Any other name is
# chosen by whoever built the package and is never printed.
_STANDARD_PART = re.compile(
    r"\[Content_Types\]\.xml|_rels/\.rels|word/_rels/[a-z]{1,20}\d{0,4}\.xml\.rels|word/(?:header|footer)\d{1,4}\.xml"
    r"|word/(?:document|styles|stylesWithEffects|numbering|footnotes|endnotes|comments|commentsExtended|settings"
    r"|fontTable|webSettings|people)\.xml|word/theme/theme\d{1,4}\.xml|docProps/(?:core|app|custom)\.xml")


def part_label(name: str) -> str:
    """A part for a message: 'part <name>' for a name Word writes, else a closed phrase."""
    return f"part {name}" if _STANDARD_PART.fullmatch(name) else "a part with a name of the package's own"


def _units(el: ET.Element) -> Iterator[tuple[ET.Element, str]]:
    """The census units under el (el included): text elements, pictures, and values Word may show
    that sit in attributes (a simple field's instruction, a form field's default text, list entries
    and check box, a content control's list items, date and check box)."""
    for x in el.iter():
        tag = x.tag
        if tag in PICTURES:
            yield x, "picture"
        elif tag in _VALUE_UNITS:
            yield from ((v, "value") for v in _VALUE_UNITS[tag](x))
        elif tag == W + "altChunk" or (x.tag == V + "textpath" and (x.get("string") or "").strip()) or isinstance(x.tag, str) and x.tag not in NOT_TEXT and x.text and x.text.strip():
            yield x, "text"


def _given(el: ET.Element | None, *attrs: str) -> bool:
    return el is not None and any((el.get(a) or "").strip() for a in attrs)


_VALUE_UNITS: dict[str, Callable[[ET.Element], list[ET.Element]]] = {
    W + "fldSimple": lambda x: [x] if _given(x, W + "instr") else [],
    W + "textInput": lambda x: [d for d in x.findall(W + "default") if _given(d, W + "val")],
    W + "ddList": lambda x: [e for e in x.findall(W + "listEntry") if _given(e, W + "val")],
    W + "checkBox": lambda x: [x],
    W + "dropDownList": lambda x: [i for i in x.findall(W + "listItem") if _given(i, W + "displayText", W + "value")],
    W + "comboBox": lambda x: [i for i in x.findall(W + "listItem") if _given(i, W + "displayText", W + "value")],
    W + "date": lambda x: [x] if _given(x, W + "fullDate") else [],
    W14 + "checkbox": lambda x: [x],
}
# Every element this reader handles or skips by name: the names a report may carry (kind_of).
_NAMED = frozenset({W + t for t in (
    "p", "r", "t", "tbl", "tr", "tc", "sdt", "sdtContent", "ins", "del", "moveTo", "moveFrom", "fldSimple", "fldChar",
    "instrText", "delInstrText", "delText", "hyperlink", "smartTag", "customXml", "dir", "bdo", "tab", "ptab", "br",
    "cr", "noBreakHyphen", "sym", "drawing", "pict", "object", "footnoteReference", "endnoteReference",
    "commentReference", "altChunk", "txbxContent", "body", "hdr", "ftr", "footnote", "endnote", "comment", "ffData",
    "listEntry", "default", "result", "checked", "listItem")}
    | {MC + "AlternateContent", MC + "Choice", MC + "Fallback", M + "oMath", M + "oMathPara", V + "textpath",
       V + "shape", W14 + "checkbox"}
    | _IGNORED_BLOCK | _IGNORED_RUN | NOT_TEXT | set(PICTURES) | set(_VALUE_UNITS))
# Line ends Word can hold inside a paragraph's text besides a line break: each is read as one.
_LINE_ENDS = "\r" + chr(0x85) + chr(0x2028) + chr(0x2029)
_LINE_END_RE = re.compile("[" + _LINE_ENDS + "]")


class Census:
    """Fate of every unit, by identity: carried, or one named reason. Assigning a second fate
    to a unit is a bookkeeping error and shows as unbalanced."""

    def __init__(self) -> None:
        self.fate: dict[int, str] = {}
        self.double: Counter[str] = Counter()
        self.images_dropped: Counter[str] = Counter()

    def mark(self, el: ET.Element, reason: str) -> None:
        for unit, kind in _units(el):
            self.set(unit, kind, reason)

    def set(self, unit: ET.Element, kind: str, reason: str) -> None:
        key = id(unit)
        if key in self.fate:
            if self.fate[key] != reason or reason == CARRIED:
                self.double[kind_of(unit.tag)] += 1
            return
        self.fate[key] = reason
        if kind == "picture" and reason != CARRIED:
            self.images_dropped[reason] += 1

    def result(self, parts: list[tuple[str, ET.Element]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        unaccounted: Counter[str] = Counter()
        for kind in ("text", "picture", "value"):
            total, carried = 0, 0
            counted: Counter[str] = Counter()
            for _, root in parts:
                for unit, k in _units(root):
                    if k != kind:
                        continue
                    total += 1
                    reason = self.fate.get(id(unit))
                    if reason is None:
                        unaccounted[f"{kind}: {kind_of(unit.tag)}"] += 1
                    elif reason == CARRIED:
                        carried += 1
                    else:
                        counted[reason] += 1
            out[kind] = {"total": total, "carried": carried, "counted": dict(sorted(counted.items()))}
        flagged: Counter[str] = Counter()
        for kind in ("text", "picture", "value"):
            for reason, n in out[kind]["counted"].items():
                if reason in FLAGGED_REASONS:
                    flagged[reason] += n
        balanced = not unaccounted and not self.double and all(
            v["total"] == v["carried"] + sum(v["counted"].values()) for v in (out["text"], out["picture"], out["value"]))
        out.update({"balanced": balanced, "unaccounted": dict(sorted(unaccounted.items())),
                    "counted_twice": dict(sorted(self.double.items())), "flagged": dict(sorted(flagged.items()))})
        return out


class _Acc:
    """What one paragraph's inline content collects."""

    def __init__(self, fields: list[_Field], pstyle: str | None, tstyle: str | None) -> None:
        self.runs: list[tuple[str, dict[str, Any], ET.Element | None]] = []
        self.images: list[str | None] = []
        self.pics: list[ET.Element] = []
        self.notes: list[tuple[str, str]] = []
        self.fields = fields  # complex fields may span paragraphs
        self.toc_seen = False  # a table of contents' cached text was met (and not carried)
        self.pstyle, self.tstyle = pstyle, tstyle


class _Field:
    """One open field. Units inside its instruction (its own instruction text, and anything of a
    field nested in that instruction) wait in `units` until its kind is known."""

    def __init__(self, ffdata: ET.Element | None = None, instruction: str = "") -> None:
        self.instr = instruction
        self.phase = "instr"
        self.cls = ""
        self.units: list[tuple[ET.Element, bool]] = []  # (unit holder, own instruction text)
        self.nested = False  # a field begins inside its instruction
        self.result_seen = False  # its result holds text or a picture
        self.ffdata = ffdata
        self.accs: list[_Acc] = []  # the paragraphs its marks and instruction are in
        self.open = True


def _parse(data: bytes, where: str, budget: dict[str, int]) -> ET.Element:
    """Parse one XML part within the bounds; a document type declaration or an entity is
    refused before any tree is built."""
    def doctype(*_: Any) -> None:
        raise Refused(f"{where} holds a document type declaration")

    depth = [0]

    def start(*_: Any) -> None:
        depth[0] += 1
        budget["elements"] += 1
        if depth[0] > MAX_DEPTH or budget["elements"] > MAX_ELEMENTS:
            raise _Bound(where)

    def end(*_: Any) -> None:
        depth[0] -= 1

    scan = expat.ParserCreate()
    scan.StartDoctypeDeclHandler = doctype
    scan.EntityDeclHandler = doctype
    scan.StartElementHandler = start
    scan.EndElementHandler = end
    try:
        scan.Parse(data, True)
        return ET.fromstring(data)
    except (expat.ExpatError, ET.ParseError) as exc:
        raise Refused(f"{where} is not well-formed XML") from exc


class Reader:
    def __init__(self, path: Path) -> None:
        self.name = path.name
        self.label = shown_name(path.name)  # the name as a message prints it
        raw = path.read_bytes()
        if raw[:8] == OLE_MAGIC:
            raise Refused(f"{self.label}: a .doc or an encrypted Word file, not a .docx package; "
                          "save it as .docx (Word document) first")
        if not zipfile.is_zipfile(path):
            raise Refused(f"{self.label}: not a .docx package")
        self.raw = raw
        self.zip = zipfile.ZipFile(path)
        if len(self.zip.infolist()) > MAX_PARTS:
            raise Refused(f"{self.label}: more than {MAX_PARTS} parts in the package")
        self.trees: dict[str, ET.Element | None] = {}
        self.budget = {"bytes": 0, "elements": 0}
        types = self._part("[Content_Types].xml")
        main = [o for o in (types.iter(CT + "Override") if types is not None else ())
                if o.get("PartName") == "/word/document.xml"]
        if not main or main[0].get("ContentType") != MAIN_TYPE:
            raise Refused(f"{self.label}: not a .docx package (no Word document part; a macro "
                          "document or a template is refused)")
        self.census = Census()
        self.dropped: Counter[str] = Counter()
        self.tracked: Counter[str] = Counter()
        self.read: Counter[str] = Counter()
        self.unknown: Counter[str] = Counter()
        self.images: Counter[str] = Counter()
        self.blanks: Counter[str] = Counter()  # blanks the lines do not carry as written, by closed reason
        self.core_values: dict[str, str] = {}  # the mapped MAPPABLE_CORE_PROPERTIES present, blanks collapsed
        self.core_wanted: frozenset[str] = frozenset()  # local names the header mapping names
        self.links = self._relationships("word/document.xml")
        self.styles, self.default_size, self.default_vanish = self._styles()
        self.numbering = Numbering(self._part(self._linked("numbering", "word/numbering.xml")), self.styles)
        self.notes = {"footnote": self._notes(self._linked("footnotes", "word/footnotes.xml"), "footnote"),
                      "endnote": self._notes(self._linked("endnotes", "word/endnotes.xml"), "endnote")}
        self.note_numbers: dict[tuple[str, str], int] = {}
        self.all_fields: list[_Field] = []
        self.orphans: set[int] = set()
        self.orphan_open = False

    # ---- package parts
    def _part(self, name: str | None) -> ET.Element | None:
        """A parsed part, parsed once (the census needs the same element objects)."""
        if name is None:
            return None
        if name in self.trees:
            return self.trees[name]
        try:
            info = self.zip.getinfo(name)
        except KeyError:
            self.trees[name] = None
            return None
        if info.file_size > MAX_PART_BYTES:
            raise Refused(f"{self.label}: {part_label(name)} is over the size cap ({MAX_PART_BYTES} bytes)")
        self.budget["bytes"] += info.file_size
        if self.budget["bytes"] > MAX_XML_BYTES:
            raise Refused(f"{self.label}: the XML parts are over the size cap ({MAX_XML_BYTES} bytes)")
        try:
            root = _parse(self.zip.read(name), f"{self.label}: {part_label(name)}", self.budget)
        except _Bound as exc:
            raise Refused(f"{self.label}: {part_label(name)} is nested deeper than {MAX_DEPTH} elements or the "
                          f"package holds more than {MAX_ELEMENTS} elements") from exc
        self.trees[name] = root
        return root

    def _relationships(self, source: str) -> list[tuple[str, str]]:
        """(relationship type's last word, target part name) of one part, in file order."""
        folder, base = posixpath.split(source)
        rels = self._part(posixpath.join(folder, "_rels", base + ".rels"))
        out = []
        for rel in rels.findall(RELS + "Relationship") if rels is not None else ():
            target = rel.get("Target") or ""
            if rel.get("TargetMode") == "External" or not target:
                continue
            path = posixpath.normpath(target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target))
            if path.startswith(("..", "/")):
                continue
            out.append(((rel.get("Type") or "").rsplit("/", 1)[-1], path))
        return out

    def _linked(self, kind: str, fallback: str) -> str:
        return next((t for k, t in self.links if k == kind), fallback)

    def _styles(self) -> tuple[dict[str, dict[str, Any]], int, bool]:
        root, default = self._part("word/styles.xml"), 22
        out: dict[str, dict[str, Any]] = {}
        if root is None:
            return out, default, False
        size = root.find(f"{W}docDefaults/{W}rPrDefault/{W}rPr/{W}sz")
        default = _int(size, 22) or 22
        default_vanish = on(root.find(f"{W}docDefaults/{W}rPrDefault/{W}rPr/{W}vanish"))
        for s in root.findall(W + "style"):
            ppr, rpr = s.find(W + "pPr"), s.find(W + "rPr")

            def get(parent: ET.Element | None, tag: str) -> ET.Element | None:
                return parent.find(W + tag) if parent is not None else None

            name, based = s.find(W + "name"), s.find(W + "basedOn")
            bold, caps, vanish = get(rpr, "b"), get(rpr, "caps"), get(rpr, "vanish")
            out[s.get(W + "styleId") or ""] = {
                "type": s.get(W + "type") or "paragraph",
                "name": name.get(W + "val", "") if name is not None else "",
                "based": based.get(W + "val") if based is not None else None,
                "outline": _int(get(ppr, "outlineLvl")),
                "num": _numpr(get(ppr, "numPr")),
                "bold": on(bold) if bold is not None else None,
                "sz": _int(get(rpr, "sz")),
                "caps": on(caps) if caps is not None else None,
                "vanish": on(vanish) if vanish is not None else None,
            }
        return out, default, default_vanish

    def style_get(self, sid: str | None, key: str) -> Any:
        """A style property through the basedOn chain."""
        seen: set[str] = set()
        while sid and sid in self.styles and sid not in seen:
            seen.add(sid)
            value = self.styles[sid][key]
            if value is not None:
                return value
            sid = self.styles[sid]["based"]
        return None

    def hidden(self, rpr: ET.Element | None, acc: _Acc) -> bool:
        """w:vanish is a toggle property (ECMA-376 Part 1, 17.7.3): direct formatting sets it
        absolutely; otherwise each style level (table, paragraph, character), resolved through
        its basedOn chain, that turns it on toggles the document default."""
        direct = rpr.find(W + "vanish") if rpr is not None else None
        if direct is not None:
            return on(direct)
        rstyle = rpr.find(W + "rStyle") if rpr is not None else None
        value = self.default_vanish
        for sid in (acc.tstyle, acc.pstyle, rstyle.get(W + "val") if rstyle is not None else None):
            if self.style_get(sid, "vanish"):
                value = not value
        return value

    def heading_level(self, sid: str | None) -> tuple[int | None, str | None]:
        """Level of a built-in heading in the basedOn chain, matched by the language-independent
        style name ('heading N', 'Title'), never the localized style id; and which link gave it."""
        seen: set[str] = set()
        first = sid
        while sid and sid in self.styles and sid not in seen:
            seen.add(sid)
            name = self.styles[sid]["name"].strip().lower()
            if m := re.fullmatch(r"heading (\d)", name):
                return int(m.group(1)), ("heading_style" if sid == first else "based_on_style")
            if name == "title":
                return 0, "title_style"
            sid = self.styles[sid]["based"]
        return None, None

    def _notes(self, name: str, kind: str) -> dict[str, ET.Element]:
        root = self._part(name)
        out = {}
        for note in root.findall(W + kind) if root is not None else ():
            if note.get(W + "type") in (None, "normal"):
                out[note.get(W + "id") or ""] = note
        return out

    def _unknown(self, el: ET.Element) -> None:
        """An element the reader does not know: counted by kind; its text and pictures are
        counted as not carried and flag the document."""
        self.unknown[kind_of(el.tag)] += 1
        self.census.mark(el, "unknown_element_text")

    # ---- inline content
    def inline(self, el: ET.Element, acc: _Acc, boxes: list[ET.Element]) -> None:
        for ch in el:
            tag = ch.tag
            if tag == W + "r":
                self.run(ch, acc, boxes)
            elif tag in (W + "ins", W + "moveTo"):
                self.tracked["insertions" if tag == W + "ins" else "moves"] += 1
                self.inline(ch, acc, boxes)
            elif tag == W + "del":
                self.tracked["deletions"] += 1
                self.dropped["deleted_runs"] += len(ch.findall(".//" + W + "r"))
                self.census.mark(ch, "deleted_text")
            elif tag == W + "moveFrom":
                self.dropped["moved_from_runs"] += len(ch.findall(".//" + W + "r"))
                self.census.mark(ch, "moved_from_text")
            elif tag == W + "fldSimple":
                self._simple_field(ch, acc, boxes)
            elif tag in (W + "hyperlink", W + "smartTag", W + "customXml", W + "dir", W + "bdo"):
                self.inline(ch, acc, boxes)
            elif tag == W + "sdt":
                if ch.find(f"{W}sdtPr/{W}showingPlcHdr") is not None:
                    acc.runs.append((_SEP, PLAIN, None))  # Word shows the prompt between the texts
                self.content_control(ch, lambda c: self.inline(c, acc, boxes))
            elif tag == MC + "AlternateContent":
                self.alternate(ch, lambda c: self.inline(c, acc, boxes))
            elif tag in (M + "oMath", M + "oMathPara"):
                self.read["math"] += 1
                self.census.mark(ch, "math_text")
                acc.runs.append((_SEP, PLAIN, None))
            elif tag not in _IGNORED_INLINE:
                self._unknown(ch)

    def control_values(self, sdt: ET.Element) -> None:
        """A content control's list items, date and check box state (in its properties) are
        counted: what it shows is its content."""
        props = sdt.find(W + "sdtPr")
        for unit, kind in _units(props) if props is not None else ():
            self.census.set(unit, kind, "control_list_entries" if unit.tag == W + "listItem" else "control_values")

    def content_control(self, sdt: ET.Element, descend: Callable[[ET.Element], None]) -> None:
        self.control_values(sdt)
        content = sdt.find(W + "sdtContent")
        if content is None:
            return
        if sdt.find(f"{W}sdtPr/{W}showingPlcHdr") is not None:
            self.dropped["placeholder_text"] += 1  # the control still shows its prompt
            self.census.mark(content, "placeholder_text")
            return
        descend(content)

    def alternate(self, el: ET.Element, descend: Callable[[ET.Element], None]) -> None:
        """mc:Choice is read; mc:Fallback is a copy of it for older readers, counted."""
        choice, fallback = el.find(MC + "Choice"), el.find(MC + "Fallback")
        if choice is not None:
            if fallback is not None:
                self.dropped["fallback_copies"] += 1
                self.census.mark(fallback, "fallback_copies")
            descend(choice)
        elif fallback is not None:
            descend(fallback)

    def run(self, r: ET.Element, acc: _Acc, boxes: list[ET.Element]) -> None:
        rpr = r.find(W + "rPr")

        def get(tag: str) -> ET.Element | None:
            return rpr.find(W + tag) if rpr is not None else None

        if self.hidden(rpr, acc):
            self.dropped["hidden_runs"] += 1
            if self._instruction_owner(acc) is None and any(
                    True for ch in r if ch.tag not in (W + "fldChar", W + "instrText", W + "delInstrText")
                    for _ in _units(ch)):
                for f in acc.fields:  # a hidden result is still a result: a text field shows no default
                    if f.cls == FORM and field_kind(f.instr) == "FORMTEXT":
                        f.result_seen = True
            for ch in r:  # a field's marks and instruction hold in hidden text too
                if ch.tag in (W + "fldChar", W + "instrText", W + "delInstrText"):
                    self._content(ch, acc, boxes, PLAIN)
                else:
                    self.census.mark(ch, "hidden_text")
            return
        under = get("u")
        fmt = {"b": on(get("b")) if get("b") is not None else None, "sz": _int(get("sz")),
               "caps": on(get("caps")) if get("caps") is not None else None,
               "u": under is not None and under.get(W + "val") != "none"}
        self._run_content(r, acc, boxes, fmt)

    def _run_content(self, el: ET.Element, acc: _Acc, boxes: list[ET.Element], fmt: dict[str, Any]) -> None:
        for ch in el:
            self._content(ch, acc, boxes, fmt)

    def _content(self, ch: ET.Element, acc: _Acc, boxes: list[ET.Element], fmt: dict[str, Any]) -> None:
        tag = ch.tag
        if tag == W + "fldChar":
            self._field_mark(ch, acc, fmt)
            return
        if tag in (W + "instrText", W + "delInstrText"):
            self.dropped["field_codes"] += 1
            owner = self._instruction_owner(acc)
            if tag == W + "delInstrText":
                self.census.mark(ch, "deleted_text")
            elif self.orphan_open or owner is None:
                # the instruction of a field that never ends (no field, ECMA-376 17.16.18), or
                # instruction text outside any field
                self.census.mark(ch, "unterminated_field_text")
            else:
                inner = acc.fields[-1]
                direct = inner is owner
                if inner.phase == "instr":
                    inner.instr += ch.text or ""
                    inner.accs.append(acc)
                owner.units.append((ch, direct))
            return
        if tag in _SHOWN_GLYPHS:
            acc.runs.append((_SEP, fmt, None))
            return
        if tag in _IGNORED_RUN:
            return
        fate = self._fate(acc, any(True for _ in _units(ch)))
        if isinstance(fate, _Field):
            fate.units.append((ch, False))
            return
        if fate is not None:
            self.census.mark(ch, fate)
            return
        if tag == W + "t":
            acc.runs.append((ch.text or "", fmt, ch))
        elif tag == W + "delText":
            self.census.mark(ch, "deleted_text")
        elif tag in (W + "tab", W + "ptab"):
            acc.runs.append(("\t", fmt, None))
        elif tag in (W + "br", W + "cr"):
            # every break ends the line: a text-wrapping break, a carriage return, and a page or column
            # break (Word starts a new page or column there, so the words on either side are apart)
            if ch.get(W + "type") in ("page", "column"):
                self.read["page_and_column_breaks"] += 1
            acc.runs.append(("\n", fmt, None))
        elif tag == W + "noBreakHyphen":
            acc.runs.append(("-", fmt, None))
        elif tag == W + "sym":
            self.dropped["symbol_characters"] += 1  # a font symbol, no Unicode text
            acc.runs.append((_SEP, fmt, None))
        elif tag in (W + "drawing", W + "pict", W + "object"):
            self.graphic(ch, acc, boxes)
            if _in_line(ch):  # a floating shape or text box stands beside the text, not between its words
                acc.runs.append((_SEP, fmt, None))
        elif tag == MC + "AlternateContent":
            self.alternate(ch, lambda c: self._run_content(c, acc, boxes, fmt))
        elif tag in (W + "footnoteReference", W + "endnoteReference"):
            kind = "footnote" if tag == W + "footnoteReference" else "endnote"
            acc.notes.append((kind, ch.get(W + "id") or ""))
            acc.runs.append((_SEP, fmt, None))
        elif tag == W + "commentReference":
            self.read["comment_references"] += 1
        else:
            self._unknown(ch)

    # ---- fields
    @staticmethod
    def _instruction_owner(acc: _Acc) -> _Field | None:
        """The outermost open field whose instruction is being read: whatever comes now is part
        of that instruction (a field nested in it included)."""
        return next((f for f in acc.fields if f.phase == "instr"), None)

    def _fate(self, acc: _Acc, shows: bool) -> _Field | str | None:
        """Where content met now goes: the field whose instruction holds it (decided when that
        field's kind is known), the reason it is counted, or None (carried). Inside a field's
        result, the outermost field decides first: a table of contents' lines, a field Word does not
        show, a kind not in the table, and the result of a field whose shown value is not its result."""
        owner = self._instruction_owner(acc)
        if owner is not None:
            return owner
        reason = None
        for f in acc.fields:
            if f.cls == TOC:
                acc.toc_seen = acc.toc_seen or shows
                return "toc_cached_text"
            if f.cls == HIDDEN:
                return "hidden_field_result"
            if f.cls == UNKNOWN:
                return "unknown_field_text"
            if f.cls == FORM and field_kind(f.instr) == "FORMTEXT":
                f.result_seen = f.result_seen or shows  # an empty result shows the default instead
            elif f.cls == INSTRUCTION or f.cls == FORM:
                f.result_seen = f.result_seen or shows
                reason = reason or "field_shown_not_carried"
        return reason

    def _field_mark(self, ch: ET.Element, acc: _Acc, fmt: dict[str, Any]) -> None:
        kind = ch.get(W + "fldCharType")
        if id(ch) in self.orphans:
            # a field that never ends is no field (ECMA-376 17.16.18): what follows is text; its
            # instruction and form data are counted as unterminated_field_text
            self.orphan_open = kind == "begin"
            self.dropped["unterminated_fields"] += self.orphan_open
            for ff in ch.findall(W + "ffData"):
                self.census.mark(ff, "unterminated_field_text")
            return
        self.orphan_open = False
        if kind == "begin":
            owner = self._instruction_owner(acc)
            field = _Field(ch.find(W + "ffData"))
            field.accs.append(acc)
            if owner is not None:  # a field inside another field's instruction belongs to it
                owner.nested = True
                if field.ffdata is not None:
                    owner.units.append((field.ffdata, False))
                field.ffdata = None
            acc.fields.append(field)
            self.all_fields.append(field)
        elif kind == "separate" and acc.fields:
            field = acc.fields[-1]
            if field.phase == "instr":
                field.phase, field.cls = "result", field_class(field.instr)
        elif kind == "end" and acc.fields:
            field = acc.fields.pop()
            field.open = False
            field.accs.append(acc)
            if field.phase == "instr":
                field.phase, field.cls = "result", field_class(field.instr)
            self._settle(field, acc, fmt)

    def _simple_field(self, el: ET.Element, acc: _Acc, boxes: list[ET.Element]) -> None:
        """w:fldSimple: the instruction is an attribute, the content is the result."""
        owner = self._instruction_owner(acc)
        if owner is not None:
            owner.nested = True
            owner.units.append((el, False))
            return
        field = _Field(instruction=el.get(W + "instr") or "")
        field.phase, field.cls = "result", field_class(field.instr)
        field.accs.append(acc)
        field.units.append((el, True))
        acc.fields.append(field)
        self.inline(el, acc, boxes)
        acc.fields.pop()
        field.open = False
        self._settle(field, acc, PLAIN)

    def _mark_instruction(self, field: _Field, reason: str) -> None:
        for unit, own in field.units:
            if own and unit.tag == W + "fldSimple":
                self.census.set(unit, "value", reason)  # its content is the result, fated on its own
            else:
                self.census.mark(unit, reason)

    def _mark_field_units(self, field: _Field, reason: str) -> None:
        self._mark_instruction(field, reason)
        if field.ffdata is not None:
            self.census.mark(field.ffdata, reason)

    def _settle(self, field: _Field, acc: _Acc, fmt: dict[str, Any]) -> None:
        """A field's instruction units get their fate once its kind is known, by the table."""
        outer = self._fate(acc, bool(field.units) or field.ffdata is not None)
        if isinstance(outer, _Field):
            return  # nested in an instruction: its units are the outer field's
        if outer is not None:
            self._mark_field_units(field, outer)
            return
        if field.cls == INSTRUCTION:
            shown = button_text(field.instr)
            placeable = (shown is not None and not field.nested and not field.result_seen
                         and all(a is acc for a in field.accs))
            if not placeable:
                self._mark_field_units(field, "field_shown_not_carried")
                acc.runs.append((_SEP, fmt, None))
            elif not shown:
                self._mark_field_units(field, "field_codes")
            else:
                own = [u for u, direct in field.units if direct]
                acc.runs.append((shown, fmt, own[0]))
                acc.runs += [("", fmt, u) for u in own[1:]]
                if field.ffdata is not None:
                    self.census.mark(field.ffdata, "field_codes")
        elif field.cls == FORM:
            self._mark_instruction(field, "field_codes")
            self._form(field, acc, fmt)
        elif field.cls == COMPUTED:
            self._mark_field_units(field, "field_shown_not_carried")
            acc.runs.append((_SEP, fmt, None))
        elif field.cls == UNKNOWN:
            self._mark_field_units(field, "unknown_field_text")
            acc.runs.append((_SEP, fmt, None))
        else:
            self._mark_field_units(field, "field_codes")

    def _form(self, field: _Field, acc: _Acc, fmt: dict[str, Any]) -> None:
        """A legacy form field's shown value (ECMA-376 17.16.17): a text field shows its result
        (carried as read), and its default when the result is empty (17.16.10); a drop-down list the
        entry its result (else default) index names; a check box its state, carried as a closed
        marker. Values not shown are counted."""
        ff, kind = field.ffdata, field_kind(field.instr)
        if ff is None:
            return
        fated: set[int] = set()
        if kind == "FORMDROPDOWN" and (dd := ff.find(W + "ddList")) is not None:
            entries = [e for e in dd.findall(W + "listEntry") if _given(e, W + "val")]
            index = _int(dd.find(W + "result"))
            index = _int(dd.find(W + "default"), 0) if index is None else index
            if entries and index is not None and 0 <= index < len(dd.findall(W + "listEntry")):
                chosen = dd.findall(W + "listEntry")[index]
                if _given(chosen, W + "val"):
                    acc.runs.append((chosen.get(W + "val") or "", fmt, chosen))
                    fated.add(id(chosen))
            else:
                for e in entries:
                    self.census.set(e, "value", "field_shown_not_carried")
                    fated.add(id(e))
        elif kind == "FORMTEXT" and not field.result_seen and (text_input := ff.find(W + "textInput")) is not None:
            default = text_input.find(W + "default")
            if default is not None and _given(default, W + "val"):
                acc.runs.append((default.get(W + "val") or "", fmt, default))
                fated.add(id(default))
        elif kind == "FORMCHECKBOX" and (box := ff.find(W + "checkBox")) is not None:
            checked = box.find(W + "checked")
            state = on(checked) if checked is not None else on(box.find(W + "default"))
            acc.runs.append((CHECK_BOX[state], fmt, box))
            fated.add(id(box))
        for unit, _ in _units(ff):
            if id(unit) not in fated:
                self.census.set(unit, "value", {W + "listEntry": "form_list_entries",
                                                W + "default": "form_field_default"}.get(unit.tag, "field_codes"))

    def graphic(self, el: ET.Element, acc: _Acc, boxes: list[ET.Element]) -> None:
        """Every text box (each box of a group, in XML order) and every picture of a drawing.
        A picture's alternative text is the drawing's when it holds one picture, else the
        picture's own."""
        pictures: list[ET.Element] = []

        def scan(node: ET.Element) -> None:
            for ch in node:
                if ch.tag == W + "txbxContent":
                    self.read["text_boxes"] += 1
                    boxes.append(ch)
                elif ch.tag == MC + "AlternateContent":
                    self.alternate(ch, scan)
                elif ch.tag in PICTURES:
                    pictures.append(ch)
                elif ch.tag == V + "textpath" and (ch.get("string") or "").strip():
                    self.read["wordart"] += 1
                    self.census.mark(ch, "wordart_text")
                elif ch.tag not in NOT_TEXT and ch.text and ch.text.strip():
                    self._unknown(ch)
                else:
                    scan(ch)

        scan(el)
        doc_alt = None
        for doc_pr in el.iter(WP + "docPr"):
            doc_alt = (doc_pr.get("descr") or doc_pr.get("title") or "").strip() or None
        if not pictures and el.tag == W + "object":
            acc.images.append(None)  # an embedded object with no preview picture
            return
        shape_alt: dict[int, str | None] = {}  # a VML picture's text is its innermost shape's
        if any(pic.tag == V + "imagedata" for pic in pictures):
            for shape in el.iter(V + "shape"):
                text = (shape.get("alt") or "").strip() or None
                for x in shape.iter(V + "imagedata"):
                    shape_alt[id(x)] = text
        for pic in pictures:
            if pic.tag == V + "imagedata":
                alt = shape_alt.get(id(pic))
            elif len(pictures) == 1 and doc_alt:
                alt = doc_alt
            else:
                c_nv = pic.find(f"{PIC}nvPicPr/{PIC}cNvPr")
                alt = ((c_nv.get("descr") or c_nv.get("title") or "").strip() or None) if c_nv is not None else None
            acc.images.append(alt)
            acc.pics.append(pic)

    # ---- block content
    def paragraph(self, p: ET.Element, ctx: dict[str, Any],
                  carry: tuple[_Acc, ET.Element] | None) -> tuple[list[dict[str, Any]], tuple[_Acc, ET.Element] | None]:
        """Lines for one paragraph. A paragraph whose mark is a pending deletion joins the next
        one (the accepted state): its content is returned as the carry."""
        ppr = p.find(W + "pPr")
        style_el = ppr.find(W + "pStyle") if ppr is not None else None
        sid = style_el.get(W + "val") if style_el is not None else None
        acc = _Acc(ctx.setdefault("fields", []), sid, ctx.get("tstyle"))
        boxes: list[ET.Element] = []
        self.inline(p, acc, boxes)
        if carry is not None:
            prev = carry[0]
            acc.runs[:0], acc.images[:0], acc.notes[:0], acc.pics[:0] = prev.runs, prev.images, prev.notes, prev.pics
        mark = ppr.find(W + "rPr") if ppr is not None else None
        if mark is not None and mark.find(W + "ins") is not None:
            self.tracked["inserted_paragraphs"] += 1
        if mark is not None and mark.find(W + "del") is not None:
            self.tracked["deleted_paragraph_marks"] += 1
            return self._boxes(boxes, ctx), (acc, p)
        return self._build(p, acc, boxes, ctx), None

    def _build(self, p: ET.Element, acc: _Acc, boxes: list[ET.Element], ctx: dict[str, Any]) -> list[dict[str, Any]]:
        ppr = p.find(W + "pPr")

        def get(tag: str) -> ET.Element | None:
            return ppr.find(W + tag) if ppr is not None else None

        sid = acc.pstyle
        # every line end Word can hold inside a paragraph is one line break; where Word shows something
        # between two words that is not carried as text, one blank keeps them apart (counted)
        text = _LINE_END_RE.sub("\n", "".join(t for t, _, _ in acc.runs))
        self.blanks["object_between_words_as_blank"] += len(_SEP_RE.findall(text))
        text = _SEP_RE.sub(" ", text).replace(_SEP, "")
        if ctx.get("where") in ("header", "footer"):
            # a running head keeps its tabs (a tab separates its fields); its blanks are collapsed, as the
            # header block writes it (its fields are read from the pieces: _segments)
            text = re.sub(r" ?\n ?", "\n", re.sub(r"[ \xa0]+", " ", text).strip())
        else:
            # each line keeps the blanks it starts with and those inside it (a JCL card keeps its columns
            # and its indent); blanks at the end of a line, and empty lines at either end of the
            # paragraph (a page break before a heading), are dropped: both counted, never silent
            lines = text.split("\n")
            kept = [re.sub(r"[ \t\xa0]+$", "", x) for x in lines]
            self.blanks["trailing_blanks_dropped"] += sum(a != b for a, b in zip(lines, kept, strict=True))
            first = next((i for i, x in enumerate(kept) if x), len(kept))
            last = max((i for i, x in enumerate(kept) if x), default=-1)
            joined = "\n".join(kept[first:last + 1])
            self.blanks["edge_line_breaks_dropped"] += text.count("\n") - joined.count("\n")
            text = joined
        lit = [(t, f) for t, f, _ in acc.runs if t.replace(_SEP, "").strip()]
        sbold, ssize, scaps = (self.style_get(sid, k) for k in ("bold", "sz", "caps"))

        def eff(f: dict[str, Any], key: str, style_value: Any) -> Any:
            return f[key] if f[key] is not None else style_value

        level, signal = self.heading_level(sid)
        outline = _int(get("outlineLvl"))
        if outline is None:
            outline = self.style_get(sid, "outline")
        if outline is not None and outline > 8:
            outline = None
        own = _numpr(get("numPr"))
        styled = self._style_numpr(sid)
        label = fmt = unrendered = None
        num_level = None
        record = None
        # a paragraph that held only a table of contents' cached text; words around a field mark
        # in the same paragraph are carried, so no paragraph is dropped whole for a mark
        toc = acc.toc_seen and not text and not acc.images
        if not toc:
            item = self.numbering.item(own, styled, sid, empty=not (text or acc.images))
            if item is not None:
                label, fmt, unrendered, num_level = item.label, item.fmt, item.unrendered, item.level
                record = item.record
        bidi = get("bidi")
        jc = get("jc")
        built: dict[str, Any] = {
            "kind": "p", "where": ctx.get("where", "body"), "text": text,
            "style": sid, "style_name": self.styles.get(sid or "", {}).get("name") if sid else None,
            "heading_level": level, "heading_signal": signal, "outline": outline,
            "num_label": label, "num_fmt": fmt, "num_level": num_level, "num_unrendered": unrendered,
            "num_from_style": (own is None or own[0] is None) and num_level is not None,
            "bold": bool(lit) and all(bool(eff(f, "b", sbold)) for _, f in lit),
            "size": max([eff(f, "sz", ssize) or self.default_size for _, f in lit], default=self.default_size),
            "caps": bool(lit) and (all(bool(eff(f, "caps", scaps)) for _, f in lit) or mostly_upper(text)),
            "underline": bool(lit) and all(f["u"] for _, f in lit),
            "center": jc is not None and jc.get(W + "val") == "center",
            "rtl": on(bidi) if bidi is not None else False,
            "images": acc.images, "notes": [],
            "_els": [e for _, _, e in acc.runs if e is not None], "_pics": acc.pics,
            "_pieces": [(t, e) for t, _, e in acc.runs], "_recs": [record] if record else [],
        }
        line: dict[str, Any] | None = built
        if toc:
            self.dropped["toc_cached_paragraphs"] += 1
            self._drop(built, "toc_cached_text")
            line = None
        elif not text and not acc.images:
            self.dropped["empty_paragraphs"] += 1
            line = None
        out = [line] if line else []
        out += self._note_lines(acc.notes, line, ctx)
        return out + self._boxes(boxes, ctx)

    def _lists_in_several_stories(self, body: ET.Element) -> set[str]:
        """The abstract numbering definitions whose paragraphs stand in more than one story: the
        main text, each header and footer part, the footnotes, the endnotes, the comments, and each
        text box. ECMA-376 17.9 does not say how one count runs across stories, so a label there is
        not proved (a conservative reading, awaiting a check in Word)."""
        found: dict[str, set[str]] = {}

        def walk(el: ET.Element, story: str) -> None:
            for ch in el:
                if ch.tag == MC + "AlternateContent":  # the copy the reader reads, as alternate() picks it
                    choice = ch.find(MC + "Choice")
                    walk(choice if choice is not None else ch, story)
                    continue
                if ch.tag == W + "txbxContent":
                    walk(ch, f"text box {id(ch)}")
                    continue
                if ch.tag == W + "p":
                    ppr = ch.find(W + "pPr")
                    own = _numpr(ppr.find(W + "numPr")) if ppr is not None else None
                    style = ppr.find(W + "pStyle") if ppr is not None else None
                    styled = self._style_numpr(style.get(W + "val") if style is not None else None)
                    nid = own[0] if own and own[0] is not None else (styled[0] if styled else None)
                    resolved = self.numbering.resolve(nid) if nid not in (None, "0") else None
                    if resolved is not None:
                        found.setdefault(resolved[0], set()).add(story)
                walk(ch, story)

        walk(body, "main text")
        for kind, target in self.links:
            if kind in ("header", "footer") and (root := self._part(target)) is not None:
                walk(root, f"{kind} {target}")
        for kind in ("footnotes", "endnotes", "comments"):
            if (root := self._part(self._linked(kind, f"word/{kind}.xml"))) is not None:
                walk(root, kind)
        return {aid for aid, stories in found.items() if len(stories) > 1}

    def _style_numpr(self, sid: str | None) -> tuple[str | None, int | None] | None:
        """The numbering a paragraph style gives, through its basedOn chain."""
        seen: set[str] = set()
        while sid and sid in self.styles and sid not in seen:
            seen.add(sid)
            num = self.styles[sid]["num"]
            if num is not None and num[0] is not None:
                return num  # type: ignore[no-any-return]
            sid = self.styles[sid]["based"]
        return None

    def _drop(self, line: dict[str, Any], reason: str) -> None:
        for el in line.get("_els", ()):
            self.census.set(el, "text", reason)
        for pic in line.get("_pics", ()):
            self.census.set(pic, "picture", reason)

    def _boxes(self, boxes: list[ET.Element], ctx: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for box in boxes:
            # a text box is a story of its own: fields of its anchor paragraph do not reach into it
            out += self.container(box, dict(ctx, where="textbox", tstyle=None, fields=[]))
        return out

    def _note_lines(self, refs: list[tuple[str, str]], owner: dict[str, Any] | None,
                    ctx: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for kind, nid in refs:
            self.read[kind + "_references"] += 1
            if (kind, nid) in self.note_numbers or nid not in self.notes[kind]:
                continue
            number = len(self.note_numbers) + 1
            self.note_numbers[(kind, nid)] = number
            if owner is not None:
                owner["notes"].append(number)
            body = self.container(self.notes[kind][nid], {"where": kind, "fields": []})
            for b in body:
                b["note"] = number
            out += body
        return out

    def container(self, el: ET.Element, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        carry: tuple[_Acc, ET.Element] | None = None
        for ch in el:
            if ch.tag == W + "p":
                lines, carry = self.paragraph(ch, ctx, carry)
                out.extend(lines)
                continue
            if ch.tag == W + "tbl":
                if carry is not None:  # a deleted paragraph mark before a table: its text stays
                    out.extend(self._build(carry[1], carry[0], [], ctx))
                    carry = None
                out.extend(self.table(ch, ctx))
            elif ch.tag == W + "sdt":
                self.content_control(ch, lambda c: out.extend(self.container(c, ctx)))
            elif ch.tag == MC + "AlternateContent":
                self.alternate(ch, lambda c: out.extend(self.container(c, ctx)))
            elif ch.tag in (W + "ins", W + "moveTo", W + "customXml"):
                out.extend(self.container(ch, ctx))
            elif ch.tag == W + "del":
                self.census.mark(ch, "deleted_text")
            elif ch.tag == W + "moveFrom":
                self.census.mark(ch, "moved_from_text")
            elif ch.tag == W + "altChunk":
                self.read["imported_chunks"] += 1
                self.census.mark(ch, "imported_chunks")
            elif ch.tag in (M + "oMathPara", M + "oMath"):
                self.read["math"] += 1
                self.census.mark(ch, "math_text")
            elif ch.tag not in _IGNORED_BLOCK:
                self._unknown(ch)
        if carry is not None:  # the story's last paragraph mark cannot join a next paragraph
            out.extend(self._build(carry[1], carry[0], [], ctx))
        return out

    def _rows(self, el: ET.Element) -> Iterator[ET.Element]:
        """Table rows, through content controls and custom XML around them."""
        yield from self._wrapped(el, W + "tr", self._rows)

    def _cells(self, el: ET.Element) -> Iterator[ET.Element]:
        yield from self._wrapped(el, W + "tc", self._cells)

    def _wrapped(self, el: ET.Element, tag: str,
                 again: Callable[[ET.Element], Iterator[ET.Element]]) -> Iterator[ET.Element]:
        for ch in el:
            if ch.tag == tag:
                yield ch
            elif ch.tag == W + "sdt":
                self.control_values(ch)
                content = ch.find(W + "sdtContent")
                if content is None:
                    continue
                if ch.find(f"{W}sdtPr/{W}showingPlcHdr") is not None:
                    self.dropped["placeholder_text"] += 1
                    self.census.mark(content, "placeholder_text")
                    continue
                yield from again(content)
            elif ch.tag == W + "customXml":
                yield from again(ch)
            elif ch.tag == MC + "AlternateContent":
                found: list[ET.Element] = []

                def collect(c: ET.Element, found: list[ET.Element] = found) -> None:
                    found.extend(again(c))

                self.alternate(ch, collect)
                yield from found
            elif ch.tag not in _IGNORED_BLOCK:
                self._unknown(ch)

    def table(self, tbl: ET.Element, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        rows: list[list[dict[str, Any]]] = []
        nested = merged = 0
        after: list[dict[str, Any]] = []
        notes: list[int] = []
        props = tbl.find(W + "tblPr")
        tstyle = props.find(W + "tblStyle") if props is not None else None
        cctx = dict(ctx, where="cell", tstyle=tstyle.get(W + "val") if tstyle is not None else None)
        els: list[ET.Element] = []
        pics: list[ET.Element] = []
        for tr in self._rows(tbl):
            trpr = tr.find(W + "trPr")
            if trpr is not None and trpr.find(W + "del") is not None:
                self.tracked["deleted_rows"] += 1
                self.dropped["deleted_rows"] += 1
                self.census.mark(tr, "deleted_text")
                continue
            if trpr is not None and trpr.find(W + "ins") is not None:
                self.tracked["inserted_rows"] += 1
            cells = []
            for tc in self._cells(tr):
                tcpr = tc.find(W + "tcPr")
                span = tcpr.find(W + "gridSpan") if tcpr is not None else None
                vmerge = tcpr.find(W + "vMerge") if tcpr is not None else None
                merged += span is not None or vmerge is not None
                inner = self.container(tc, cctx)
                nested += sum(1 for b in inner if b["kind"] == "tbl")
                own = [b for b in inner if b["where"] == "cell"]
                notes += [k for b in own for k in b["notes"]]
                after += [b for b in inner if b["where"] != "cell"]  # notes and text boxes
                cell = _cell(own)
                els += cell["_els"]
                pics += cell["_pics"]
                cells.append(cell)
            if cells:
                rows.append(cells)
        recs = []
        for r, row in enumerate(rows):
            for c, cell in enumerate(row):
                for rec in cell["_recs"]:
                    rec["cell"] = [r, c]
                    recs.append(rec)
        borders = props is not None and (props.find(W + "tblBorders") is not None
                                         or props.find(W + "tblStyle") is not None)
        line = {"kind": "tbl", "where": ctx.get("where", "body"), "rows": [[c["text"] for c in r] for r in rows],
                "cell_images": [[c["images"] for c in r] for r in rows],
                "ncols": max((len(r) for r in rows), default=0), "borders": borders,
                "merged": bool(merged), "nested": nested,
                "header_bold": bool(rows) and all(c["bold"] for c in rows[0] if c["text"]),
                "notes": notes, "images": [a for r in rows for c in r for a in c["images"]],
                "_els": els, "_pics": pics, "_cells": [[c["_pieces"] for c in r] for r in rows], "_recs": recs}
        return [line, *after]

    # ---- whole document
    def extract(self, chrome_patterns: Iterable[str], tracked_changes: str, allow_secret_like: bool,
                junk_titles: Iterable[str], core_properties: Iterable[str] = ()) -> dict[str, Any]:
        self.core_wanted = frozenset(core_properties)
        doc = self._part("word/document.xml")
        body = doc.find(W + "body") if doc is not None else None
        if body is None:
            raise Refused(f"{self.label}: not a .docx package (no document body)")
        for part in ("word/document.xml", self._linked("footnotes", "word/footnotes.xml"),
                      self._linked("endnotes", "word/endnotes.xml"),
                      *(t for k, t in self.links if k in ("header", "footer"))):
            self._find_orphans(self._part(part))
        self.numbering.shared = self._lists_in_several_stories(body)
        lines = self._properties() + self._margins(chrome_patterns)
        lines += self.container(body, {"where": "body"})
        self._close_fields()
        lines = self._drop_leftover_title(lines, {t.lower() for t in junk_titles})
        for kind, notes in self.notes.items():
            self.dropped["unreferenced_" + kind + "s"] += sum(
                1 for nid in notes if (kind, nid) not in self.note_numbers)
        self._unreferenced_notes()
        comments = self._part(self._linked("comments", "word/comments.xml"))
        self.dropped["comments"] += len(comments.findall(W + "comment")) if comments is not None else 0
        for tag in ("rPrChange", "pPrChange", "tblPrChange", "trPrChange", "tcPrChange", "sectPrChange"):
            self.tracked["formatting"] += sum(1 for _ in body.iter(W + tag))
        pending = sum(v for k, v in self.tracked.items() if k != "formatting")
        if pending and tracked_changes == "refuse":
            raise Refused(f"{self.label}: pending tracked changes (settings: tracked_changes refuse); "
                          "accept or reject them in Word first")
        for line in lines:
            for el in line["_els"]:
                self.census.set(el, "text", CARRIED)
            for pic in line["_pics"]:
                self.census.set(pic, "picture", CARRIED)
        census = self.census.result(self._census_parts())
        census["changed_blanks"] = {k: v for k, v in sorted(self.blanks.items()) if v}
        for n, line in enumerate(lines, 1):
            line["n"] = n
            for rec in line.get("_recs", ()):
                rec["n"] = n  # the line that prints this label
            for private in ("_els", "_pics", "_pieces", "_cells", "_recs"):
                line.pop(private, None)
        _assign_keys(lines)
        found = secret_lines([_searchable(line) for line in lines])
        if found and not allow_secret_like:
            places = [f"{self.label} line {n}" for n in found]
            raise Refused("possible literal credentials at " + ", ".join(places[:20])
                          + (" ..." if len(places) > 20 else "")
                          + "; remove them, or review and rerun with --allow-secret-like")
        for line in lines:
            self.read[{"p": "paragraphs", "tbl": "tables"}[line["kind"]]] += 1
            for alt in line["images"]:
                self.images["total"] += 1
                self.images["with_text" if alt else "without_text"] += 1
        for reason, n in self.census.images_dropped.items():
            self.images["not_carried: " + reason] += n
        return {
            "format": LINES_FORMAT,
            "source": {"name": self.name, "sha256": hashlib.sha256(self.raw).hexdigest(), "bytes": len(self.raw)},
            "counts": {"read": _plain(self.read), "dropped": _plain(self.dropped),
                       "tracked_changes": _plain(self.tracked), "images": _plain(self.images),
                       "unknown_elements": _plain(self.unknown),
                       "unrendered_numbering": _plain(self.numbering.unrendered),
                       "empty_numbered_items": self.numbering.empty_items,
                       "census": census},
            "numbering": self.numbering.records,
            "core_properties": dict(sorted(self.core_values.items())),
            "lines": lines,
        }

    def _find_orphans(self, root: ET.Element | None) -> None:
        """The begin and separate marks of complex fields in one story part that never end."""
        stack: list[list[ET.Element]] = []
        for mark in root.iter(W + "fldChar") if root is not None else ():
            kind = mark.get(W + "fldCharType")
            if kind == "begin":
                stack.append([mark])
            elif kind == "separate" and stack and len(stack[-1]) == 1:
                stack[-1].append(mark)
            elif kind == "end" and stack:
                stack.pop()
        self.orphans |= {id(mark) for entry in stack for mark in entry}

    def _close_fields(self) -> None:
        """A complex field with no end swallowed what followed its begin: counted, flagged."""
        for field in self.all_fields:
            if field.open:
                self.dropped["unterminated_fields"] += 1
                self._mark_field_units(field, "unterminated_field_text")

    def _unreferenced_notes(self) -> None:
        for kind in ("footnote", "endnote"):
            root = self._part(self._linked(kind + "s", f"word/{kind}s.xml"))
            for note in root.findall(W + kind) if root is not None else ():
                if (kind, note.get(W + "id") or "") not in self.note_numbers:
                    self.census.mark(note, "unreferenced_notes")

    def _census_parts(self) -> list[tuple[str, ET.Element]]:
        """Every XML part but properties and the custom XML data store, with the parts the
        reader does not walk counted whole under the reason of the relationship that reaches
        them (followed transitively), else unknown_part_text."""
        walked = {"word/document.xml", self._linked("footnotes", "word/footnotes.xml"),
                  self._linked("endnotes", "word/endnotes.xml"), *self.margin_parts}
        reasons: dict[str, str] = {}
        queue: list[tuple[str, str, str | None]] = [(k, t, None) for k, t in self.links]
        seen: set[str] = set()
        while queue:
            kind, target, inherited = queue.pop(0)
            if target in seen or target in walked:
                continue
            seen.add(target)
            reason = inherited or _PART_REASONS.get(kind)
            if reason is None:
                continue
            reasons[target] = reason
            queue += [(k, t, reason) for k, t in self._relationships(target)]
        chunks = {t for k, t in self.links if k == "aFChunk"}  # counted by their w:altChunk element
        parts = []
        for name in sorted(self.zip.namelist()):
            if (name.startswith(("docProps/", "customXml/")) or name.endswith(".rels") or name in chunks
                    or name == "[Content_Types].xml" or not name.endswith(".xml")):
                continue
            root = self._part(name)
            if root is None:
                continue
            parts.append((name, root))
            if name not in walked:
                self.census.mark(root, reasons.get(name, "unknown_part_text"))
        return parts

    def _drop_leftover_title(self, lines: list[dict[str, Any]], junk: set[str]) -> list[dict[str, Any]]:
        """A Title property left from a template ('Document1', a settings list) or one that
        occurs nowhere in a document with a running head or a Title-style line is not the
        document's title: it is dropped and counted, never carried."""
        prop = next((x for x in lines if x["where"] == "property" and x.get("name") == "title"), None)
        if prop is None:
            return lines
        title = prop["text"].lower()
        text = " ".join(x["text"] for x in lines if x["kind"] == "p" and x is not prop).lower()
        anchored = any(x["where"] == "header" or x.get("heading_level") == 0 for x in lines)
        if title in junk:
            self.dropped["title_property_leftover"] += 1
        elif anchored and title not in text:
            self.dropped["title_property_not_in_document"] += 1
        else:
            return lines
        return [x for x in lines if x is not prop]

    def _properties(self) -> list[dict[str, Any]]:
        out = []
        core = self._part("docProps/core.xml")
        if core is not None:
            for tag in CORE_PROPERTIES:
                el = core.find(tag)
                value = " ".join((el.text or "").split()) if el is not None else ""
                if el is not None and value != (el.text or "").strip():
                    self.blanks["property_blanks_collapsed"] += 1
                elif el is not None and value != (el.text or ""):
                    self.blanks["header_value_edge_blanks_dropped"] += 1
                if value:
                    out.append(_marginal("property", value, tag.rsplit("}", 1)[-1]))
            self.dropped["author_properties"] += sum(
                1 for tag in AUTHOR_PROPERTIES if (core.findtext(tag) or "").strip())
            for tag in MAPPABLE_CORE_PROPERTIES:
                name = tag.rsplit("}", 1)[-1]
                if name in self.core_wanted and (value := " ".join((core.findtext(tag) or "").split())):
                    self.core_values[name] = value
        custom = self._part("docProps/custom.xml")
        for prop in custom.findall(CUSTOM + "property") if custom is not None else ():
            # a value of several parts (a vector) has its parts joined by one blank, never run together
            raw = " ".join(t for t in prop.itertext() if t.strip())
            value = " ".join(raw.split())
            if value != raw.strip():
                self.blanks["property_blanks_collapsed"] += 1
            elif value != raw:
                self.blanks["header_value_edge_blanks_dropped"] += 1
            if value:
                out.append(_marginal("property", value, " ".join((prop.get("name") or "").split())))
        self.read["properties"] += len(out)
        return out

    def _margins(self, chrome_patterns: Iterable[str]) -> list[dict[str, Any]]:
        """Running heads, then running feet, each field of a line (split at tabs and breaks)
        once. A field that is a page number by pattern, or a repeat, is dropped and counted; a
        text element is carried when any field it is part of is carried."""
        patterns = [re.compile(p, re.IGNORECASE) for p in chrome_patterns]
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        given: set[int] = set()  # a text element split over two carried fields belongs to the first
        parts = sorted({(k, t) for k, t in self.links if k in ("header", "footer")},
                       key=lambda kt: (kt[0] != "header", kt[1]))
        self.margin_parts = [t for _, t in parts]
        for where, name in parts:
            root = self._part(name)
            if root is None:
                continue
            for block in self.container(root, {"where": where}):
                self.dropped[where + "_images"] += len(block["images"])
                for pic in block["_pics"]:
                    self.census.set(pic, "picture", "header_footer_images")
                units = [block["_pieces"]] if block["kind"] == "p" else [c for row in block["_cells"] for c in row]
                for pieces in units:
                    fates: dict[int, list[str]] = {}
                    for segment, elements in _segments(pieces, self.blanks):
                        if any(p.fullmatch(segment) for p in patterns):
                            self.dropped["header_footer_pattern"] += 1
                            fate = "header_footer_pattern"
                        elif (where, segment) in seen:
                            self.dropped["header_footer_repeats"] += 1
                            fate = "header_footer_repeats"
                        else:
                            seen.add((where, segment))
                            line = _marginal(where, segment, None)
                            line["_els"] = [e for e in elements if id(e) not in given]
                            given.update(id(e) for e in elements)
                            out.append(line)
                            self.read[where + "_lines"] += 1
                            fate = CARRIED
                        for el in elements:
                            fates.setdefault(id(el), []).append(fate)
                    for pieces_el in {id(e): e for _, e in pieces if e is not None}.values():
                        got = fates.get(id(pieces_el), [])
                        if got and CARRIED not in got:
                            self.census.set(pieces_el, "text", got[0])
        return out


def _segments(pieces: list[tuple[str, ET.Element | None]],
              blanks: Counter[str]) -> list[tuple[str, list[ET.Element]]]:
    """A running head's fields: split at tabs, at every line end and at the paragraphs of a cell,
    blanks collapsed (each field whose inner blanks changed counted, and each that lost blanks at
    either end counted apart); with the text elements each field holds."""
    out: list[tuple[str, list[ET.Element]]] = []
    text, els = "", list[ET.Element]()

    def flush() -> None:
        segment = " ".join(text.split())
        if segment != text.strip():
            blanks["running_head_blanks_collapsed"] += 1
        elif segment and segment != text:
            blanks["header_value_edge_blanks_dropped"] += 1
        if segment:
            out.append((segment, list({id(e): e for e in els}.values())))

    for piece, el in pieces:
        parts = re.split(r"[\t\n" + _LINE_ENDS + "]", piece.replace(_SEP, " "))
        for i, part in enumerate(parts):
            if i:
                flush()
                text, els = "", []
            text += part
            if el is not None and part.strip():
                els.append(el)
    flush()
    return out


def _numpr(el: ET.Element | None) -> tuple[str | None, int | None] | None:
    """(numId, ilvl) as written; either may be absent."""
    if el is None:
        return None
    nid = el.find(W + "numId")
    ilvl = _int(el.find(W + "ilvl"))
    if nid is None and ilvl is None:
        return None
    return (nid.get(W + "val", "0") if nid is not None else None), ilvl


def _cell(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """One table cell as text: its paragraphs with their list labels, one line each (a line break
    inside a paragraph is a line too), and each line of a nested table's cells, cell by cell in
    reading order, is a line too. Render decides by the table's role whether the
    lines are written as lines or joined (and counted). Images stay apart (render adds the markers)."""
    parts: list[str] = []
    images: list[str | None] = []
    bold: list[bool] = []
    labelled: list[tuple[int, dict[str, Any]]] = []  # (part, numbering record of its label)
    els: list[ET.Element] = []
    pics: list[ET.Element] = []
    pieces: list[tuple[str, ET.Element | None]] = []
    for b in blocks:
        els += b["_els"]
        pics += b["_pics"]
        if b["kind"] == "p":
            label = (b["num_label"] + " ") if b.get("num_label") else ""
            labelled += [(len(parts), rec) for rec in b.get("_recs", ())]
            parts.append(label + b["text"])
            pieces += [(label, None), *b["_pieces"], ("\n", None)]
            images += b["images"]
            if b["text"]:
                bold.append(b["bold"])
        else:  # a nested table: each line of each of its cells is a line of this cell
            parts.append("\n".join(c for row in b["rows"] for c in row if c))
            for r, row in enumerate(b["_cells"]):
                for c, cell in enumerate(row):
                    pieces += [("\n" if r or c else "", None), *cell]
            pieces.append(("\n", None))
            images += b["images"]
    text = "\n".join(x for x in parts if x)
    starts, at = [], 0
    for x in parts:
        starts.append(at)
        at += len(x) + 1 if x else 0
    recs = []
    for i, rec in labelled:  # where the label starts in the cell's text, for the label check
        rec["at"] = starts[i]
        recs.append(rec)
    return {"text": text, "images": images, "bold": bool(bold) and all(bold), "_els": els, "_pics": pics,
            "_pieces": pieces, "_recs": recs}


def _marginal(where: str, text: str, name: str | None) -> dict[str, Any]:
    return {"kind": "p", "where": where, "text": text, "name": name, "style": None, "style_name": None,
            "heading_level": None, "heading_signal": None, "outline": None, "num_label": None,
            "num_fmt": None, "num_level": None, "num_unrendered": None, "num_from_style": False,
            "bold": False, "size": 0, "caps": False, "underline": False, "center": False, "rtl": False,
            "images": [], "notes": [], "_els": [], "_pics": [], "_pieces": [(text, None)]}


def _plain(counter: Counter[str]) -> dict[str, int]:
    return {k: v for k, v in sorted(counter.items()) if v}


def line_content(line: dict[str, Any]) -> str:
    """What identifies a line for its key: kind, place and words, never its number or label. Every
    run of blanks and line ends reads as one blank, so a role a person set is carried across a
    change of blanks alone (a later edit, or a change of the tool's blank rules)."""
    def words(text: str) -> str:
        return " ".join(text.split())

    content = ([[words(c) for c in row] for row in line["rows"]] if line["kind"] == "tbl"
               else [line.get("name"), words(line["text"])])
    return json.dumps([line["kind"], line["where"], content, line["images"]], ensure_ascii=False)


def earlier_key(line: dict[str, Any]) -> str:
    """The key base the previous lines format (docx-unify-lines/3) gave this line, where its text
    then can be told from this one: a paragraph's blanks at its start and next to a line end
    dropped, a cell's lines and paragraphs joined by one blank. A line whose earlier text cannot be
    told (a page or column break, or something shown between two words: that format joined the
    words) has another key, and keep_roles names a person's role it could not carry."""
    def para(text: str) -> str:
        return re.sub(r"[ \t\xa0]*\n[ \t\xa0]*", "\n", text.strip())

    def cell(text: str) -> str:
        return re.sub(r"[ \t\xa0]*\n[ \t\xa0]*", " ", text.strip())

    if line["kind"] == "tbl":
        content: list[Any] = [[cell(c) for c in row] for row in line["rows"]]
    elif line["where"] in ("property", "header", "footer"):
        content = [line.get("name"), line["text"]]
    else:
        content = [line.get("name"), para(line["text"])]
    text = json.dumps([line["kind"], line["where"], content, line["images"]], ensure_ascii=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:12]


def _assign_keys(lines: list[dict[str, Any]]) -> None:
    """Content keys: an unchanged line keeps its key when lines around it move; the n-th copy of
    identical content gets a suffix (and a roles file is never carried by a suffixed key alone:
    see unified.keep_roles)."""
    seen: Counter[str] = Counter()
    for line in lines:
        digest = hashlib.sha256(line_content(line).encode("utf-8")).hexdigest()[:12]
        seen[digest] += 1
        line["key"] = digest if seen[digest] == 1 else f"{digest}.{seen[digest]}"


def _searchable(line: dict[str, Any]) -> str:
    parts = [line.get("name") or "", line["text"]] if line["kind"] == "p" else [c for r in line["rows"] for c in r]
    return " ".join(p for p in [*parts, *(a for a in line["images"] if a)] if p).replace("\n", " ")


def extract(path: Path, *, chrome_patterns: Iterable[str] = (), tracked_changes: str = "accept",
            allow_secret_like: bool = False, junk_titles: Iterable[str] = (),
            core_properties: Iterable[str] = ()) -> dict[str, Any]:
    """The lines.json document for one .docx (core_properties: the local names of the mappable core
    properties whose values it keeps). Raises Refused."""
    if path.suffix.lower() == ".doc":
        raise Refused(f"{shown_name(path.name)}: a .doc file, not a .docx package; save it as .docx (Word document) first")
    if not path.is_file() or path.is_symlink():
        raise Refused(f"{shown_name(path.name)}: not a regular file")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise Refused(f"{shown_name(path.name)}: over the size cap ({MAX_FILE_BYTES} bytes)")
    try:
        return Reader(path).extract(chrome_patterns, tracked_changes, allow_secret_like, junk_titles,
                                    core_properties)
    except RecursionError as exc:
        raise Refused(f"{shown_name(path.name)}: nested deeper than this reader follows") from exc
    except (zipfile.BadZipFile, KeyError, EOFError, ValueError, UnicodeDecodeError, NotImplementedError,
            OSError) as exc:
        raise Refused(f"{shown_name(path.name)}: not a .docx package (a damaged or unreadable part)") from exc
