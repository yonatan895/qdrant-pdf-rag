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

from mainframe_rag.agent.cites import _GENERIC_STEM_LED_RE
from mainframe_rag.regexes import DOCNO_RE
from mainframe_rag.tools.docx_unify.extract import LINES_FORMAT, MARGINAL, Refused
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
_FIELD_LINES = (
    re.compile(r"Document: \S+   Kind: .+   Area: .+"),
    re.compile(r"Audience: .+   Owner: .+   Status: .+"),
    re.compile(r"Reviewed: .+   Review by: .+   Source: .+, sha256 (?P<sha>[0-9a-f]{64}), migrated .+"),
    re.compile(r"English title: .+"),
    re.compile(r"English summary: .+"),
)
_CARRIED = re.compile(r"(?:Property (?=\S)|Header: |Footer: )(?P<rest>.*)")
_ROLE_LINE = re.compile(r"(\d+) (\S+) (\S+) (explicit|inferred) ([^|]+?)(?: \| .*)?")
_TOKEN = re.compile(r"\w+")
_NOTE_MARK = re.compile(r"\[\^\d+\]:?")
_ESCAPE_START = ("#", "```", "~~~", ">", "|")


def check_doc_id(doc_id: str) -> None:
    """The doc id is an ASCII file stem of the shape ingest and citations take (letters and
    digits joined by - _ or ., at least two parts, at most 100 characters) and holds no IBM
    form number. Stricter than or equal to the Markdown converter's check."""
    led = _GENERIC_STEM_LED_RE.match(doc_id + " ")
    if led is None or led.end() != len(doc_id) + 1 or len(doc_id) > 100:
        raise Refused("doc id must be letters and digits joined by - _ or . (at least two parts, "
                      "at most 100 characters), e.g. SITE-PROC-BACKUP-2026")
    if DOCNO_RE.search(doc_id) or re.search(r"[A-Z]{2,4}\d{2}-\d{4}", doc_id.upper()):
        raise Refused("doc id must not contain an IBM form number")


def title_problem(title: str) -> str | None:
    """Why a citation would show the title differently, or None. Every refusal reason here is
    a superset of what the citation rules strip or rewrite (retrieve/query.py clean_cite_field
    and _cite_part), so a title that passes is cited exactly as written."""
    if not title or not any(ch.isalnum() for ch in title):
        return "has no letter or digit"
    if len(title) > TITLE_MAX_CHARS:
        return f"is longer than {TITLE_MAX_CHARS} characters"
    if "," in title or "\uff0c" in title:
        return "contains a comma, which separates citation fields"
    if any(ch.isspace() and ch != " " for ch in title) or "  " in title or title != title.strip():
        return "has spacing a citation collapses"
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs", "Zl", "Zp") for ch in title):
        return "contains control or direction-mark characters a citation drops"
    if re.search(r"\b[Pp]{1,2}\.", title):
        return "contains a page mark (p. or pp.)"
    if DOCNO_RE.search(title) or re.search(r"[A-Z]{2,4}\d{2}-\d{4}", title):
        return "contains an IBM form number"
    if " > " in title:
        return "contains ' > ', the heading path separator"
    return None


def check_field(name: str, value: str) -> None:
    if not value or "   " in value or any(not ch.isprintable() for ch in value) or len(value) > 200:
        raise Refused(f"header field {name}: one line of printable text, no run of three spaces, "
                      "at most 200 characters")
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


# ---- the roles file
def parse_roles(text: str, doc: dict[str, Any], name: str) -> dict[int, Role]:
    """Every line of the extraction gets exactly one valid role. Anything else is refused."""
    if doc.get("format") != LINES_FORMAT:
        raise Refused("lines file: not a docx-unify lines file of this version")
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
    if len({_clean(lines[n]["text"]) for n, r in roles.items() if r[0] == "TITLE"}) > 1:
        raise Refused(f"{name}: TITLE lines with different text; the document has one title")
    return roles


