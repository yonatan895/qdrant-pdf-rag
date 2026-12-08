"""Deterministic .docx extraction (zipfile + ElementTree): numbered lines with the author's
signals, and counts of everything read and everything dropped, by reason. No structure is
inferred here. The output is the lines.json seam every later step reads.
"""

from __future__ import annotations

import hashlib
import json
import re
import zipfile
from collections import Counter
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

from mainframe_rag.tools.credential_lines import secret_lines

LINES_FORMAT = "docx-unify-lines/1"
MAX_PART_BYTES = 64 * 1024 * 1024
MAX_FILE_BYTES = 256 * 1024 * 1024
MAX_PARTS = 10_000

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
WP = "{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}"
V = "{urn:schemas-microsoft-com:vml}"
PIC = "{http://schemas.openxmlformats.org/drawingml/2006/picture}"
DC = "{http://purl.org/dc/elements/1.1/}"
CP = "{http://schemas.openxmlformats.org/package/2006/metadata/core-properties}"
CUSTOM = "{http://schemas.openxmlformats.org/officeDocument/2006/custom-properties}"
CT = "{http://schemas.openxmlformats.org/package/2006/content-types}"
MAIN_TYPE = "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

# Where a line comes from. Marginal lines are carried in the unified header block (or, for
# notes, after the line that refers to them) and take only the TEXT or TITLE role.
MARGINAL = ("property", "header", "footer", "footnote", "endnote")
CORE_PROPERTIES = (DC + "title", DC + "subject", DC + "description", CP + "keywords", CP + "category")
AUTHOR_PROPERTIES = (DC + "creator", CP + "lastModifiedBy")
NUM_FORMATS = ("decimal", "lowerLetter", "upperLetter", "lowerRoman", "upperRoman", "hebrew1",
               "hebrew2", "decimalZero", "bullet", "none")
_HEB_UNITS, _HEB_TENS, _HEB_HUNDREDS = "אבגדהוזחט", "יכלמנסעפצ", "קרשת"
_IGNORED_INLINE = {W + t for t in (
    "pPr", "proofErr", "bookmarkStart", "bookmarkEnd", "commentRangeStart", "commentRangeEnd",
    "permStart", "permEnd", "moveFromRangeStart", "moveFromRangeEnd", "moveToRangeStart",
    "moveToRangeEnd")}
_IGNORED_RUN = {W + t for t in (
    "rPr", "lastRenderedPageBreak", "delText", "annotationRef", "footnoteRef", "endnoteRef",
    "softHyphen", "separator", "continuationSeparator")}


class Refused(Exception):
    """A refused input. The message names files, parts and line numbers, never document text."""


def on(el: ET.Element | None) -> bool:
    """A toggle property (w:b, w:caps, w:vanish): present and not switched off."""
    return el is not None and el.get(W + "val", "true") not in ("0", "false", "off")


