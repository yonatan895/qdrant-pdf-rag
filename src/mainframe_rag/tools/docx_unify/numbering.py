"""List labels as Word prints them, for the number formats this tool can prove from the file
format; every other numbered item is carried as a list item with no number of the tool's own,
and counted by a closed reason that flags the document for a person.

Formats printed (ECMA-376 Part 1, 17.18.59 ST_NumberFormat; 17.9 numbering; MS-OI29500 notes):
  decimal      0 and up: 0, 1, 2, ...
  decimalZero  1 to 9 with a leading zero (01 .. 09), 10 and up as decimal
  lowerLetter, upperLetter   1 to 780: a .. z, then the letter repeated (aa .. zz, aaa ..)
  lowerRoman, upperRoman     1 to 3999: subtractive Roman numerals
  hebrew1      the values one letter writes (1-10, 20-90 by tens, 100-400 by hundreds) and 15, 16
               (tet-vav, tet-zayin); the order of the letters of other values is not settled by
               the standard's text and example, so they are unrendered
  hebrew2      1 to 22: U+200F then one letter of the alphabet (Word adds the mark: MS-OI29500)
  bullet       no number (a bullet item)
  none         nothing printed (not a list item)
  a level with isLgl prints every number of its level text in decimal (17.9.4).
An omitted numFmt is decimal (17.9.17) and an omitted start is 0 (17.9.25). Everything else, a
value outside a range above, a level text naming a level not yet used, a level restart rule other
than the default or never, a level with no level text, and a definition that does not resolve:
unrendered.
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, NamedTuple
from xml.etree import ElementTree as ET

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
MC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
ROMAN_MAX = 3999

# ST_NumberFormat's values: the only format names a report may carry ("other" otherwise).
ST_NUMBER_FORMATS = frozenset((
    "decimal", "upperRoman", "lowerRoman", "upperLetter", "lowerLetter", "ordinal", "cardinalText",
    "ordinalText", "hex", "chicago", "ideographDigital", "japaneseCounting", "aiueo", "iroha",
    "decimalFullWidth", "decimalHalfWidth", "japaneseLegal", "japaneseDigitalTenThousand",
    "decimalEnclosedCircle", "decimalFullWidth2", "aiueoFullWidth", "irohaFullWidth", "decimalZero",
    "bullet", "ganada", "chosung", "decimalEnclosedFullstop", "decimalEnclosedParen",
    "decimalEnclosedCircleChinese", "ideographEnclosedCircle", "ideographTraditional",
    "ideographZodiac", "ideographZodiacTraditional", "taiwaneseCounting",
    "ideographLegalTraditional", "taiwaneseCountingThousand", "taiwaneseDigital", "chineseCounting",
    "chineseLegalSimplified", "chineseCountingThousand", "koreanDigital", "koreanCounting",
    "koreanLegal", "koreanDigital2", "vietnameseCounting", "russianLower", "russianUpper", "none",
    "numberInDash", "hebrew1", "hebrew2", "arabicAlpha", "arabicAbjad", "hindiVowels",
    "hindiConsonants", "hindiNumbers", "hindiCounting", "thaiLetters", "thaiNumbers",
    "thaiCounting", "bahtText", "dollarText", "custom",
))
PRINTED = ("decimal", "decimalZero", "lowerLetter", "upperLetter", "lowerRoman", "upperRoman", "hebrew1", "hebrew2")
LETTERS_MAX = 780
_HEBREW = "אבגדהוזחטיכלמנסעפצקרשת"  # the 22 letters, alphabet order
_HEBREW1 = {**{n: _HEBREW[n - 1] for n in range(1, 11)}, **{10 * k: _HEBREW[8 + k] for k in range(2, 10)},
            **{100 * k: _HEBREW[17 + k] for k in range(1, 5)}, 15: "טו", 16: "טז"}
RLM = "\u200f"
_ROMAN = ((1000, "m"), (900, "cm"), (500, "d"), (400, "cd"), (100, "c"), (90, "xc"), (50, "l"), (40, "xl"),
          (10, "x"), (9, "ix"), (5, "v"), (4, "iv"), (1, "i"))


def format_number(n: int, fmt: str) -> str | None:
    """The number as Word prints it in this format, or None when the tool cannot prove it."""
    if fmt == "decimal":
        return str(n) if n >= 0 else None
    if fmt == "decimalZero":
        return (f"0{n}" if n < 10 else str(n)) if n >= 1 else None
    if fmt in ("lowerLetter", "upperLetter"):
        if not 1 <= n <= LETTERS_MAX:
            return None
        letter = "abcdefghijklmnopqrstuvwxyz"[(n - 1) % 26] * ((n - 1) // 26 + 1)
        return letter if fmt == "lowerLetter" else letter.upper()
    if fmt == "hebrew1":
        return _HEBREW1.get(n)
    if fmt == "hebrew2":
        return RLM + _HEBREW[n - 1] if 1 <= n <= 22 else None
    if fmt in ("lowerRoman", "upperRoman"):
        if not 1 <= n <= ROMAN_MAX:
            return None
        out = ""
        for value, sym in _ROMAN:
            while n >= value:
                out, n = out + sym, n - value
        return out if fmt == "lowerRoman" else out.upper()
    if fmt == "none":
        return ""
    return None


def format_name(fmt: str) -> str:
    return fmt if fmt in ST_NUMBER_FORMATS else "other"


class Item(NamedTuple):
    label: str | None  # None: not a list item; "": a list item with no number (bullet or unrendered)
    fmt: str | None
    unrendered: str | None
    level: int | None


def _val(el: ET.Element | None) -> str | None:
    return el.get(W + "val") if el is not None else None


def _level(lvl: ET.Element) -> dict[str, Any]:
    fmt_el = lvl.find(W + "numFmt")
    if fmt_el is None:  # Word 2010 writes custom formats as alternate content: the Choice is the format
        fmt_el = lvl.find(f"{MC}AlternateContent/{MC}Choice/{W}numFmt")
    start = _val(lvl.find(W + "start"))
    restart = _val(lvl.find(W + "lvlRestart"))
    legal = lvl.find(W + "isLgl")
    return {
        "fmt": _val(fmt_el) if fmt_el is not None else "decimal",
        "text": _val(lvl.find(W + "lvlText")),
        "start": 0 if start is None else (int(start) if re.fullmatch(r"-?\d{1,9}", start) else None),
        "restart": int(restart) if restart is not None and restart.isdigit() else (None if restart is None else -1),
        "legal": legal is not None and legal.get(W + "val", "true") not in ("0", "false", "off"),
        "pstyle": _val(lvl.find(W + "pStyle")),
    }


class Numbering:
    """The numbering part, resolved; counters advance for every paragraph Word numbers."""

    def __init__(self, root: ET.Element | None, styles: dict[str, dict[str, Any]]) -> None:
        self.styles = styles
        self.abstract: dict[str, dict[str, Any]] = {}
        self.nums: dict[str, dict[str, Any]] = {}
        self.counters: dict[str, dict[int, int]] = {}
        self.applied: set[str] = set()
        self.unrendered: Counter[str] = Counter()
        self.empty_items = 0
        self.records: list[dict[str, Any]] = []
        for a in root.findall(W + "abstractNum") if root is not None else ():
            self.abstract[a.get(W + "abstractNumId") or ""] = {
                "levels": {int(x.get(W + "ilvl", "0")): _level(x) for x in a.findall(W + "lvl")
                           if (x.get(W + "ilvl") or "0").isdigit()},
                "link": _val(a.find(W + "numStyleLink")),
            }
        for n in root.findall(W + "num") if root is not None else ():
            starts, levels = {}, {}
            for o in n.findall(W + "lvlOverride"):
                k = o.get(W + "ilvl") or "0"
                if not k.isdigit():
                    continue
                so = _val(o.find(W + "startOverride"))
                if so is not None and re.fullmatch(r"-?\d{1,9}", so):
                    starts[int(k)] = int(so)
                if (lvl := o.find(W + "lvl")) is not None:
                    levels[int(k)] = _level(lvl)
            self.nums[n.get(W + "numId") or ""] = {
                "aid": _val(n.find(W + "abstractNumId")), "starts": starts, "levels": levels}

    def resolve(self, nid: str) -> tuple[str, dict[int, dict[str, Any]]] | None:
        """The abstract definition that numbers this instance, through a numbering style
        (abstractNum numStyleLink -> style numPr numId -> abstractNum), with the instance's
        level overrides."""
        num = self.nums.get(nid)
        if num is None:
            return None
        aid = num["aid"]
        for _ in range(5):
            a = self.abstract.get(aid or "")
            if a is None:
                return None
            if not a["link"]:
                levels = {**a["levels"], **num["levels"]}
                return (aid or "", levels) if levels else None
            style = self.styles.get(a["link"])
            linked = style["num"] if style is not None else None
            if not linked or linked[0] is None or linked[0] not in self.nums:
                return None
            aid = self.nums[linked[0]]["aid"]
        return None

    def item(self, own: tuple[str | None, int | None] | None, styled: tuple[str | None, int | None] | None,
             sid: str | None, empty: bool) -> Item | None:
        nid = own[0] if own and own[0] is not None else (styled[0] if styled else None)
        if nid is None or nid == "0":
            return None
        if own and own[1] is not None:
            ilvl: int | None = own[1]
        elif own and own[0] is not None:
            ilvl = 0
        else:
            ilvl = styled[1] if styled else None
        resolved = self.resolve(nid)
        if resolved is None:
            return self._unrendered("unresolved_definition", ilvl or 0, None, empty)
        aid, levels = resolved
        if ilvl is None:  # the level whose definition names this paragraph style, else level 0
            ilvl = next((k for k, lv in sorted(levels.items()) if sid and lv["pstyle"] == sid), 0)
        lvl = levels.get(ilvl)
        if lvl is None:
            return self._unrendered("undefined_level", ilvl, None, empty)
        state = self.counters.setdefault(aid, {})
        if nid not in self.applied:  # a start override restarts the level at the instance's first use
            self.applied.add(nid)
            for k, v in self.nums[nid]["starts"].items():
                state[k] = v - 1
                for deeper in [d for d in state if d > k]:
                    del state[deeper]
        base = lvl["start"] if lvl["start"] is not None else 0
        state[ilvl] = state.get(ilvl, base - 1) + 1
        for deeper in [d for d in state if d > ilvl]:
            if levels.get(deeper, {}).get("restart") != 0:
                del state[deeper]
        if lvl["fmt"] == "bullet":
            return Item("", "bullet", None, ilvl)
        if lvl["start"] is None:
            return self._unrendered("no_start_value", ilvl, lvl["fmt"], empty)
        label, values, formats, reason = self._label(levels, ilvl, state)
        if reason is not None:
            return self._unrendered(reason, ilvl, lvl["fmt"], empty)
        assert label is not None
        if lvl["fmt"] == "none" and not any(ch.isalnum() for ch in label):
            return None
        if empty:  # Word prints a number on it; the Markdown skips that number
            self.empty_items += 1
        if lvl["fmt"] == "none":
            return self._unrendered("none_with_text", ilvl, "none", empty)
        self.records.append({"label": label, "template": lvl["text"], "values": values, "formats": formats,
                             "empty": empty})
        return Item(label, lvl["fmt"], None, ilvl)

    def _label(self, levels: dict[int, dict[str, Any]], ilvl: int,
               state: dict[int, int]) -> tuple[str | None, list[int], list[str], str | None]:
        lvl = levels[ilvl]
        text = lvl["text"]
        if text is None:
            return None, [], [], "no_level_text"
        if lvl["fmt"] is None:
            return None, [], [], "no_number_format"
        values: list[int] = []
        formats: list[str] = []
        out = []
        for i, piece in enumerate(re.split(r"%([1-9])", text)):
            if i % 2 == 0:
                out.append(piece)
                continue
            k = int(piece) - 1
            other = levels.get(k)
            if other is None:
                return None, [], [], "undefined_level"
            if k not in state:
                return None, [], [], "level_not_started"
            if other["restart"] not in (None, 0):
                return None, [], [], "level_restart_rule"
            fmt = "decimal" if lvl["legal"] and other["fmt"] != "none" else (other["fmt"] or "")
            number = format_number(state[k], fmt)
            if number is None:
                return None, [], [], (format_name(fmt) + "_out_of_range" if fmt in PRINTED else format_name(fmt))
            values.append(state[k])
            formats.append(fmt)
            out.append(number)
        return "".join(out).strip(), values, formats, None

    def _unrendered(self, reason: str, ilvl: int, fmt: str | None, empty: bool) -> Item:
        self.unrendered[reason] += 1
        self.empty_items += empty
        return Item("", format_name(fmt) if fmt else None, reason, ilvl)