def keep_roles(old_text: str, doc: dict[str, Any], proposed: dict[int, Role]) -> tuple[dict[int, Role], int, int]:
    """Carry corrected roles over to a new extraction by line key (an unchanged line keeps its
    key when lines around it move). Returns the roles, the number kept and the number whose
    line no longer exists."""
    by_key = {line["key"]: line for line in doc["lines"]}
    out = dict(proposed)
    kept = gone = 0
    for raw in old_text.splitlines():
        m = _ROLE_LINE.fullmatch(raw.rstrip())
        if raw.lstrip().startswith("#") or not raw.strip():
            continue
        if m is None:
            raise Refused("roles to keep: a line is not 'number key ROLE explicit|inferred rule | preview'")
        line = by_key.get(m.group(2))
        if line is None:
            gone += 1
            continue
        role = m.group(3)
        fits = role in (TABLE_ROLES if line["kind"] == "tbl" else PARAGRAPH_ROLES) and (
            line["where"] not in MARGINAL or role in ("TEXT", "TITLE"))
        if not fits:
            raise Refused(f"roles to keep: line {m.group(1)} has a role that does not fit it")
        out[line["n"]] = (role, m.group(5).strip(), m.group(4) == "explicit")
        kept += 1
    lines = {line["n"]: line for line in doc["lines"]}
    kept_titles = {_clean(lines[n]["text"]) for n, r in out.items() if r[0] == "TITLE" and proposed.get(n) != r}
    for n, role in list(out.items()):  # a title a person chose wins over the rules' title
        if kept_titles and role[0] == "TITLE" and role == proposed.get(n) and _clean(lines[n]["text"]) not in kept_titles:
            out[n] = ("TEXT", "the kept roles name another title", True)
    return out, kept, gone


# ---- render
def _clean(text: str) -> str:
    return text.replace("\n", " ")


def _images(images: list[str | None]) -> str:
    return "".join(" " + (f"{IMAGE_ALT} {_clean(a)}]" if a else IMAGE_NO_TEXT) for a in images)


def _escaped(text: str) -> str:
    return "\\" + text if text.startswith(_ESCAPE_START) else text


def title_of(doc: dict[str, Any], roles: dict[int, Role], doc_id: str) -> tuple[str, str]:
    """The H1 and where it came from."""
    line = next((x for x in doc["lines"] if roles[x["n"]][0] == "TITLE"), None)
    if line is None:
        return doc_id, "none"
    source = {"property": "core_property", "header": "header", "footer": "footer", "textbox": "textbox"}.get(
        line["where"], "title_style" if line["heading_level"] == 0 else "body_line")
    return _clean(line["text"]), source