def _roman(n: int) -> str:
    out = ""
    for value, sym in ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"),
                       (50, "l"), (40, "xl"), (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i")):
        while n >= value:
            out, n = out + sym, n - value
    return out


def format_number(n: int, fmt: str) -> str:
    """The number as Word prints it in a list label of this format."""
    if fmt in ("lowerLetter", "upperLetter"):
        s = chr(ord("a") + (n - 1) % 26) * ((n - 1) // 26 + 1)
        return s if fmt == "lowerLetter" else s.upper()
    if fmt in ("lowerRoman", "upperRoman"):
        return _roman(n) if fmt == "lowerRoman" else _roman(n).upper()
    if fmt in ("hebrew1", "hebrew2"):  # alphabetic numerals; 15 and 16 are written tet-vav, tet-zayin
        hundreds, rest = divmod(n, 100)
        out = _HEB_HUNDREDS[hundreds - 1] if 1 <= hundreds <= 4 else ""
        if rest in (15, 16):
            return out + ("טו" if rest == 15 else "טז")
        tens, units = divmod(rest, 10)
        return out + (_HEB_TENS[tens - 1] if tens else "") + (_HEB_UNITS[units - 1] if units else "")
    if fmt == "decimalZero":
        return f"{n:02d}"
    if fmt in ("bullet", "none"):
        return ""
    return str(n)  # decimal, and an unknown format (counted by the caller)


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


class _Acc:
    """What one paragraph's inline content collects."""

    def __init__(self, fields: list[dict[str, str]]) -> None:
        self.runs: list[tuple[str, dict[str, Any]]] = []
        self.images: list[str | None] = []
        self.notes: list[tuple[str, str]] = []
        self.fields = fields  # complex fields may span paragraphs
        self.toc_end = False


class Reader:
    def __init__(self, path: Path) -> None:
        self.name = path.name
        raw = path.read_bytes()
        if raw[:8] == OLE_MAGIC:
            raise Refused(f"{self.name}: a .doc or an encrypted Word file, not a .docx package; "
                          "save it as .docx (Word document) first")
        if not zipfile.is_zipfile(path):
            raise Refused(f"{self.name}: not a .docx package")
        self.raw = raw
        self.zip = zipfile.ZipFile(path)
        if len(self.zip.infolist()) > MAX_PARTS:
            raise Refused(f"{self.name}: more than {MAX_PARTS} parts in the package")
        types = self._part("[Content_Types].xml")
        main = [o for o in (types.iter(CT + "Override") if types is not None else ())
                if o.get("PartName") == "/word/document.xml"]
        if not main or main[0].get("ContentType") != MAIN_TYPE:
            raise Refused(f"{self.name}: not a .docx package (no Word document part; a macro "
                          "document or a template is refused)")
        self.dropped: Counter[str] = Counter()
        self.tracked: Counter[str] = Counter()
        self.read: Counter[str] = Counter()
        self.unknown: Counter[str] = Counter()
        self.unknown_formats: Counter[str] = Counter()
        self.images: Counter[str] = Counter()
        self.styles, self.default_size = self._styles()
        self.abstract, self.nums = self._numbering()
        self.counters: dict[str, dict[int, int]] = {}
        self.applied: set[str] = set()
        self.in_toc = False
        self.notes = {"footnote": self._notes("word/footnotes.xml", "footnote"),
                      "endnote": self._notes("word/endnotes.xml", "endnote")}
        self.note_numbers: dict[tuple[str, str], int] = {}

    # ---- package parts
    def _part(self, name: str) -> ET.Element | None:
        try:
            info = self.zip.getinfo(name)
        except KeyError:
            return None
        if info.file_size > MAX_PART_BYTES:
            raise Refused(f"{self.name}: part {name} is over the size cap ({MAX_PART_BYTES} bytes)")
        data = self.zip.read(name)
        if b"<!DOCTYPE" in data[:4096].upper():
            raise Refused(f"{self.name}: part {name} holds a document type declaration")
        try:
            return ET.fromstring(data)
        except ET.ParseError as exc:
            raise Refused(f"{self.name}: part {name} is not well-formed XML") from exc

    def _styles(self) -> tuple[dict[str, dict[str, Any]], int]:
        root, default = self._part("word/styles.xml"), 22
        out: dict[str, dict[str, Any]] = {}
        if root is None:
            return out, default
        size = root.find(f"{W}docDefaults/{W}rPrDefault/{W}rPr/{W}sz")
        default = _int(size, 22) or 22
        for s in root.findall(W + "style"):
            ppr, rpr = s.find(W + "pPr"), s.find(W + "rPr")

            def get(parent: ET.Element | None, tag: str) -> ET.Element | None:
                return parent.find(W + tag) if parent is not None else None

            name, based = s.find(W + "name"), s.find(W + "basedOn")
            bold, caps = get(rpr, "b"), get(rpr, "caps")
            out[s.get(W + "styleId") or ""] = {
                "name": name.get(W + "val", "") if name is not None else "",
                "based": based.get(W + "val") if based is not None else None,
                "outline": _int(get(ppr, "outlineLvl")),
                "num": self._numpr(get(ppr, "numPr")),
                "bold": on(bold) if bold is not None else None,
                "sz": _int(get(rpr, "sz")),
                "caps": on(caps) if caps is not None else None,
            }
        return out, default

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

    @staticmethod
    def _numpr(el: ET.Element | None) -> tuple[str, int] | None:
        if el is None:
            return None
        nid = el.find(W + "numId")
        if nid is None:
            return None
        return nid.get(W + "val", "0"), _int(el.find(W + "ilvl"), 0) or 0

    def _numbering(self) -> tuple[dict[str, dict[int, dict[str, Any]]], dict[str, dict[str, Any]]]:
        root = self._part("word/numbering.xml")
        abstract: dict[str, dict[int, dict[str, Any]]] = {}
        nums: dict[str, dict[str, Any]] = {}
        if root is None:
            return abstract, nums
        for a in root.findall(W + "abstractNum"):
            levels = {}
            for lvl in a.findall(W + "lvl"):

                def val(tag: str, default: str, lvl: ET.Element = lvl) -> str:
                    el = lvl.find(W + tag)
                    return el.get(W + "val", default) if el is not None else default

                start = val("start", "1")
                levels[int(lvl.get(W + "ilvl", "0"))] = {
                    "fmt": val("numFmt", "decimal"), "text": val("lvlText", ""),
                    "start": int(start) if start.lstrip("-").isdigit() else 1}
            abstract[a.get(W + "abstractNumId") or ""] = levels
        for n in root.findall(W + "num"):
            aid = n.find(W + "abstractNumId")
            overrides = {}
            for o in n.findall(W + "lvlOverride"):
                so = o.find(W + "startOverride")
                if so is not None and (override := _int(so)) is not None:
                    overrides[int(o.get(W + "ilvl", "0"))] = override
            nums[n.get(W + "numId") or ""] = {
                "aid": aid.get(W + "val") if aid is not None else None, "overrides": overrides}
        return abstract, nums

    def num_label(self, nid: str, ilvl: int) -> tuple[str | None, str | None]:
        """The label Word prints. Lists sharing one abstract definition continue each other
        unless the instance carries a start override, applied once, at first use."""
        num = self.nums.get(nid)
        if not num or num["aid"] not in self.abstract:
            return None, None
        levels = self.abstract[num["aid"]]
        lvl = levels.get(ilvl) or {"fmt": "decimal", "text": f"%{ilvl + 1}.", "start": 1}
        state = self.counters.setdefault(num["aid"], {})
        if nid not in self.applied:
            self.applied.add(nid)
            for k, v in num["overrides"].items():
                state[k] = v - 1
                for deeper in [d for d in state if d > k]:
                    del state[deeper]
        state[ilvl] = state.get(ilvl, lvl["start"] - 1) + 1
        for deeper in [d for d in state if d > ilvl]:
            del state[deeper]
        if lvl["fmt"] == "bullet":
            return "", "bullet"
        if lvl["fmt"] not in NUM_FORMATS:
            self.unknown_formats[lvl["fmt"]] += 1

        def rep(m: re.Match[str]) -> str:
            k = int(m.group(1)) - 1
            other = levels.get(k, {"fmt": "decimal", "start": 1})
            return format_number(state.get(k, other["start"]), other["fmt"])

        return re.sub(r"%(\d)", rep, lvl["text"]).strip(), lvl["fmt"]

    def _notes(self, name: str, kind: str) -> dict[str, ET.Element]:
        root = self._part(name)
        out = {}
        for note in root.findall(W + kind) if root is not None else ():
            if note.get(W + "type") in (None, "normal"):
                out[note.get(W + "id") or ""] = note
        return out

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
            elif tag == W + "moveFrom":
                self.dropped["moved_from_runs"] += len(ch.findall(".//" + W + "r"))
            elif tag in (W + "hyperlink", W + "smartTag", W + "fldSimple", W + "customXml",
                         W + "dir", W + "bdo"):
                self.inline(ch, acc, boxes)
            elif tag == W + "sdt":
                self.content_control(ch, lambda c: self.inline(c, acc, boxes))
            elif tag == MC + "AlternateContent":
                self.alternate(ch, lambda c: self.inline(c, acc, boxes))
            elif tag not in _IGNORED_INLINE:
                self.unknown[tag.rsplit("}", 1)[-1]] += 1

    def content_control(self, sdt: ET.Element, descend: Callable[[ET.Element], None]) -> None:
        content = sdt.find(W + "sdtContent")
        if content is None:
            return
        if sdt.find(f"{W}sdtPr/{W}showingPlcHdr") is not None:
            self.dropped["placeholder_text"] += 1  # the control still shows its prompt
            return
        descend(content)

    def alternate(self, el: ET.Element, descend: Callable[[ET.Element], None]) -> None:
        choice, fallback = el.find(MC + "Choice"), el.find(MC + "Fallback")
        if choice is not None:
            if fallback is not None:
                self.dropped["fallback_copies"] += 1
            descend(choice)
        elif fallback is not None:
            descend(fallback)

    def run(self, r: ET.Element, acc: _Acc, boxes: list[ET.Element]) -> None:
        rpr = r.find(W + "rPr")

        def get(tag: str) -> ET.Element | None:
            return rpr.find(W + tag) if rpr is not None else None

        if on(get("vanish")):
            self.dropped["hidden_runs"] += 1
            return
        under = get("u")
        fmt = {"b": on(get("b")) if get("b") is not None else None, "sz": _int(get("sz")),
               "caps": on(get("caps")) if get("caps") is not None else None,
               "u": under is not None and under.get(W + "val") != "none"}
        for ch in r:
            tag = ch.tag
            if tag == W + "fldChar":
                kind = ch.get(W + "fldCharType")
                if kind == "begin":
                    acc.fields.append({"instr": "", "phase": "instr"})
                elif kind == "separate" and acc.fields:
                    acc.fields[-1]["phase"] = "result"
                    if acc.fields[-1]["instr"].strip().upper().startswith("TOC"):
                        self.in_toc = True
                elif kind == "end" and acc.fields and acc.fields.pop()["instr"].strip().upper().startswith("TOC"):
                    self.in_toc, acc.toc_end = False, True
            elif tag == W + "instrText":
                self.dropped["field_codes"] += 1
                if acc.fields:
                    acc.fields[-1]["instr"] += ch.text or ""
            elif acc.fields and acc.fields[-1]["phase"] == "instr":
                continue
            elif tag == W + "t":
                acc.runs.append((ch.text or "", fmt))
            elif tag in (W + "tab", W + "ptab"):
                acc.runs.append(("\t", fmt))
            elif tag in (W + "br", W + "cr"):
                if ch.get(W + "type") in (None, "textWrapping"):
                    acc.runs.append(("\n", fmt))
            elif tag == W + "noBreakHyphen":
                acc.runs.append(("-", fmt))
            elif tag == W + "sym":
                self.dropped["symbol_characters"] += 1  # a font symbol, no Unicode text
            elif tag in (W + "drawing", W + "pict", W + "object"):
                self.graphic(ch, acc, boxes)
            elif tag == MC + "AlternateContent":
                self.alternate(ch, lambda c: self._graphics(c, acc, boxes))
            elif tag in (W + "footnoteReference", W + "endnoteReference"):
                kind = "footnote" if tag == W + "footnoteReference" else "endnote"
                acc.notes.append((kind, ch.get(W + "id") or ""))
            elif tag == W + "commentReference":
                self.read["comment_references"] += 1
            elif tag not in _IGNORED_RUN:
                self.unknown[tag.rsplit("}", 1)[-1]] += 1

    def _graphics(self, el: ET.Element, acc: _Acc, boxes: list[ET.Element]) -> None:
        for child in el:
            self.graphic(child, acc, boxes)

    def graphic(self, el: ET.Element, acc: _Acc, boxes: list[ET.Element]) -> None:
        found = list(el.iter(W + "txbxContent"))
        if found:
            self.read["text_boxes"] += 1
            boxes.append(found[0])  # one copy: Choice and Fallback are resolved by alternate()
            return
        is_picture = any(True for _ in el.iter(PIC + "pic")) or any(True for _ in el.iter(V + "imagedata"))
        if not is_picture and el.tag != W + "object":
            return
        alt = None
        for doc_pr in el.iter(WP + "docPr"):
            alt = (doc_pr.get("descr") or doc_pr.get("title") or "").strip() or None
        if alt is None:
            for shape in el.iter(V + "shape"):
                alt = (shape.get("alt") or "").strip() or alt
        acc.images.append(alt)

    # ---- block content
    def paragraph(self, p: ET.Element, ctx: dict[str, Any], carry: _Acc | None) -> tuple[list[dict[str, Any]], _Acc | None]:
        """Lines for one paragraph. A paragraph whose mark is a pending deletion joins the next
        one (the accepted state): its content is returned as the carry."""
        ppr = p.find(W + "pPr")

        def get(tag: str) -> ET.Element | None:
            return ppr.find(W + tag) if ppr is not None else None

        style_el = get("pStyle")
        sid = style_el.get(W + "val") if style_el is not None else None
        acc = _Acc(ctx.setdefault("fields", []))
        boxes: list[ET.Element] = []
        was_toc = self.in_toc
        self.inline(p, acc, boxes)
        if carry is not None:
            acc.runs[:0], acc.images[:0], acc.notes[:0] = carry.runs, carry.images, carry.notes
        mark = ppr.find(W + "rPr") if ppr is not None else None
        if mark is not None and mark.find(W + "ins") is not None:
            self.tracked["inserted_paragraphs"] += 1
        if mark is not None and mark.find(W + "del") is not None:
            self.tracked["deleted_paragraph_marks"] += 1
            return self._boxes(boxes, ctx), acc
        text = "".join(t for t, _ in acc.runs)
        # header and footer lines keep their tabs: a tab separates the fields of a running head
        blanks = r"[ \xa0]+" if ctx.get("where") in ("header", "footer") else r"[ \t\xa0]+"
        text = re.sub(blanks, " ", text).strip()
        text = re.sub(r" ?\n ?", "\n", text)
        lit = [(t, f) for t, f in acc.runs if t.strip()]
        sbold, ssize, scaps = (self.style_get(sid, k) for k in ("bold", "sz", "caps"))

        def eff(f: dict[str, Any], key: str, style_value: Any) -> Any:
            return f[key] if f[key] is not None else style_value

        level, signal = self.heading_level(sid)
        outline = _int(get("outlineLvl"))
        if outline is None:
            outline = self.style_get(sid, "outline")
        if outline is not None and outline > 8:
            outline = None
        numpr = self._numpr(get("numPr")) or self.style_get(sid, "num")
        label = fmt = None
        if numpr and numpr[0] != "0" and (text or acc.images):
            label, fmt = self.num_label(numpr[0], numpr[1])
        bidi = get("bidi")
        jc = get("jc")
        line: dict[str, Any] | None = {
            "kind": "p", "where": ctx.get("where", "body"), "text": text,
            "style": sid, "style_name": self.styles.get(sid or "", {}).get("name") if sid else None,
            "heading_level": level, "heading_signal": signal, "outline": outline,
            "num_label": label, "num_fmt": fmt, "num_level": numpr[1] if label is not None and numpr else None,
            "num_from_style": get("numPr") is None and numpr is not None,
            "bold": bool(lit) and all(bool(eff(f, "b", sbold)) for _, f in lit),
            "size": max([eff(f, "sz", ssize) or self.default_size for _, f in lit], default=self.default_size),
            "caps": bool(lit) and (all(bool(eff(f, "caps", scaps)) for _, f in lit) or mostly_upper(text)),
            "underline": bool(lit) and all(f["u"] for _, f in lit),
            "center": jc is not None and jc.get(W + "val") == "center",
            "rtl": on(bidi) if bidi is not None else False,
            "images": acc.images, "notes": [],
        }
        if was_toc or self.in_toc or acc.toc_end:
            self.dropped["toc_cached_paragraphs"] += 1
            line = None
        elif not text and not acc.images:
            self.dropped["empty_paragraphs"] += 1
            line = None
        out = [line] if line else []
        out += self._note_lines(acc.notes, line, ctx)
        return out + self._boxes(boxes, ctx), None

    def _boxes(self, boxes: list[ET.Element], ctx: dict[str, Any]) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for box in boxes:
            out += self.container(box, dict(ctx, where="textbox"))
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
        carry: _Acc | None = None
        for ch in el:
            if ch.tag == W + "p":
                lines, carry = self.paragraph(ch, ctx, carry)
                out.extend(lines)
            elif ch.tag == W + "tbl":
                out.extend(self.table(ch, ctx))
            elif ch.tag == W + "sdt":
                self.content_control(ch, lambda c: out.extend(self.container(c, ctx)))
            elif ch.tag == MC + "AlternateContent":
                self.alternate(ch, lambda c: out.extend(self.container(c, ctx)))
            elif ch.tag in (W + "ins", W + "moveTo", W + "customXml"):
                out.extend(self.container(ch, ctx))
        return out

    def table(self, tbl: ET.Element, ctx: dict[str, Any]) -> list[dict[str, Any]]:
        rows: list[list[dict[str, Any]]] = []
        nested = merged = 0
        after: list[dict[str, Any]] = []
        notes: list[int] = []
        for tr in tbl.findall(W + "tr"):
            trpr = tr.find(W + "trPr")
            if trpr is not None and trpr.find(W + "del") is not None:
                self.tracked["deleted_rows"] += 1
                self.dropped["deleted_rows"] += 1
                continue
            if trpr is not None and trpr.find(W + "ins") is not None:
                self.tracked["inserted_rows"] += 1
            cells = []
            for tc in tr.findall(W + "tc"):
                tcpr = tc.find(W + "tcPr")
                span = tcpr.find(W + "gridSpan") if tcpr is not None else None
                vmerge = tcpr.find(W + "vMerge") if tcpr is not None else None
                merged += span is not None or vmerge is not None
                inner = self.container(tc, dict(ctx, where="cell"))
                nested += sum(1 for b in inner if b["kind"] == "tbl")
                own = [b for b in inner if b["where"] == "cell"]
                notes += [k for b in own for k in b["notes"]]
                after += [b for b in inner if b["where"] != "cell"]  # notes and text boxes
                cells.append(_cell(own))
            if cells:
                rows.append(cells)
        props = tbl.find(W + "tblPr")
        borders = props is not None and (props.find(W + "tblBorders") is not None
                                         or props.find(W + "tblStyle") is not None)
        line = {"kind": "tbl", "where": ctx.get("where", "body"), "rows": [[c["text"] for c in r] for r in rows],
                "cell_images": [[c["images"] for c in r] for r in rows],
                "ncols": max((len(r) for r in rows), default=0), "borders": borders,
                "merged": bool(merged), "nested": nested,
                "header_bold": bool(rows) and all(c["bold"] for c in rows[0] if c["text"]),
                "notes": notes, "images": [a for r in rows for c in r for a in c["images"]]}
        return [line, *after]

    # ---- whole document
    def extract(self, chrome_patterns: Iterable[str], tracked_changes: str, allow_secret_like: bool,
                junk_titles: Iterable[str]) -> dict[str, Any]:
        doc = self._part("word/document.xml")
        body = doc.find(W + "body") if doc is not None else None
        if body is None:
            raise Refused(f"{self.name}: not a .docx package (no document body)")
        lines = self._properties() + self._margins(chrome_patterns)
        lines += self.container(body, {"where": "body"})
        lines = self._drop_leftover_title(lines, {t.lower() for t in junk_titles})
        for kind, notes in self.notes.items():
            self.dropped["unreferenced_" + kind + "s"] += sum(
                1 for nid in notes if (kind, nid) not in self.note_numbers)
        comments = self._part("word/comments.xml")
        self.dropped["comments"] += len(comments.findall(W + "comment")) if comments is not None else 0
        for tag in ("rPrChange", "pPrChange", "tblPrChange", "trPrChange", "tcPrChange", "sectPrChange"):
            self.tracked["formatting"] += sum(1 for _ in body.iter(W + tag))
        pending = sum(v for k, v in self.tracked.items() if k != "formatting")
        if pending and tracked_changes == "refuse":
            raise Refused(f"{self.name}: pending tracked changes (settings: tracked_changes refuse); "
                          "accept or reject them in Word first")
        for n, line in enumerate(lines, 1):
            line["n"] = n
        _assign_keys(lines)
        found = secret_lines([_searchable(line) for line in lines])
        if found and not allow_secret_like:
            places = [f"{self.name} line {n}" for n in found]
            raise Refused("possible literal credentials at " + ", ".join(places[:20])
                          + (" ..." if len(places) > 20 else "")
                          + "; remove them, or review and rerun with --allow-secret-like")
        for line in lines:
            self.read[{"p": "paragraphs", "tbl": "tables"}[line["kind"]]] += 1
            for alt in line["images"]:
                self.images["total"] += 1
                self.images["with_text" if alt else "without_text"] += 1
        return {
            "format": LINES_FORMAT,
            "source": {"name": self.name, "sha256": hashlib.sha256(self.raw).hexdigest(), "bytes": len(self.raw)},
            "counts": {"read": _plain(self.read), "dropped": _plain(self.dropped),
                       "tracked_changes": _plain(self.tracked), "images": _plain(self.images),
                       "unknown_elements": _plain(self.unknown), "unknown_number_formats": _plain(self.unknown_formats)},
            "lines": lines,
        }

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
                if value:
                    out.append(_marginal("property", value, tag.rsplit("}", 1)[-1]))
            self.dropped["author_properties"] += sum(
                1 for tag in AUTHOR_PROPERTIES if (core.findtext(tag) or "").strip())
        custom = self._part("docProps/custom.xml")
        for prop in custom.findall(CUSTOM + "property") if custom is not None else ():
            value = " ".join("".join(prop.itertext()).split())
            if value:
                out.append(_marginal("property", value, " ".join((prop.get("name") or "").split())))
        self.read["properties"] += len(out)
        return out

    def _margins(self, chrome_patterns: Iterable[str]) -> list[dict[str, Any]]:
        patterns = [re.compile(p, re.IGNORECASE) for p in chrome_patterns]
        out: list[dict[str, Any]] = []
        seen: set[tuple[str, str]] = set()
        names = sorted(self.zip.namelist(), key=lambda n: (not n.startswith("word/header"), n))
        for name in names:  # running heads first, then running feet
            m = re.fullmatch(r"word/(header|footer)\d*\.xml", name)
            root = self._part(name) if m else None
            if root is None or m is None:
                continue
            where = m.group(1)
            for block in self.container(root, {"where": where}):
                texts = ([block["text"]] if block["kind"] == "p"
                         else [c for row in block["rows"] for c in row])
                self.dropped[where + "_images"] += len(block["images"])
                for text in texts:
                    for segment in re.split(r"[\t\n]", text):
                        segment = " ".join(segment.split())
                        if not segment:
                            continue
                        if any(p.fullmatch(segment) for p in patterns):
                            self.dropped["header_footer_pattern"] += 1
                        elif (where, segment) in seen:
                            self.dropped["header_footer_repeats"] += 1
                        else:
                            seen.add((where, segment))
                            out.append(_marginal(where, segment, None))
                            self.read[where + "_lines"] += 1
        return out


def _cell(blocks: list[dict[str, Any]]) -> dict[str, Any]:
    """One table cell as text: its paragraphs with their list labels; a nested table's cells
    joined with ' ; ' and its rows with ' / '. Images stay apart (render adds the markers)."""
    parts, images, bold = [], [], []
    for b in blocks:
        if b["kind"] == "p":
            parts.append(((b["num_label"] + " ") if b.get("num_label") else "") + b["text"])
            images += b["images"]
            if b["text"]:
                bold.append(b["bold"])
        else:
            parts.append(" / ".join(" ; ".join(row) for row in b["rows"]))
            images += b["images"]
    text = " ".join(x for x in parts if x).replace("\n", " ")
    return {"text": text, "images": images, "bold": bool(bold) and all(bold)}


def _marginal(where: str, text: str, name: str | None) -> dict[str, Any]:
    return {"kind": "p", "where": where, "text": text, "name": name, "style": None, "style_name": None,
            "heading_level": None, "heading_signal": None, "outline": None, "num_label": None,
            "num_fmt": None, "num_level": None, "num_from_style": False, "bold": False, "size": 0,
            "caps": False, "underline": False, "center": False, "rtl": False, "images": [], "notes": []}


def _plain(counter: Counter[str]) -> dict[str, int]:
    return {k: v for k, v in sorted(counter.items()) if v}


def line_content(line: dict[str, Any]) -> str:
    """What identifies a line for its key: kind, place and words, never its number or label."""
    content = line["rows"] if line["kind"] == "tbl" else [line.get("name"), line["text"]]
    return json.dumps([line["kind"], line["where"], content, line["images"]], ensure_ascii=False)


def _assign_keys(lines: list[dict[str, Any]]) -> None:
    """Content keys: an unchanged line keeps its key when lines around it move; the n-th copy of
    identical content gets a suffix."""
    seen: Counter[str] = Counter()
    for line in lines:
        digest = hashlib.sha256(line_content(line).encode("utf-8")).hexdigest()[:12]
        seen[digest] += 1
        line["key"] = digest if seen[digest] == 1 else f"{digest}.{seen[digest]}"


def _searchable(line: dict[str, Any]) -> str:
    parts = [line.get("name") or "", line["text"]] if line["kind"] == "p" else [c for r in line["rows"] for c in r]
    return " ".join(p for p in [*parts, *(a for a in line["images"] if a)] if p).replace("\n", " ")


def extract(path: Path, *, chrome_patterns: Iterable[str] = (), tracked_changes: str = "accept",
            allow_secret_like: bool = False, junk_titles: Iterable[str] = ()) -> dict[str, Any]:
    """The lines.json document for one .docx. Raises Refused."""
    if path.suffix.lower() == ".doc":
        raise Refused(f"{path.name}: a .doc file, not a .docx package; save it as .docx (Word document) first")
    if not path.is_file() or path.is_symlink():
        raise Refused(f"{path.name}: not a regular file")
    if path.stat().st_size > MAX_FILE_BYTES:
        raise Refused(f"{path.name}: over the size cap ({MAX_FILE_BYTES} bytes)")
    try:
        return Reader(path).extract(chrome_patterns, tracked_changes, allow_secret_like, junk_titles)
    except (zipfile.BadZipFile, KeyError, EOFError, ValueError) as exc:
        raise Refused(f"{path.name}: not a .docx package (a damaged or unreadable part)") from exc
