"""Settings and the rules that propose one role per line. A proposal is only a starting point:
the roles file it writes is the one input that carries judgement, and a person or a model may
change any line of it. Every role carries the rule that gave it, marked explicit (an author
signal) or inferred.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from pathlib import Path
from typing import Any

from mainframe_rag.tools.docx_unify.extract import MARGINAL, Refused, shown_name

PARAGRAPH_ROLES = ("TITLE", "SECTION", "PROC", "PRE_LABEL", "STEP_LABEL", "PRE", "WARN", "STEP", "SUB", "TEXT")
TABLE_ROLES = ("T_STEPS", "T_LAYOUT", "T_DATA", "T_BOX")
ROLES = PARAGRAPH_ROLES + TABLE_ROLES
HEADING_ROLES = ("TITLE", "SECTION", "PROC")

# Every value here may be changed by the site's settings file (docs/install_and_ops.md,
# "Adding documents to the corpus"); a key not listed here is refused.
DEFAULT_SETTINGS: dict[str, Any] = {
    "style_roles": {},  # Word style name as Word shows it -> role, one entry per document family
    "infer_headings_from_bold": True,
    "infer_headings_from_size": True,
    "infer_headings_from_caps": True,
    "heading_max_chars": 90,
    "heading_size_ratio": 1.15,
    "warning_labels": ["warning", "caution", "note", "important", "danger", "attention",
                       "אזהרה", "זהירות", "שים לב", "הערה", "חשוב"],
    "precondition_labels": ["before you start", "before you begin", "prerequisites", "preconditions",
                            "requirements", "לפני שמתחילים", "דרישות מקדימות", "תנאים מקדימים", "דרישות קדם"],
    "step_labels": ["steps", "procedure", "instructions", "method", "actions",
                    "שלבים", "הוראות", "שלבי הביצוע", "אופן הביצוע"],
    "warning_openers": ["do not ", "never ", "אין ל", "אסור "],
    "typed_step_patterns": [r"^(?:step|שלב)\s*(\d{1,3})\s*[:.)-]\s*", r"^(\d{1,3})\s*[.)](?:\s+|$)",
                            r"^\((\d{1,3})\)(?:\s+|$)"],
    "typed_substep_patterns": [r"^(\d{1,3}\.\d{1,3})\.?\s+", r"^([a-zא-ת])\s*[.)]\s+", r"^\(([a-zא-ת])\)\s+"],
    "steps_table_header_words": ["step", "action", "#", "no.", "שלב", "פעולה", "מס'"],
    "junk_titles": ["", "document1", "document", "untitled", "normal", "template", "title", "מסמך1"],
    "header_footer_drop_patterns": [r"(?:page|עמוד)\s*\d+(?:\s*(?:of|מתוך)\s*\d+)?"],
    "tracked_changes": "accept",
    "near_duplicate_threshold": 0.7,
    "header_defaults": {},
    # Header field -> the document properties that may supply it, in order: the first one the
    # document holds with a usable value wins. A name is a custom property's name (any case,
    # blanks collapsed; a carried core property such as subject matches by its name too), or
    # "core:" and one of creator, lastModifiedBy, revision, version. Nothing is read from the
    # body. A field the site file names replaces that field's list; an empty list turns it off.
    "header_properties": {
        "owner": ["Owner", "Document owner", "בעלים", "בעל המסמך"],
        "version": ["Version", "Document version", "גרסה", "גירסה", "core:version"],
    },
}
HEADER_FIELDS = ("kind", "area", "audience", "owner", "status", "reviewed", "review_by", "migrated",
                 "version", "english_title", "english_summary")
# The header fields a document property may supply (header_properties), and the core properties
# a mapping may name after "core:" (extract.MAPPABLE_CORE_PROPERTIES).
PROPERTY_FIELDS = ("owner", "version")
CORE_PREFIX = "core:"
MAPPABLE_CORE = ("creator", "lastModifiedBy", "revision", "version")
_LISTS = ("warning_labels", "precondition_labels", "step_labels", "warning_openers",
          "typed_step_patterns", "typed_substep_patterns", "steps_table_header_words", "junk_titles",
          "header_footer_drop_patterns")
_PATTERNS = ("typed_step_patterns", "typed_substep_patterns", "header_footer_drop_patterns")


def load_settings(path: Path | None) -> dict[str, Any]:
    """Defaults overlaid with the settings file. Unknown keys and wrong types are refused."""
    settings: dict[str, Any] = json.loads(json.dumps(DEFAULT_SETTINGS))
    if path is None:
        return settings
    where = f"settings {shown_name(path.name)}"
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise Refused(f"{where}: not a readable JSON file") from exc
    if not isinstance(raw, dict):
        raise Refused(f"{where}: not a JSON object")
    for key, value in raw.items():
        if key not in DEFAULT_SETTINGS:
            raise Refused(f"{where}: unknown key {key!r}")
        default = DEFAULT_SETTINGS[key]
        if isinstance(default, bool):
            ok = isinstance(value, bool)
        elif key in _LISTS:
            ok = isinstance(value, list) and all(isinstance(v, str) for v in value)
        elif key in ("style_roles", "header_defaults"):
            ok = isinstance(value, dict) and all(isinstance(k, str) and isinstance(v, str) for k, v in value.items())
        elif key == "header_properties":
            ok = isinstance(value, dict) and all(
                isinstance(names, list) and all(isinstance(n, str) and n.strip() for n in names)
                for names in value.values())
            if ok:
                value = {**settings[key], **value}
        elif key == "tracked_changes":
            ok = value in ("accept", "refuse")
        elif key == "heading_max_chars":
            ok = isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 1000
        else:  # heading_size_ratio, near_duplicate_threshold
            ok = isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value <= 5
        if not ok:
            raise Refused(f"{where}: key {key!r} has a value of the wrong type or range")
        settings[key] = value
    if bad := sorted(set(settings["style_roles"].values()) - set(PARAGRAPH_ROLES)):
        raise Refused(f"{where}: style_roles maps to a role outside the paragraph roles: {', '.join(map(shown_name, bad))}")
    if bad := sorted(set(settings["header_defaults"]) - set(HEADER_FIELDS)):
        raise Refused(f"{where}: header_defaults has an unknown field: {', '.join(map(shown_name, bad))}")
    if bad := sorted(set(settings["header_properties"]) - set(PROPERTY_FIELDS)):
        raise Refused(f"{where}: header_properties has a field no property may supply: "
                      f"{', '.join(map(shown_name, bad))} (only {', '.join(PROPERTY_FIELDS)})")
    for names in settings["header_properties"].values():
        for name in names:
            if name.startswith(CORE_PREFIX) and name[len(CORE_PREFIX):] not in MAPPABLE_CORE:
                raise Refused(f"{where}: header_properties names a core property that is not one of "
                              f"{', '.join(CORE_PREFIX + c for c in MAPPABLE_CORE)}")
    for key in _PATTERNS:
        for pattern in settings[key]:
            try:
                compiled = re.compile(pattern)
            except re.error as exc:
                raise Refused(f"{where}: a pattern in {key!r} does not compile") from exc
            if key != "header_footer_drop_patterns" and compiled.groups < 1:
                raise Refused(f"{where}: a pattern in {key!r} has no group for the number")
    return settings


def mapped_core(settings: dict[str, Any]) -> list[str]:
    """The core properties (local names) the header mapping names: the only ones extract keeps."""
    return sorted({name[len(CORE_PREFIX):] for names in settings["header_properties"].values()
                   for name in names if name.startswith(CORE_PREFIX)})


def _starts_with_label(text: str, labels: list[str]) -> str | None:
    low = text.strip().lower()
    for label in labels:
        if low.startswith(label) and (len(low) == len(label) or not low[len(label)].isalnum()):
            return label
    return None


Role = tuple[str, str, bool]  # role, rule, explicit


def _rules_view(line: dict[str, Any]) -> dict[str, Any]:
    """A line as the rules read it: each run of blanks, tabs and no-break spaces one blank. The
    lines keep the author's blanks; the rules match words, so a tab after a typed number or two
    blanks inside a label change no role."""
    def one(text: str) -> str:
        return re.sub(r"[ \t\xa0]+", " ", text)

    if line["kind"] == "tbl":
        return {**line, "rows": [[one(c) for c in row] for row in line["rows"]]}
    return {**line, "text": one(line["text"])}


def _laid_out(text: str) -> bool:
    """A line laid out in columns as the author wrote it: a run of two blanks or a tab inside it, or a
    blank at its start (an indented card)."""
    return bool(re.search(r"\S(?:[ \xa0]{2,}|\t)", text)) or text[:1] in (" ", "\t", "\xa0")


def propose(doc: dict[str, Any], settings: dict[str, Any]) -> dict[int, Role]:
    """One role per line from the rules and the settings."""
    lines: list[dict[str, Any]] = [_rules_view(x) for x in doc["lines"]]
    by_n = {line["n"]: line for line in lines}
    by_written = {x["n"]: x.get("text", "") for x in doc["lines"]}
    s = settings
    roles: dict[int, Role] = {}
    body_lines = [x for x in lines if x["where"] not in MARGINAL]
    sizes = Counter(x["size"] for x in body_lines if x["kind"] == "p" and len(x["text"]) > 40)
    body = sizes.most_common(1)[0][0] if sizes else 22
    step_re = [re.compile(p, re.IGNORECASE) for p in s["typed_step_patterns"]]
    sub_re = [re.compile(p, re.IGNORECASE) for p in s["typed_substep_patterns"]]

    def typed(line: dict[str, Any], patterns: list[re.Pattern[str]]) -> re.Match[str] | None:
        for p in patterns:
            if m := p.match(line["text"]):
                return m
        return None

    def emphasised(line: dict[str, Any]) -> bool:
        return bool(line["heading_level"] or line["bold"] or line["outline"] is not None
                    or line["text"].rstrip().endswith(":"))

    cand: dict[int, tuple[float, str, bool, str | None]] = {}  # n -> rank, rule, explicit, forced role
    numbered_heads: set[str] = set()
    for line in body_lines:
        if line["kind"] != "p" or not line["text"]:
            continue
        n, t = line["n"], line["text"]
        low = t.strip().rstrip(":").strip().lower()
        if low in s["precondition_labels"] and emphasised(line):
            roles[n] = ("PRE_LABEL", "precondition label", True)
            continue
        if low in s["step_labels"] and emphasised(line):
            roles[n] = ("STEP_LABEL", "steps label", True)
            continue
        if (line["heading_level"] is None and line["outline"] is None and (line["bold"] or line["caps"])
                and any(t.strip().lower().startswith(o) for o in s["warning_openers"])):
            roles[n] = ("WARN", "emphasised line that opens like a prohibition", False)
            continue
        mapped = s["style_roles"].get(line.get("style_name") or "")
        if mapped in HEADING_ROLES:
            cand[n] = ({"TITLE": 0, "SECTION": 1, "PROC": 2}[mapped], f"style map: {line['style_name']}", True, mapped)
            continue
        if mapped:
            roles[n] = (mapped, f"style map: {line['style_name']}", True)
            continue
        if line["heading_level"] is not None:
            cand[n] = (line["heading_level"], f"{line['heading_signal']}: {line['style_name']}", True, None)
            continue
        if line["outline"] is not None:
            cand[n] = (line["outline"] + 1, "outline level", True, None)
            continue
        if line["where"] != "body" or line["num_label"] is not None:
            continue
        if m := typed(line, step_re):
            # a typed number N on an emphasised line, followed by lines typed N.M, is a numbered heading
            num = m.group(1)
            after = [x for x in lines[n: n + 5] if x["kind"] == "p"]
            if ((line["bold"] or line["caps"] or line["size"] >= body * s["heading_size_ratio"])
                    and any(re.match(rf"^{re.escape(num)}\.\d+\b", x["text"]) for x in after)):
                cand[n] = (250, "typed number on an emphasised line with numbered lines under it", False, None)
                numbered_heads.add(num)
            continue
        if typed(line, sub_re):
            continue
        if len(t) > s["heading_max_chars"] or t.rstrip()[-1:] in ".;,:" or "\n" in t or t[:2] in ("- ", "* "):
            continue
        if _starts_with_label(t, s["warning_labels"]) or _starts_with_label(t, s["precondition_labels"]):
            continue
        big = line["size"] >= body * s["heading_size_ratio"]
        if big and s["infer_headings_from_size"]:
            cand[n] = (100 - line["size"] / 10 + (0 if line["caps"] else 0.5),
                       f"font size {line['size'] / 2:g} pt against body {body / 2:g} pt", False, None)
        elif line["caps"] and s["infer_headings_from_caps"] and len(t) > 3 and not _laid_out(by_written[n]):
            # capitals alone make no heading of a line laid out in columns: a JCL card, a control card
            cand[n] = (200, "all capitals", False, None)
        elif line["bold"] and s["infer_headings_from_bold"]:
            cand[n] = (300, "whole line bold and short", False, None)

    def decimal_child(line: dict[str, Any]) -> bool:
        m = re.match(r"^(\d{1,3})\.\d{1,3}\b", line["text"]) if line["kind"] == "p" else None
        return bool(m and m.group(1) in numbered_heads)

    def is_step(line: dict[str, Any]) -> bool:
        if line["kind"] == "tbl":
            return roles.get(line["n"], ("",))[0] == "T_STEPS"
        return bool(_numbered(line) or typed(line, step_re) or decimal_child(line) or typed(line, sub_re))

    for line in body_lines:
        if line["kind"] == "tbl" and line["n"] not in roles:
            roles[line["n"]] = _table_role(line, s)

    # ingest reads a heading line with no letter or digit as text with its marks: never a heading
    cand = {n: c for n, c in cand.items() if any(ch.isalnum() for ch in by_n[n]["text"])}
    title_line = _title(lines, cand, s)
    if title_line is not None:
        roles[title_line[0]] = ("TITLE", title_line[1], title_line[2])
        cand.pop(title_line[0], None)
        title_text = " ".join(by_n[title_line[0]]["text"].split())
        for line in lines:  # the same title in the properties, a running head or a Title line
            if line["kind"] == "p" and line["n"] not in roles.keys() - cand.keys() and " ".join(
                    line["text"].split()) == title_text and (line["where"] in MARGINAL or line["n"] in cand):
                roles[line["n"]] = ("TITLE", "same text as the title", True)
                cand.pop(line["n"], None)
    order = sorted(cand)
    for i, n in enumerate(order):
        end = order[i + 1] if i + 1 < len(order) else len(lines) + 1
        has_steps = any(is_step(by_n[k]) for k in range(n + 1, end) if by_n[k]["where"] not in MARGINAL)
        _, rule, explicit, forced = cand[n]
        roles[n] = (forced or ("PROC" if has_steps else "SECTION"), rule, explicit)

    mode, last_step = None, False
    for line in lines:
        n = line["n"]
        if line["where"] in MARGINAL:
            roles.setdefault(n, ("TEXT", f"{line['where']} line", True))
            continue
        if n in roles:
            role = roles[n][0]
            if role in ("PROC", "SECTION", "TITLE", "STEP_LABEL"):
                mode, last_step = None, False
            if role == "PRE_LABEL":
                mode = "pre"
            continue
        t = line["text"]
        if _starts_with_label(t, s["precondition_labels"]) and len(t) < 60:
            roles[n], mode = ("PRE_LABEL", "precondition label", True), "pre"
        elif _starts_with_label(t, s["warning_labels"]):
            roles[n] = ("WARN", "warning label", True)
        elif _numbered(line):
            rule = "numbered list item" + (" (numbering from the style)" if line["num_from_style"] else "")
            if line.get("num_unrendered"):
                rule += " (number not printed)"
            roles[n], mode, last_step = ("STEP" if line["num_level"] == 0 else "SUB", rule, True), None, True
        elif typed(line, step_re):
            roles[n], mode, last_step = ("STEP", "typed step number", False), None, True
        elif decimal_child(line):
            roles[n], mode, last_step = ("STEP", "typed decimal number under a numbered heading", False), None, True
        elif typed(line, sub_re):
            if last_step:
                roles[n] = ("SUB", "typed sub-step label", False)
            else:
                roles[n], mode = ("STEP", "typed letter directly under a heading", False), None
        elif mode == "pre":
            roles[n] = ("PRE", "follows a precondition label", False)
        else:
            roles[n] = ("TEXT", "plain text", True)
    return roles


def _table_role(line: dict[str, Any], s: dict[str, Any]) -> Role:
    rows = line["rows"]
    if line["ncols"] == 1 and len(rows) == 1:
        return "T_BOX", "one-cell table", True
    head = [c.strip().lower() for c in rows[0]] if rows else []
    if any(h in s["steps_table_header_words"] for h in head):
        return "T_STEPS", "header row names a step column", True
    firsts = [r[0].strip() for r in rows[1:] if r and r[0].strip()]
    if len(firsts) >= 2 and sum(bool(re.fullmatch(r"(?:step\s*)?\d{1,3}[a-z]?[.)]?", f, re.IGNORECASE))
                                for f in firsts) >= 0.6 * len(firsts):
        return "T_STEPS", "first column holds step numbers", False
    if not line["borders"] or (len(rows) == 1 and line["ncols"] == 2 and not line["header_bold"]):
        return "T_LAYOUT", "no borders or one row of two cells", False
    return "T_DATA", "table with borders", True


def _title(lines: list[dict[str, Any]], cand: dict[int, tuple[float, str, bool, str | None]],
           s: dict[str, Any]) -> tuple[int, str, bool] | None:
    """The title line and its rule: the Title property unless it is a leftover or occurs nowhere
    in the document, then a Title-style line, a text box at the top, the page header, or the
    first heading-like line when it is the only one of its kind."""
    prop = next((x for x in lines if x["where"] == "property" and x.get("name") == "title"), None)
    tp = prop["text"].strip() if prop else ""
    heads = [x for x in lines if x["where"] == "header"]
    body = [x for x in lines if x["where"] not in MARGINAL]
    explicit = [n for n, c in cand.items() if c[0] == 0]
    every = " ".join(x["text"] for x in body if x["kind"] == "p").lower() + " " + " ".join(
        x["text"] for x in heads).lower()
    stale = bool(tp) and tp.lower() not in every and (bool(heads) or bool(explicit))
    if prop is not None and tp.lower() not in s["junk_titles"] and not stale:
        first = min(cand) if cand else None
        same = first is not None and next(x for x in lines if x["n"] == first)["text"].strip() == tp
        return (first, "title property, repeated by the first heading", True) if same and first else (
            prop["n"], "title property", True)
    if explicit:
        return explicit[0], "title style", True
    boxes = [x for x in body[:6] if x["kind"] == "p" and x["where"] == "textbox" and x["text"]
             and x["text"][0].isalnum() and not _starts_with_label(x["text"], s["warning_labels"])]
    if boxes:
        return boxes[0]["n"], "text box at the top", False
    if heads:
        return heads[0]["n"], "page header", False
    first = min(cand) if cand else None
    if first is not None and sum(1 for c in cand.values() if c[0] == cand[first][0]) == 1 and first <= (
            body[2]["n"] if len(body) > 2 else first):
        return first, "first heading-like line", False
    return None


ROLES_HEADER = """# docx-unify roles 1
# One line per source line: number, key, ROLE, explicit|inferred, rule | preview.
# Change the ROLE (and write the rule that justifies it, e.g. "person" or "model"); keep the
# number and key. Roles: {roles}.
# A table role fits a table line only; header, footer, property and note lines take TEXT or TITLE.
"""


def _numbered(line: dict[str, Any]) -> bool:
    """A list item Word numbers: a printed label, or a number the tool does not print."""
    return line["num_label"] not in (None, "") or bool(line.get("num_unrendered"))


def _preview(line: dict[str, Any]) -> str:
    if line["kind"] == "tbl":
        text = f"table {len(line['rows'])}x{line['ncols']}: " + " ; ".join(line["rows"][0] if line["rows"] else [])
    else:
        text = (f"{line['name']}: " if line.get("name") else "") + ((line["num_label"] or "") + " " + line["text"]).strip()
        if line["images"]:
            text += f" [{len(line['images'])} image(s)]"
    text = " ".join(text.split())
    return text[:70] + ("..." if len(text) > 70 else "")


def roles_text(doc: dict[str, Any], roles: dict[int, Role]) -> str:
    """The roles file: the only input of render that carries judgement."""
    out = [ROLES_HEADER.format(roles=" ".join(ROLES)).rstrip("\n")]
    for line in doc["lines"]:
        role, rule, explicit = roles[line["n"]]
        out.append(f"{line['n']} {line['key']} {role} {'explicit' if explicit else 'inferred'} {rule} | {_preview(line)}")
    return "\n".join(out) + "\n"