def render(doc: dict[str, Any], roles: dict[int, Role], doc_id: str, fields: dict[str, str]) -> str:
    """The unified document. The header block's classification fields are the given values or
    'not stated'; nothing is inferred into them."""
    title, _ = title_of(doc, roles, doc_id)
    f = {k: fields.get(k) or NOT_STATED for k in ("kind", "area", "audience", "owner", "status",
                                                  "reviewed", "review_by", "migrated",
                                                  "english_title", "english_summary")}
    src = doc["source"]
    out = [f"# {title}",
           f"Document: {doc_id}   Kind: {f['kind']}   Area: {f['area']}",
           f"Audience: {f['audience']}   Owner: {f['owner']}   Status: {f['status']}",
           (f"Reviewed: {f['reviewed']}   Review by: {f['review_by']}   Source: {_clean(src['name'])}, "
            f"sha256 {src['sha256']}, migrated {f['migrated']}"),
           f"English title: {f['english_title']}",
           f"English summary: {f['english_summary']}"]
    lines = doc["lines"]
    for line in lines:
        if line["where"] in ("property", "header", "footer") and roles[line["n"]][0] != "TITLE":
            label = {"property": f"Property {line['name']}:", "header": "Header:",
                     "footer": "Footer:"}[line["where"]]
            out.append(f"{label} {_clean(line['text'])}")
    out.append("")
    has_sections = any(roles[x["n"]][0] == "SECTION" for x in lines)
    in_section, section_level = False, None
    for line in lines:
        role = roles[line["n"]][0]
        if role == "TITLE" or line["where"] in ("property", "header", "footer"):
            continue
        marks = "".join(f" [^{k}]" for k in line["notes"])
        if line["kind"] == "tbl":
            out += _table(line, role)
            if marks:
                out += [marks.strip(), ""]
            continue
        label = line["num_label"]
        lab = "-" if label == "" else (label or "")
        body = " ".join(x for x in (lab, _clean(line["text"]), _images(line["images"]).strip()) if x)
        if line["where"] in ("footnote", "endnote"):
            first = line is next(x for x in lines if x.get("note") == line["note"])
            out += [(f"[^{line['note']}]: " if first else "") + body, ""]
        elif role == "SECTION":
            out += [f"## {body}", ""]
            in_section, section_level = True, _level(line)
        elif role == "PROC":
            # under the section before it, unless both are headings of the same level
            level = _level(line)
            nested = has_sections and in_section and (level is None or section_level is None or level > section_level)
            out += [("### " if nested else "## ") + body, ""]
        elif role in ("PRE_LABEL", "STEP_LABEL"):
            out += [f"#### {body}", ""]
        elif role == "SUB":
            out += ["   " + _escaped(body) + marks, ""]
        else:
            out += [_escaped(body) + marks, ""]
    return "\n".join(out).rstrip("\n") + "\n"


def _level(line: dict[str, Any]) -> int | None:
    """The author's heading level (style or outline), None when the heading was inferred."""
    if line["heading_level"] is not None:
        return int(line["heading_level"])
    return int(line["outline"]) + 1 if line["outline"] is not None else None


def _cell(text: str, images: list[str | None], pipe: bool = True) -> str:
    cell = (_clean(text) + _images(images)).strip()
    return cell.replace("|", "\\|") if pipe else cell


def _table(line: dict[str, Any], role: str) -> list[str]:
    out: list[str] = []
    cells = [[(c, line["cell_images"][r][i]) for i, c in enumerate(row)] for r, row in enumerate(line["rows"])]
    if role in ("T_LAYOUT", "T_BOX"):  # unwrapped to text in reading order
        for row in cells:
            for text, images in row:
                if cell := _cell(text, images, pipe=False):
                    out += [_escaped(cell), ""]
        return out
    for row in cells:
        out.append("| " + " | ".join(_cell(t, i) for t, i in row) + " |")
        if role == "T_STEPS":
            out.append("")  # one row, one paragraph: the chunker never cuts inside a row
    return [*out, ""] if out and out[-1] else out


# ---- the word check
def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text)


def source_words(doc: dict[str, Any], roles: dict[int, Role]) -> list[tuple[str, int]]:
    """(word, line number) for every word the unified document must hold, in order: carried
    header lines first, then the body. Computed list labels count as words of their line."""
    marginal: list[tuple[str, int]] = []
    body: list[tuple[str, int]] = []
    for line in doc["lines"]:
        if roles[line["n"]][0] == "TITLE":
            continue
        if line["kind"] == "tbl":
            parts = [p for r, row in enumerate(line["rows"]) for i, c in enumerate(row)
                     for p in [c, *(a or "" for a in line["cell_images"][r][i])]]
        else:
            parts = [line.get("name") or "", line["num_label"] or "", line["text"], *(a or "" for a in line["images"])]
        words = [(w, line["n"]) for p in parts for w in _tokens(p)]
        (marginal if line["where"] in ("property", "header", "footer") else body).extend(words)
    return marginal + body


def document_words(markdown: str) -> tuple[str, list[tuple[str, int]], list[int], str | None]:
    """(H1 text, (word, Markdown line number) after the closed scaffolding is removed, header
    block lines out of form, sha256 named in the Source field)."""
    md = markdown.split("\n")
    problems: list[int] = []
    title = md[0][2:] if md and md[0].startswith("# ") else ""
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
            words += [(w, i + 1) for w in _tokens(m.group("rest"))]
        i += 1
    for number in range(i, len(md)):
        text = md[number].replace(IMAGE_NO_TEXT, " ").replace(IMAGE_ALT, " ")
        words += [(w, number + 1) for w in _tokens(_NOTE_MARK.sub(" ", text))]
    return title, words, problems, sha


def word_check(markdown: str, md_name: str, doc: dict[str, Any], roles: dict[int, Role]) -> dict[str, Any]:
    """Counts and line numbers only: missing words by source line, extra words by Markdown
    line. A moved word shows as one missing and one extra."""
    title, got, problems, sha = document_words(markdown)
    doc_id = md_name.removesuffix(".md")
    want = source_words(doc, roles)
    if title != title_of(doc, roles, doc_id)[0]:
        problems.append(1)
    if not markdown.startswith(f"# {title}\nDocument: {doc_id}   "):
        problems.append(2)
    if sha != doc["source"]["sha256"]:
        problems.append(4)
    missing: list[int] = []
    extra: list[int] = []
    a, b = [w for w, _ in want], [w for w, _ in got]
    if a != b:
        for op, i1, i2, j1, j2 in SequenceMatcher(a=a, b=b, autojunk=False).get_opcodes():
            if op in ("delete", "replace"):
                missing += [want[k][1] for k in range(i1, i2)]
            if op in ("insert", "replace"):
                extra += [got[k][1] for k in range(j1, j2)]
    return {"file": md_name, "result": "pass" if not (missing or extra or problems) else "fail",
            "source_words": len(a), "document_words": len(b), "missing": len(missing), "extra": len(extra),
            "missing_at_source_lines": sorted(set(missing))[:50], "extra_at_markdown_lines": sorted(set(extra))[:50],
            "header_block_problems_at_markdown_lines": sorted(set(problems))}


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
           neighbours: list[dict[str, Any]]) -> dict[str, Any]:
    """Counts, rule names and line numbers only; never document text."""
    lines = doc["lines"]
    counts = doc["counts"]
    _, title_source = title_of(doc, roles, doc_id)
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
        "unknown_elements": bool(counts["unknown_elements"] or counts["unknown_number_formats"]),
        "word_check_failed": check["result"] != "pass",
    }
    return {
        "document": doc_id, "source_sha256": doc["source"]["sha256"], "title_source": title_source,
        "headings": {"explicit": len(heads) - len(inferred_heads), "inferred": len(inferred_heads),
                     "inferred_at_lines": inferred_heads},
        "roles": dict(sorted(Counter(r[0] for r in roles.values()).items())),
        "rules": dict(sorted(Counter(f"{'explicit' if r[2] else 'inferred'}: {r[1]}" for r in roles.values()).items())),
        "images": counts["images"], "image_only_lines": image_only,
        "tracked_changes": counts["tracked_changes"], "comments": counts["dropped"].get("comments", 0),
        "dropped": counts["dropped"], "read": counts["read"],
        "unknown_elements": counts["unknown_elements"], "unknown_number_formats": counts["unknown_number_formats"],
        "right_to_left_lines": sum(1 for x in lines if x["kind"] == "p" and x["rtl"]),
        "steps_outside_a_procedure_at_lines": loose_steps,
        "near_duplicates": neighbours,
        "word_check": {k: check[k] for k in ("result", "source_words", "document_words", "missing", "extra")},
        "needs_person": any(reasons.values()),
        "needs_person_because": sorted(k for k, v in reasons.items() if v),
    }
