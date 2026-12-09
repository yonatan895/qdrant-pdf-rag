#!/usr/bin/env python3
"""Build the generated pages of the project site, and check a built site.

Standard library only: it runs in the docs build environment
(site-src/reference/requirements.docs.lock.txt), which holds no product
dependency, and it imports nothing from the mainframe_rag package.

    site_build.py build --repo DIR --root DIR --commit SHA --date YYYY-MM-DD
    site_build.py check --root DIR

build writes, into the site root, the pages that are read from the
repository's own files at build time and are never committed:

- decisions.html from docs/adr/ (number, title, status, one-sentence decision);
- settings.html from scripts/airgap/operator_keys.py (the operator key registry);
- api.html from src/mainframe_rag/agent/app.py, read as source with ast
  (the docs build cannot import the application: FastAPI is not installed
  there), cross-checked against tests/fixtures/openapi-chat-body.json;
- releases.html from docs/release-notes.md;

and it stamps the hand-written pages copied from site/ with the shared
header, the shared footer (commit and commit date) and, on the evaluation
page, the results table from site/data/results.json. Every page is built in
memory first: a missing or unreadable source fails the build with a fixed
message and writes nothing. Output depends only on the inputs and the
commit, so two builds of one commit are byte-identical.

check walks a built site: every internal link and anchor resolves, every
asset exists, no page or stylesheet loads anything from another origin, our
own pages are well-formed, and it prints the weight of each page.
"""

from __future__ import annotations

import argparse
import ast
import html
import importlib.util
import json
import posixpath
import re
import shutil
import sys
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit

REPO_URL = "https://github.com/yonatan895/qdrant-pdf-rag"
GENERATED = ("decisions.html", "settings.html", "api.html", "releases.html")
# Pages are listed in reading order; a sub-page names its section.
NAV = (
    ("home", "index.html", "Overview"),
    ("how", "architecture.html", "How it works"),
    ("deploy", "deploy.html", "Deploy and operate"),
    ("evaluation", "evaluation.html", "Evaluation"),
    ("engineering", "engineering.html", "Engineering"),
    ("reference", "reference.html", "Reference"),
)
REFERENCE_PAGES = (
    ("decisions", "decisions.html", "Decisions"),
    ("settings", "settings.html", "Operator settings"),
    ("api", "api.html", "HTTP API"),
    ("releases", "releases.html", "Release notes"),
    ("python", "reference/index.html", "Python API"),
)
SECTION_OF = {page: "reference" for page, _, _ in REFERENCE_PAGES}
MARKERS = ("header", "footer", "results")
VOID = frozenset(["area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"])


class SiteError(Exception):
    """A fixed, source-naming message; the build fails and writes nothing."""


def esc(text: object) -> str:
    return html.escape(str(text), quote=True)


# --------------------------------------------------------------------------- references

_ISSUE_URL = re.compile(r"https://github\.com/[^/\s]+/[^/\s]+/(?:issues|pull)/\d+[^\s)]*")
_GH_REF = re.compile(r"\s*\bGH#\d+\b")
# A parenthesis that holds a reference is an aside about tracking: it goes whole, so no
# clause is left without its object ("(a release that contains #N)").
_PAREN_WITH_REF = re.compile(r"\s*\([^()]*?(?<![\w/&])`?#\d{2,}\b[^()]*\)")
_POSSESSIVE_REF = re.compile(r"\b(?:issues?|PR)\s+`?#\d{2,}`?'s\b")
_BARE_REF = re.compile(r"(?:\b(?:issues?|PR)\s+)?`?(?<![\w/&])#\d{2,}\b`?(?:'s)?")


def strip_refs(text: str) -> str:
    """Drop issue and pull-request references from generated text: the public
    pages describe behaviour and point to decision records and files."""
    text = re.sub(r"\[([^\]]*)\]\(" + _ISSUE_URL.pattern + r"\)", r"\1", text)
    text = _ISSUE_URL.sub("", text)
    text = _GH_REF.sub("", text)
    text = _PAREN_WITH_REF.sub("", text)
    text = _POSSESSIVE_REF.sub("the", text)
    text = _BARE_REF.sub("", text)
    text = re.sub(r"\(\s*[,;]?\s*\)", "", text)
    return re.sub(r"[ \t]{2,}", " ", text)


# --------------------------------------------------------------------------- inline markdown

_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_STRONG = re.compile(r"\*\*(.+?)\*\*")
_EM = re.compile(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])")


def repo_link(target: str, source: str, commit: str) -> str | None:
    """A Markdown link target written in repository file *source*, as a URL a
    reader can follow: absolute URLs stay, repository paths go to the source
    viewer at the build commit, issue links are dropped (None)."""
    if _ISSUE_URL.fullmatch(target):
        return None
    if re.match(r"^[a-z]+:", target):
        return target
    path, _, frag = target.partition("#")
    if not path:
        path = source
    else:
        path = posixpath.normpath(posixpath.join(posixpath.dirname(source), path))
    if path.startswith(".."):
        return None
    url = f"{REPO_URL}/blob/{commit}/{path}"
    return url + (f"#{frag}" if frag else "")


def inline(text: str, source: str = "", commit: str = "", links: bool = True) -> str:
    """Render inline Markdown (code spans, links, strong, emphasis) to HTML.
    Everything else is escaped text."""
    parts = re.split(r"(`+[^`]*?`+)", text)
    out: list[str] = []
    for part in parts:
        if part.startswith("`") and part.endswith("`") and len(part) > 1:
            out.append(f"<code>{esc(part.strip('`').strip())}</code>")
            continue
        pieces: list[str] = []
        last = 0
        for m in _LINK.finditer(part):
            pieces.append(_emphasis(esc(part[last:m.start()])))
            label = _emphasis(esc(m.group(1)))
            url = repo_link(m.group(2), source, commit) if links else None
            pieces.append(f'<a href="{esc(url)}">{label}</a>' if url else label)
            last = m.end()
        pieces.append(_emphasis(esc(part[last:])))
        out.append("".join(pieces))
    return "".join(out)


def _emphasis(escaped: str) -> str:
    escaped = _STRONG.sub(r"<strong>\1</strong>", escaped)
    return _EM.sub(r"<em>\1</em>", escaped)


def plain(text: str) -> str:
    """Inline Markdown reduced to its words (links keep their label)."""
    text = _LINK.sub(r"\1", text)
    return text.replace("**", "")


# --------------------------------------------------------------------------- block markdown

_HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
_ITEM = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
_TABLE_SEP = re.compile(r"^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)*\|?\s*$")


def markdown(text: str, source: str, commit: str, shift: int = 0) -> str:
    """A small, escaping Markdown renderer: headings, paragraphs, nested
    lists, fenced code, tables and block quotes. Raw HTML is shown as text."""
    return "\n".join(_blocks(text.split("\n"), source, commit, shift))


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _blocks(lines: list[str], source: str, commit: str, shift: int) -> list[str]:
    out: list[str] = []
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            i += 1
            continue
        if stripped.startswith("```"):
            fence = stripped[:3]
            body: list[str] = []
            base = _indent(line)
            i += 1
            while i < n and not lines[i].strip().startswith(fence):
                body.append(lines[i][base:] if lines[i][:base].strip() == "" else lines[i])
                i += 1
            i += 1
            out.append(f"<pre><code>{esc(chr(10).join(body))}</code></pre>")
            continue
        heading = _HEADING.match(stripped)
        if heading:
            level = min(6, len(heading.group(1)) + shift)
            out.append(f"<h{level}>{inline(heading.group(2), source, commit)}</h{level}>")
            i += 1
            continue
        if stripped.startswith("|") and i + 1 < n and _TABLE_SEP.match(lines[i + 1]):
            rows: list[list[str]] = []
            while i < n and lines[i].strip().startswith("|"):
                if not _TABLE_SEP.match(lines[i]):
                    rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            head, *body_rows = rows
            cells = "".join(f'<th scope="col">{inline(c, source, commit)}</th>' for c in head)
            trs = "".join(
                "<tr>" + "".join(f"<td>{inline(c, source, commit)}</td>" for c in row) + "</tr>"
                for row in body_rows
            )
            out.append(f'<div class="tablewrap"><table><thead><tr>{cells}</tr></thead><tbody>{trs}</tbody></table></div>')
            continue
        if stripped.startswith(">"):
            quote: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                quote.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            out.append("<blockquote>" + "\n".join(_blocks(quote, source, commit, shift)) + "</blockquote>")
            continue
        item = _ITEM.match(line)
        if item:
            i = _list(lines, i, out, source, commit, shift)
            continue
        para: list[str] = []
        while i < n and lines[i].strip() and not _starts_block(lines, i):
            para.append(lines[i].strip())
            i += 1
        out.append(f"<p>{inline(' '.join(para), source, commit)}</p>")
    return out


def _starts_block(lines: list[str], i: int) -> bool:
    s = lines[i].strip()
    return bool(
        s.startswith(("```", ">")) or _HEADING.match(s) or _ITEM.match(lines[i])
        or (s.startswith("|") and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1]))
    )


def _list(lines: list[str], i: int, out: list[str], source: str, commit: str, shift: int) -> int:
    first = _ITEM.match(lines[i])
    assert first is not None
    base = len(first.group(1))
    ordered = first.group(2)[0].isdigit()
    items: list[list[str]] = []
    n = len(lines)
    while i < n:
        m = _ITEM.match(lines[i])
        if m and len(m.group(1)) == base and m.group(2)[0].isdigit() == ordered:
            width = len(m.group(1)) + len(m.group(2)) + 1
            items.append([" " * width + m.group(3)])
            i += 1
            continue
        if not lines[i].strip():
            nxt = i + 1
            while nxt < n and not lines[nxt].strip():
                nxt += 1
            if nxt < n and _indent(lines[nxt]) > base:
                items[-1].extend(lines[i:nxt])
                i = nxt
                continue
            break
        if _indent(lines[i]) > base or not _starts_block(lines, i):
            if _indent(lines[i]) <= base and _ITEM.match(lines[i]):
                break
            items[-1].append(lines[i])
            i += 1
            continue
        break
    tag = "ol" if ordered else "ul"
    rendered: list[str] = []
    for body in items:
        depth = min(_indent(x) for x in body if x.strip())
        inner = _blocks([x[depth:] if len(x) >= depth else x.strip() for x in body], source, commit, shift)
        if len(inner) == 1 and inner[0].startswith("<p>") and inner[0].endswith("</p>"):
            inner = [inner[0][3:-4]]
        elif inner and inner[0].startswith("<p>") and inner[0].endswith("</p>") and not any(
            b.startswith("<p>") for b in inner[1:]
        ):
            inner[0] = inner[0][3:-4]
        rendered.append("<li>" + "\n".join(inner) + "</li>")
    out.append(f"<{tag}>" + "".join(rendered) + f"</{tag}>")
    return i


# --------------------------------------------------------------------------- page shell


def header(page: str) -> str:
    section = SECTION_OF.get(page, page)
    links = []
    for pid, href, label in NAV:
        current = ' aria-current="page"' if pid == page else (' aria-current="true"' if pid == section else "")
        links.append(f'<li><a href="{href}"{current}>{label}</a></li>')
    sub = ""
    if section == "reference":
        items = []
        for pid, href, label in REFERENCE_PAGES:
            current = ' aria-current="page"' if pid == page else ""
            items.append(f'<li><a href="{href}"{current}>{label}</a></li>')
        sub = f'\n<nav class="subnav wrap" aria-label="Reference"><ul>{"".join(items)}</ul></nav>'
    return (
        '<header class="site"><div class="wrap bar">\n'
        '<a class="brand" href="index.html"><svg class="mark" viewBox="0 0 24 24" aria-hidden="true" focusable="false">'
        '<rect x="3" y="4" width="18" height="4" rx="1"/><rect x="3" y="10" width="18" height="4" rx="1"/>'
        '<rect x="3" y="16" width="11" height="4" rx="1"/></svg><span>Mainframe RAG</span></a>\n'
        f'<nav class="primary" aria-label="Primary"><ul>{"".join(links)}</ul></nav>\n'
        '<button class="theme" type="button" hidden aria-live="polite">Theme: system</button>\n'
        f"</div>{sub}</header>"
    )


def footer(stamp: str) -> str:
    return (
        '<footer class="site"><div class="wrap">\n'
        f'<p class="stamp">{stamp}</p>\n'
        f'<p><a href="{REPO_URL}">Source repository</a> &middot; '
        f'<a href="{REPO_URL}/blob/main/docs/licensing.md">Licensing</a> &middot; '
        '<a href="data/results.json">Results data (JSON)</a></p>\n'
        "<p>Repository code is licensed under Apache-2.0. No vendor manual text, documents or answers from real "
        "manuals appear on this site; product names appear nominatively. No cookies, no analytics, nothing loaded "
        "from another site. These pages store only your theme choice; the Python reference&rsquo;s search also keeps "
        "your last search terms in the browser until the next page, to highlight them there.</p>\n"
        "</div></footer>"
    )


def stamp(commit: str, date: str) -> str:
    return (
        f'Built from commit <a href="{REPO_URL}/commit/{esc(commit)}"><code>{esc(commit[:12])}</code></a> '
        f"of {esc(date)} (commit date)."
    )


UNSTAMPED = "Built from the repository&rsquo;s main branch."


def page(page_id: str, title: str, description: str, body: str, stamp_html: str) -> str:
    return (
        "<!doctype html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{esc(title)} - Mainframe RAG</title>\n"
        f'<meta name="description" content="{esc(description)}">\n'
        '<meta name="color-scheme" content="light dark">\n'
        '<link rel="stylesheet" href="css/site.css">\n<script src="js/site.js"></script>\n</head>\n'
        f'<body data-page="{page_id}">\n<a class="skip" href="#main">Skip to content</a>\n'
        f"<!-- header:start -->\n{header(page_id)}\n<!-- header:end -->\n"
        f'<main id="main" class="wrap">\n{body}\n</main>\n'
        f"<!-- footer:start -->\n{footer(stamp_html)}\n<!-- footer:end -->\n</body>\n</html>\n"
    )


def generated_note(sources: str, commit: str, date: str) -> str:
    return (
        f'<p class="generated">Generated at build time from {sources} at commit '
        f'<a href="{REPO_URL}/tree/{esc(commit)}"><code>{esc(commit[:12])}</code></a> ({esc(date)}). '
        "It is never edited by hand.</p>"
    )


def replace_marker(text: str, name: str, content: str, where: str) -> str:
    pattern = re.compile(rf"(<!-- {name}:start -->\n).*?(\n<!-- {name}:end -->)", re.DOTALL)
    if not pattern.search(text):
        raise SiteError(f"{where} has no {name} markers")
    return pattern.sub(lambda m: m.group(1) + content + m.group(2), text, count=1)


# --------------------------------------------------------------------------- decision records


@dataclass(frozen=True)
class Decision:
    number: str
    title: str
    path: str
    status: str
    decision: str


def first_sentence(text: str, limit: int = 320) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    depth = 0
    code = False
    for idx, ch in enumerate(text):
        if ch == "`":
            code = not code
        elif code:
            continue
        elif ch in "([":
            depth += 1
        elif ch in ")]":
            depth = max(0, depth - 1)
        elif ch == "." and depth == 0 and (idx + 1 == len(text) or text[idx + 1] == " "):
            word = text[:idx].rsplit(" ", 1)[-1].lower()
            if word in ("e.g", "i.e", "etc", "vs", "cf", "no") or re.fullmatch(r"[a-z]|\d+|§\d+", word):
                continue
            text = text[: idx + 1]
            break
    if len(text) > limit:
        text = text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + " …"
    return text


def _bullet(lines: list[str], name: str) -> list[str] | None:
    """The lines of a top-level `- **Name:**` bullet: its own text, then every
    indented or blank line up to the next top-level line. A record may qualify the
    label after the bold, `- **Name** (a qualifier, over one or more lines):`; the
    qualifier is not part of the text."""
    for i, line in enumerate(lines):
        m = re.match(rf"^- \*\*{name}(?: \([^)]*\))?:\*\*\s*(.*)$", line)
        last = i
        if not m and re.match(rf"^- \*\*{name}\*\* \(", line):
            head = line
            while "):" not in head and last + 1 < len(lines) and lines[last + 1].startswith(" "):
                last += 1
                head += " " + lines[last].strip()
            m = re.match(rf"^- \*\*{name}\*\* \(.*?\):\s*(.*)$", head)
        if not m:
            continue
        block = [m.group(1)]
        for nxt in lines[last + 1:]:
            if nxt.strip() and not nxt.startswith(" "):
                break
            block.append(nxt)
        return block
    return None


def _section(lines: list[str], name: str) -> list[str] | None:
    for i, line in enumerate(lines):
        if re.match(rf"^##\s+{name}\s*$", line):
            block = []
            for nxt in lines[i + 1:]:
                if nxt.startswith("## "):
                    break
                block.append(nxt)
            return block
    return None


def _summary(block: list[str] | None, points: str = "Decided points") -> str | None:
    """One sentence for a Status or Decision block: the first sentence of its
    first paragraph, or, when it opens a list of bold-titled points, the
    titles of the first points."""
    if not block:
        return None
    content = [line for line in block if line.strip()]
    if not content:
        return None
    first = _ITEM.match(content[0])
    if first and first.group(3).startswith("**"):
        base = len(first.group(1))
        items: list[str] = []
        for line in block:
            item = _ITEM.match(line)
            if item and len(item.group(1)) == base:
                items.append(item.group(3))
            elif items and line.strip() and _indent(line) > base and len(items[-1]) < 400:
                items[-1] += " " + line.strip()
        titles = []
        for text in items:
            title = re.match(r"\*\*(.+?)\*\*", text)
            if title:
                titles.append(re.sub(r"\s+", " ", title.group(1)).strip().rstrip(".:"))
        shown = "; ".join(titles[:4]) + (f"; and {len(titles) - 4} more" if len(titles) > 4 else "")
        return f"{points}: {shown}."
    para: list[str] = []
    for line in block:
        if not line.strip():
            if para:
                break
            continue
        para.append(re.sub(r"^\s*(?:[-*+]|\d+[.)])\s+", "", line))
    return " ".join(p.strip() for p in para) or None


def read_decisions(repo: Path) -> list[Decision]:
    adr_dir = repo / "docs" / "adr"
    files = sorted(adr_dir.glob("[0-9][0-9][0-9][0-9]-*.md")) if adr_dir.is_dir() else []
    files = [f for f in files if not f.name.startswith("0000-")]
    if not files:
        raise SiteError("docs/adr/ holds no decision records")
    out = []
    for path in files:
        rel = f"docs/adr/{path.name}"
        lines = path.read_text(encoding="utf-8").split("\n")
        m = re.match(r"^# ADR-(\d{4}):\s*(.+?)\s*$", lines[0])
        status = _summary(_bullet(lines, "Status"))
        # A record that is still proposed may hold decided and undecided points: no claim either way.
        points = "Points" if (status or "").lstrip().lower().startswith("proposed") else "Decided points"
        decision = (_summary(_bullet(lines, "Decision"), points)
                    or _summary(_section(lines, "Decision"), points))
        if not m or not status or not decision:
            raise SiteError(f"{rel} has no title, Status or Decision")
        out.append(Decision(
            m.group(1), plain(m.group(2)), rel,
            first_sentence(strip_refs(plain(status)), 220),
            first_sentence(strip_refs(plain(decision)), 360),
        ))
    return out


def decisions_page(repo: Path, commit: str, date: str, stamp_html: str) -> str:
    rows = []
    for d in read_decisions(repo):
        rows.append(
            f'<tr id="adr-{d.number}"><th scope="row">ADR-{d.number}</th>'
            f'<td><a href="{REPO_URL}/blob/{esc(commit)}/{esc(d.path)}">{inline(d.title, links=False)}</a></td>'
            f"<td>{inline(d.status, links=False)}</td><td>{inline(d.decision, links=False)}</td></tr>"
        )
    body = (
        "<h1>Decisions</h1>\n"
        '<p class="lede">Each significant design decision is an architecture decision record (ADR) in '
        "<code>docs/adr/</code>. This index shows the first sentence of each record&rsquo;s status and of its "
        "decision (for a record that decides a numbered list of points, the titles of its first points). The "
        "record itself holds the context, the options and the consequences.</p>\n"
        + generated_note("<code>docs/adr/</code>", commit, date)
        + '\n<div class="tablewrap"><table class="decisions stack"><thead><tr><th scope="col">Record</th>'
        '<th scope="col">Title</th><th scope="col">Status</th><th scope="col">Decision</th>'
        "</tr></thead><tbody>\n" + "\n".join(rows) + "\n</tbody></table></div>\n"
        '<p>Where a decision ships its feature off by default, the <a href="settings.html">operator settings</a> '
        "page shows the switch and its default.</p>"
    )
    return page("decisions", "Decisions", "Index of the architecture decision records.", body, stamp_html)


# --------------------------------------------------------------------------- release notes


def releases_page(repo: Path, commit: str, date: str, stamp_html: str) -> str:
    path = repo / "docs" / "release-notes.md"
    if not path.is_file():
        raise SiteError("docs/release-notes.md is missing")
    text = path.read_text(encoding="utf-8")
    _, sep, entries = text.partition("\n## Entries\n")
    if not sep:
        raise SiteError("docs/release-notes.md has no Entries section")
    chunks = re.split(r"(?m)^## ", entries)
    sections = []
    for chunk in chunks[1:]:
        title, _, body = chunk.partition("\n")
        title = strip_refs(title).strip()
        m = re.match(r"^(\d{4}-\d{2}-\d{2})\s+(.*)$", title)
        if not m:
            raise SiteError("docs/release-notes.md has an entry without a date")
        slug = "r-" + m.group(1) + "-" + re.sub(r"[^a-z0-9]+", "-", m.group(2).lower()).strip("-")[:60]
        sections.append((slug, m.group(1), m.group(2), markdown(strip_refs(body), "docs/release-notes.md", commit, shift=1)))
    if not sections:
        raise SiteError("docs/release-notes.md has no entries")
    sections.reverse()
    seen: dict[str, int] = {}
    toc, parts = [], []
    for slug, day, title, body in sections:
        seen[slug] = seen.get(slug, 0) + 1
        if seen[slug] > 1:
            slug = f"{slug}-{seen[slug]}"
        toc.append(f'<li><a href="#{slug}"><time datetime="{day}">{day}</time> {inline(title, links=False)}</a></li>')
        parts.append(
            f'<section class="release" id="{slug}" aria-labelledby="{slug}-h">'
            f'<h2 id="{slug}-h"><time datetime="{day}">{day}</time> {inline(title, links=False)}</h2>\n{body}</section>'
        )
    body = (
        "<h1>Release notes</h1>\n"
        '<p class="lede">Changes an operator or the air-gapped fork&rsquo;s maintainer acts on: removed or renamed '
        "keys and tasks, new defaults, new refusals. Newest first. Links open the repository files at the commit "
        "this page was built from.</p>\n"
        + generated_note("<code>docs/release-notes.md</code>", commit, date)
        + '\n<nav class="toc" aria-label="Entries"><ol>' + "".join(toc) + "</ol></nav>\n" + "\n".join(parts)
    )
    return page("releases", "Release notes", "Operator-facing release notes, newest first.", body, stamp_html)


# --------------------------------------------------------------------------- operator settings


def load_registry(repo: Path):
    path = repo / "scripts" / "airgap" / "operator_keys.py"
    if not path.is_file():
        raise SiteError("scripts/airgap/operator_keys.py is missing")
    spec = importlib.util.spec_from_file_location("_site_operator_keys", path)
    if spec is None or spec.loader is None:
        raise SiteError("scripts/airgap/operator_keys.py cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    added = str(path.parent) not in sys.path
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise SiteError("scripts/airgap/operator_keys.py cannot be loaded") from exc
    finally:
        if added and str(path.parent) in sys.path:
            sys.path.remove(str(path.parent))
    keys = getattr(module, "OPERATOR_KEYS", None)
    sections = getattr(module, "SECTIONS", None)
    if not keys or not sections:
        raise SiteError("scripts/airgap/operator_keys.py has no OPERATOR_KEYS")
    return keys, sections


# Sections whose keys remain only until a recorded retirement is carried out: none today.
RETIRING: dict[str, str] = {}


def _value(value: object) -> str:
    if value is None:
        return '<span class="muted">none</span>'
    if isinstance(value, bool):
        return f"<code>{'true' if value else 'false'}</code>"
    if value == "":
        return '<span class="muted">empty</span>'
    return f"<code>{esc(value)}</code>"


def _range(key) -> str:
    if key.allowed_values:
        return " ".join(f"<code>{esc(v)}</code>" for v in key.allowed_values)
    if key.min_value is not None or key.max_value is not None:
        low = "" if key.min_value is None else esc(key.min_value)
        high = "" if key.max_value is None else esc(key.max_value)
        return f"<code>{low}</code> to <code>{high}</code>" if low and high else (
            f"at least <code>{low}</code>" if low else f"at most <code>{high}</code>")
    return ""


def settings_page(repo: Path, commit: str, date: str, stamp_html: str) -> str:
    keys, sections = load_registry(repo)
    by_section: dict[str, list] = {}
    for key in keys:
        by_section.setdefault(key.section, []).append(key)
    order = [s for s in sections if s in by_section] + sorted(s for s in by_section if s not in sections)
    toc, parts = [], []
    for number, section in enumerate(order, 1):
        sid = f"s{number}"
        toc.append(f'<li><a href="#{sid}">{esc(section)}</a> <span class="muted">({len(by_section[section])})</span></li>')
        rows = []
        for key in by_section[section]:
            secret = key.key_type == "secret-ref" or bool(getattr(key, "sensitive", False))
            default = '<span class="muted">not shown</span>' if secret else _value(key.default)
            flags = []
            if key.required:
                flags.append("required")
            if key.ci_rehearsal_only:
                flags.append("CI rehearsal only")
            if key.deprecated:
                flags.append("deprecated")
            if secret:
                flags.append("names a Secret, never holds one")
            flag_html = "".join(f'<span class="tag">{esc(f)}</span>' for f in flags)
            # Two rows per key: the facts, then what it does across the full width.
            rows.append(
                f'<tr id="{esc(key.name)}" class="key"><th scope="row"><code>{esc(key.name)}</code>{flag_html}</th>'
                f"<td>{esc(key.key_type)}</td><td>{default}</td><td>{_range(key) or '&mdash;'}</td></tr>"
                f'<tr class="what"><td colspan="4">{inline(strip_refs(key.description), links=False)}</td></tr>'
            )
        note = f'<p class="callout">{esc(RETIRING[section])}</p>' if section in RETIRING else ""
        parts.append(
            f'<section id="{sid}" aria-labelledby="{sid}-h"><h2 id="{sid}-h">{esc(section)}</h2>{note}'
            '<div class="tablewrap"><table class="keys stack"><thead><tr><th scope="col">Key</th><th scope="col">Type</th>'
            '<th scope="col">Default</th><th scope="col">Range or choices</th>'
            "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div></section>"
        )
    body = (
        "<h1>Operator settings</h1>\n"
        '<p class="lede">Every key an operator may set in <code>airgap.env</code>, from the one registry the '
        "deployment scripts, the pre-flight validation and the chart mapping read. Validation refuses a value "
        "outside its range before anything reaches the cluster. An unset key keeps the default shown.</p>\n"
        + generated_note("<code>scripts/airgap/operator_keys.py</code> (which also reads "
                         "<code>scripts/airgap/tunables.py</code>)", commit, date)
        + f'\n<p>{len(keys)} keys in {len(order)} sections. Defaults are the registry&rsquo;s own literals; '
        "keys that name a Secret show no value.</p>\n"
        + '<nav class="toc" aria-label="Sections"><ol>' + "".join(toc) + "</ol></nav>\n" + "\n".join(parts)
    )
    return page("settings", "Operator settings", "Every operator key, its default, bounds and purpose.", body, stamp_html)


# --------------------------------------------------------------------------- HTTP API

APP = "src/mainframe_rag/agent/app.py"
FIXTURE = "tests/fixtures/openapi-chat-body.json"
# Routes that answer with a model the handler builds itself (response_model=None).
BODY_OF = {"/v1/answer": "AnswerResponse", "/v1/chat": "ChatCompletionsResponse",
           "/v1/chat/completions": "ChatCompletionsResponse"}
# Routes that parse their own JSON body; the request model is named here.
REQUEST_OF = {"/v1/chat": "ChatRequest", "/v1/chat/completions": "ChatRequest"}
SKIP_PARAMS = {"request", "response", "self"}


@dataclass(frozen=True)
class Field:
    name: str
    annotation: str
    default: str
    notes: str


def _comments_above(lines: list[str], lineno: int) -> str:
    notes: list[str] = []
    i = lineno - 2
    while i >= 0 and lines[i].strip().startswith("#"):
        notes.insert(0, lines[i].strip().lstrip("#").strip())
        i -= 1
    return " ".join(notes)


def _model_fields(cls: ast.ClassDef, classes: dict[str, ast.ClassDef], lines: list[str]) -> list[Field]:
    fields: list[Field] = []
    for base in cls.bases:
        if isinstance(base, ast.Name) and base.id in classes:
            fields.extend(_model_fields(classes[base.id], classes, lines))
    for node in cls.body:
        if not isinstance(node, ast.AnnAssign) or not isinstance(node.target, ast.Name):
            continue
        name = node.target.id
        if name.startswith("_") or name == "model_config":
            continue
        default = "required"
        notes = []
        value = node.value
        if value is not None:
            default = ast.unparse(value)
            if isinstance(value, ast.Call) and ast.unparse(value.func) in ("Field", "PrivateAttr"):
                default = "required"
                for kw in value.keywords:
                    if kw.arg == "default":
                        default = ast.unparse(kw.value)
                    elif kw.arg == "default_factory":
                        default = f"{ast.unparse(kw.value)}()"
                    elif kw.arg == "description" and isinstance(kw.value, ast.Constant):
                        notes.append(str(kw.value.value))
                    elif kw.arg in ("ge", "gt", "le", "lt", "min_length", "max_length"):
                        notes.append(f"{kw.arg} {ast.unparse(kw.value)}")
        comment = _comments_above(lines, node.lineno)
        if comment:
            notes.insert(0, comment)
        fields.append(Field(name, ast.unparse(node.annotation), default, strip_refs("; ".join(notes))))
    return fields


# Routes whose handler has no docstring: the owner document, its section and, where the
# route's entry there has one, a phrase from that entry. The build checks all three, so a
# moved or reworded owner fails the build instead of publishing a stale pointer.
ROUTE_OWNERS = {
    ("GET", "/healthz"): ("docs/agent.md", "1. Endpoints", "readiness"),
    ("POST", "/v1/search"): ("docs/agent.md", "1. Endpoints", "No LLM involved."),
    ("POST", "/v1/answer"): ("docs/agent.md", "1. Endpoints", ""),
}
# Routers the application includes, each with the reason its routes are not on the page: none today.
# An included router that is not named here fails the build.
INCLUDED_ROUTERS: dict[str, str] = {}
FRAMEWORK_ROUTES = (("openapi_url", "/openapi.json"), ("docs_url", "/docs"), ("redoc_url", "/redoc"))


def _parse(repo: Path, rel: str) -> tuple[ast.Module, list[str]]:
    path = repo / rel
    if not path.is_file():
        raise SiteError(f"{rel} is missing")
    source = path.read_text(encoding="utf-8")
    try:
        return ast.parse(source), source.split("\n")
    except SyntaxError as exc:
        raise SiteError(f"{rel} cannot be parsed") from exc


def _module_path(repo: Path, module: str) -> str:
    """The source file of a first-party module (a plain module or a package)."""
    base = "src/" + module.replace(".", "/")
    return base + "/__init__.py" if (repo / base / "__init__.py").is_file() else base + ".py"


def github_slug(heading: str) -> str:
    return re.sub(r"[^\w\- ]", "", heading.strip().lower()).replace(" ", "-")


def _owner(repo: Path, method: str, route_path: str) -> dict | None:
    entry = ROUTE_OWNERS.get((method, route_path))
    if entry is None:
        return None
    doc, heading, phrase = entry
    path = repo / doc
    if not path.is_file():
        raise SiteError(f"{doc} is missing")
    lines = path.read_text(encoding="utf-8").split("\n")
    if f"## {heading}" not in lines:
        raise SiteError(f"{doc} has no section {heading}")
    start = next((i for i, line in enumerate(lines) if line.startswith(f"- `{method} {route_path}")), None)
    if start is None:
        raise SiteError(f"{doc} does not describe {method} {route_path}")
    end = start + 1
    while end < len(lines) and lines[end].startswith("  "):
        end += 1
    text = " ".join(line.strip() for line in lines[start:end])
    if phrase and phrase not in text:
        raise SiteError(f"{doc} no longer says the phrase quoted for {method} {route_path}")
    return {"doc": doc, "heading": heading, "anchor": github_slug(heading), "phrase": phrase}


def read_api(repo: Path) -> tuple[list[dict], dict[str, tuple[list[Field], str]], dict]:
    if not (repo / APP).is_file():
        raise SiteError(f"{APP} is missing")
    tree, lines = _parse(repo, APP)
    classes = {n.name: n for n in tree.body if isinstance(n, ast.ClassDef)}
    imported: dict[str, tuple[str, str]] = {}
    for node in tree.body:
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("mainframe_rag."):
            for alias in node.names:
                imported[alias.asname or alias.name] = (node.module, alias.name)
    models: dict[str, tuple[list[Field], str]] = {}

    def model(name: str) -> None:
        if name in models:
            return
        if name in classes:
            models[name] = (_model_fields(classes[name], classes, lines), APP)
            return
        if name in imported:
            rel = _module_path(repo, imported[name][0])
            other, other_lines = _parse(repo, rel)
            other_classes = {n.name: n for n in other.body if isinstance(n, ast.ClassDef)}
            if imported[name][1] not in other_classes:
                raise SiteError(f"{rel} has no model named {imported[name][1]}")
            models[name] = (_model_fields(other_classes[imported[name][1]], other_classes, other_lines), rel)
            return
        raise SiteError(f"{APP} has no model named {name}")

    def _imported_model(name: str) -> bool:
        """A class defined in the first-party module the name is imported from."""
        if name not in imported:
            return False
        other, _ = _parse(repo, _module_path(repo, imported[name][0]))
        return any(isinstance(n, ast.ClassDef) and n.name == imported[name][1] for n in other.body)

    routes: list[dict] = []
    for node in tree.body:
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                    and isinstance(dec.func.value, ast.Name) and dec.func.value.id == "app"
                    and dec.func.attr in ("get", "post", "put", "patch", "delete")
                    and dec.args and isinstance(dec.args[0], ast.Constant)):
                continue
            method, route_path = dec.func.attr.upper(), str(dec.args[0].value)
            kwargs = {kw.arg: kw.value for kw in dec.keywords}
            response = kwargs.get("response_model")
            response_name = response.id if isinstance(response, ast.Name) and response.id in classes else None
            body_name = None
            params = []
            for arg in node.args.args + node.args.kwonlyargs:
                if arg.arg in SKIP_PARAMS:
                    continue
                ann = ast.unparse(arg.annotation) if arg.annotation else ""
                if ann in classes or _imported_model(ann):
                    body_name = ann
                else:
                    params.append((arg.arg, ann))
            doc = ast.get_docstring(node) or ""
            summary = strip_refs(re.sub(r"\s+", " ", doc.split("\n\n")[0]).strip())
            owner = None if summary else _owner(repo, method, route_path)
            if not summary and owner is None:
                raise SiteError(f"{APP} {method} {route_path} has no docstring and no owner entry")
            routes.append({
                "method": method, "path": route_path, "handler": node.name, "summary": summary, "owner": owner,
                "params": params,
                "request": body_name or REQUEST_OF.get(route_path),
                "response": response_name or BODY_OF.get(route_path),
            })
    if not routes:
        raise SiteError(f"{APP} declares no routes")
    for route in routes:
        for name in (route["request"], route["response"]):
            if name:
                model(name)
    fixture = repo / FIXTURE
    if not fixture.is_file():
        raise SiteError(f"{FIXTURE} is missing")
    try:
        published = set(json.loads(fixture.read_text(encoding="utf-8"))["schemas"]["ChatRequest"]["properties"])
    except (ValueError, KeyError, TypeError) as exc:
        raise SiteError(f"{FIXTURE} has no readable ChatRequest schema") from exc
    if {f.name for f in models.get("ChatRequest", ([], ""))[0]} != published:
        raise SiteError(f"{APP} ChatRequest and {FIXTURE} disagree")
    left_out = _left_out(repo, tree, imported)
    return routes, models, left_out


def _left_out(repo: Path, tree: ast.Module, imported: dict[str, tuple[str, str]]) -> dict:
    """What the application serves that the page does not list: included routers, and the
    framework's own schema and documentation routes unless the constructor turns them off."""
    routers = []
    framework = []
    for node in tree.body:
        call = node.value if isinstance(node, (ast.Expr, ast.Assign)) else None
        if not isinstance(call, ast.Call):
            continue
        func = ast.unparse(call.func)
        if func == "app.include_router" and call.args and isinstance(call.args[0], ast.Name):
            name = call.args[0].id
            if name not in INCLUDED_ROUTERS:
                raise SiteError(f"{APP} includes a router the API page does not describe: {name}")
            prefix, rel = "", ""
            if name in imported:
                rel = _module_path(repo, imported[name][0])
                other, _ = _parse(repo, rel)
                for item in other.body:
                    if (isinstance(item, ast.Assign) and isinstance(item.value, ast.Call)
                            and any(isinstance(t, ast.Name) and t.id == imported[name][1] for t in item.targets)):
                        for kw in item.value.keywords:
                            if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                                prefix = str(kw.value.value)
            routers.append({"name": name, "prefix": prefix, "module": rel, "why": INCLUDED_ROUTERS[name]})
        elif func == "FastAPI" and isinstance(node, ast.Assign) and any(
                isinstance(t, ast.Name) and t.id == "app" for t in node.targets):
            off = {kw.arg for kw in call.keywords if isinstance(kw.value, ast.Constant) and kw.value.value is None}
            framework = [path for arg, path in FRAMEWORK_ROUTES if arg not in off]
    return {"routers": routers, "framework": framework}


def _fields_table(fields: list[Field]) -> str:
    rows = []
    for f in fields:
        default = '<span class="muted">required</span>' if f.default == "required" else f"<code>{esc(f.default)}</code>"
        rows.append(
            f'<tr><th scope="row"><code>{esc(f.name)}</code></th><td><code>{esc(f.annotation)}</code></td>'
            f"<td>{default}</td><td>{inline(f.notes, links=False)}</td></tr>"
        )
    return ('<div class="tablewrap"><table class="fields"><thead><tr><th scope="col">Field</th><th scope="col">Type</th>'
            f'<th scope="col">Default</th><th scope="col">Notes</th></tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def _route_summary(route: dict, commit: str, short: bool) -> str:
    if route["summary"]:
        text = first_sentence(route["summary"], 160) if short else route["summary"]
        return inline(text, links=False)
    owner = route["owner"]
    link = (f'<a href="{REPO_URL}/blob/{esc(commit)}/{esc(owner["doc"])}#{esc(owner["anchor"])}">'
            f'{esc(owner["doc"])}, {esc(owner["heading"])}</a>')
    phrase = owner["phrase"]
    quote = (f'The owner says: &ldquo;{esc(phrase)}&rdquo;' + ("" if phrase.endswith(".") else ".") + " ") if phrase else ""
    return f'{quote}Described in {link}.' + ("" if short else " The handler has no docstring.")


def api_page(repo: Path, commit: str, date: str, stamp_html: str) -> str:
    routes, models, left_out = read_api(repo)
    index = "".join(
        f'<tr><td><span class="method">{r["method"]}</span></td><td><a href="#{_route_id(r)}"><code>{esc(r["path"])}</code></a></td>'
        f'<td>{_route_summary(r, commit, short=True)}</td></tr>'
        for r in routes
    )
    parts = []
    for r in routes:
        bits = [f'<h3 id="{_route_id(r)}"><span class="method">{r["method"]}</span> <code>{esc(r["path"])}</code></h3>',
                f"<p>{_route_summary(r, commit, short=False)}</p>"]
        if r["params"]:
            bits.append("<p>Parameters: " + ", ".join(
                f"<code>{esc(n)}</code>" + (f" (<code>{esc(a)}</code>)" if a else "") for n, a in r["params"]) + ".</p>")
        if r["request"]:
            bits.append(f'<p>Request body: <a href="#m-{esc(r["request"])}"><code>{esc(r["request"])}</code></a>.</p>')
        if r["response"]:
            bits.append(f'<p>Response body (JSON): <a href="#m-{esc(r["response"])}"><code>{esc(r["response"])}</code></a>.</p>')
        parts.append("\n".join(bits))
    model_parts = "".join(
        f'<h3 id="m-{esc(name)}"><code>{esc(name)}</code></h3>'
        + (f'<p class="muted">Defined in <code>{esc(where)}</code>.</p>' if where != APP else "")
        + _fields_table(fields)
        for name, (fields, where) in sorted(models.items())
    )
    not_listed = [
        f'<li>Routes under <code>{esc(r["prefix"] or "/")}</code>, added with <code>app.include_router</code> from '
        f'<code>{esc(r["module"] or APP)}</code>: {r["why"]}.</li>'
        for r in left_out["routers"]
    ]
    if left_out["framework"]:
        not_listed.append("<li>The web framework&rsquo;s own schema and documentation routes: "
                          + ", ".join(f"<code>{esc(p)}</code>" for p in left_out["framework"]) + ".</li>")
    not_listed.append("<li>Other programs in the repository that serve HTTP, such as the answer-feedback service "
                      "and the MCP servers. They are separate services, not the agent.</li>")
    body = (
        "<h1>HTTP API</h1>\n"
        '<p class="lede">The agent&rsquo;s routes, their parameters and their JSON bodies. Every JSON error body is '
        "<code>{code, message}</code> with a fixed message and a stable code; a chat stream that has already "
        "started carries the error as its error frame instead. The "
        f'<a href="{REPO_URL}/blob/{esc(commit)}/docs/agent.md">agent contract</a> owns streaming, errors and '
        "verification states.</p>\n"
        + generated_note(f"<code>{APP}</code>, read as source", commit, date)
        + "\n<p class=\"callout\">The application cannot be imported in the documentation build (its web framework "
        "is not installed there), so this page reads the route declarations and body models from the source. "
        f"The chat request fields are checked against <code>{FIXTURE}</code>, the committed copy of the "
        "published OpenAPI schema for the chat routes that a test keeps equal to the running application&rsquo;s "
        "<code>/openapi.json</code>. Where a handler has no docstring, the summary points to the section of the "
        "owner contract that describes the route; the build checks that the section and the quoted phrase are "
        "still there.</p>\n"
        '<h2 id="routes">Routes</h2>\n<div class="tablewrap"><table class="routes stack"><thead><tr><th scope="col">Method</th>'
        f'<th scope="col">Path</th><th scope="col">Summary</th></tr></thead><tbody>{index}</tbody></table></div>\n'
        + '<h3 id="not-listed">Not listed here</h3>\n<ul>' + "".join(not_listed) + "</ul>\n"
        + '<h2 id="details">Route details</h2>\n'
        + "\n".join(parts)
        + f'\n<h2 id="models">Bodies</h2>\n{model_parts}'
    )
    return page("api", "HTTP API", "The agent's HTTP routes and JSON bodies, read from the source.", body, stamp_html)


def _route_id(route: dict) -> str:
    return "r-" + route["method"].lower() + re.sub(r"[^a-z0-9]+", "-", route["path"].lower()).rstrip("-")


# --------------------------------------------------------------------------- evaluation results


RESULTS = "site/data/results.json"


def _text(value: object, field: str, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise SiteError(f"{RESULTS} has {where} without {field}")
    return value


def results_table(repo: Path, commit: str) -> str:
    """The Evaluation page's results: one block per committed record, with its date,
    commit, set, profile, venue and stated limits beside its numbers."""
    path = repo / RESULTS
    if not path.is_file():
        raise SiteError(f"{RESULTS} is missing")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SiteError(f"{RESULTS} is not valid JSON") from exc
    groups = data.get("groups") if isinstance(data, dict) else None
    if not isinstance(groups, list):
        raise SiteError(f"{RESULTS} is not a list of record groups")
    if not groups:
        raise SiteError(f"{RESULTS} is empty")
    out = []
    for group in groups:
        if not isinstance(group, dict):
            raise SiteError(f"{RESULTS} is not a list of record groups")
        gid = _text(group.get("id"), "id", "a group")
        fields = {f: _text(group.get(f), f, "a group") for f in ("title", "date", "commit", "set", "profile", "venue")}
        records = group.get("records")
        if not isinstance(records, list) or not records:
            raise SiteError(f"{RESULTS} has a group without records")
        for record in records:
            if not isinstance(record, str) or not (repo / record).is_file():
                raise SiteError(f"{RESULTS} names a record that is not in the repository")
        rows = group.get("rows")
        if not isinstance(rows, list) or not rows:
            raise SiteError(f"{RESULTS} has a group without rows")
        body = []
        for row in rows:
            if not isinstance(row, dict):
                raise SiteError(f"{RESULTS} has a row that is not an object")
            rid, label, value = (_text(row.get(f), f, "a row") for f in ("id", "label", "value"))
            note = row.get("note", "")
            if not isinstance(note, str):
                raise SiteError(f"{RESULTS} has a row whose note is not text")
            body.append(f'<tr id="{esc(rid)}"><th scope="row">{esc(label)}</th><td class="num">{esc(value)}</td>'
                        f"<td>{esc(note)}</td></tr>")
        limits = group.get("limits", [])
        if not isinstance(limits, list) or not all(isinstance(x, str) and x.strip() for x in limits):
            raise SiteError(f"{RESULTS} has a group whose limits are not a list of text")
        status = group.get("status", "")
        links = ", ".join(f'<a href="{REPO_URL}/blob/{esc(commit)}/{esc(r)}"><code>{esc(r)}</code></a>' for r in records)
        facts = [("Date", f'<time datetime="{esc(fields["date"][:10])}">{esc(fields["date"])}</time>'),
                 ("Commit", f'<code>{esc(fields["commit"])}</code>'), ("Set", esc(fields["set"])),
                 ("Profile", esc(fields["profile"])), ("Venue", esc(fields["venue"])), ("Record", links)]
        out.append(
            f'<section class="result" id="{esc(gid)}" aria-labelledby="{esc(gid)}-h"><h3 id="{esc(gid)}-h">{esc(fields["title"])}</h3>'
            + (f'<p>{esc(status)}</p>' if isinstance(status, str) and status.strip() else "")
            + '<dl class="facts">' + "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in facts) + "</dl>"
            + '<div class="tablewrap"><table class="results"><thead><tr><th scope="col">Measurement</th>'
            '<th scope="col">Value</th><th scope="col">Note</th></tr></thead><tbody>' + "".join(body)
            + "</tbody></table></div>"
            + ('<p class="limits"><strong>Limits stated by the record:</strong></p><ul class="limits">'
               + "".join(f"<li>{esc(x)}</li>" for x in limits) + "</ul>" if limits else "")
            + "</section>"
        )
    return "\n".join(out)


# --------------------------------------------------------------------------- build


def build(repo: Path, root: Path, commit: str, date: str) -> list[str]:
    repo, root = repo.resolve(), root.resolve()
    if not re.fullmatch(r"[0-9a-f]{7,40}", commit) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", date):
        raise SiteError("the commit or date argument is malformed")
    source = repo / "site"
    if not (source / "index.html").is_file():
        raise SiteError("site/index.html is missing")
    stamp_html = stamp(commit, date)
    pages = {
        "decisions.html": decisions_page(repo, commit, date, stamp_html),
        "settings.html": settings_page(repo, commit, date, stamp_html),
        "api.html": api_page(repo, commit, date, stamp_html),
        "releases.html": releases_page(repo, commit, date, stamp_html),
    }
    table = results_table(repo, commit)
    handwritten = {}
    placed = False
    for path in sorted(source.glob("*.html")):
        if path.name in GENERATED:
            continue
        text = path.read_text(encoding="utf-8")
        m = re.search(r'<body data-page="([a-z]+)">', text)
        if not m:
            raise SiteError(f"site/{path.name} has no data-page")
        text = replace_marker(text, "header", header(m.group(1)), f"site/{path.name}")
        text = replace_marker(text, "footer", footer(stamp_html), f"site/{path.name}")
        # The Evaluation page must hold the results; a page without them is not published.
        if m.group(1) == "evaluation" or "<!-- results:start -->" in text:
            text = replace_marker(text, "results", table, f"site/{path.name}")
            placed = True
        handwritten[path.name] = text
    if not placed:
        raise SiteError(f"{RESULTS} has nowhere to go: no page holds the results markers")
    if source.resolve() != root.resolve():
        root.mkdir(parents=True, exist_ok=True)
        for item in sorted(source.iterdir()):
            if item.name in GENERATED or item.name == "reference":
                continue
            target = root / item.name
            if item.is_dir():
                shutil.copytree(item, target, dirs_exist_ok=True)
            else:
                shutil.copyfile(item, target)
    for name, text in {**handwritten, **pages}.items():
        (root / name).write_text(text, encoding="utf-8")
    return sorted([*handwritten, *pages])


# --------------------------------------------------------------------------- check

LOADS = {
    "link": ("href",), "script": ("src",), "img": ("src", "srcset"), "source": ("src", "srcset"),
    "video": ("src", "poster"), "audio": ("src",), "iframe": ("src",), "embed": ("src",),
    "object": ("data",), "use": ("href", "xlink:href"), "image": ("href", "xlink:href"), "track": ("src",),
}


class _Page(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.ids: set[str] = set()
        self.links: list[str] = []
        self.loads: list[str] = []
        self.styles: list[str] = []
        self.stack: list[str] = []
        self.errors: list[str] = []
        self._in_style = False

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        for key in ("id", "name"):
            if a.get(key) and (key == "id" or tag == "a"):
                self.ids.add(a[key])
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
        for attr in LOADS.get(tag, ()):
            if a.get(attr):
                values = [v.strip().split(" ")[0] for v in a[attr].split(",")] if attr == "srcset" else [a[attr]]
                self.loads.extend(values)
        if a.get("style"):
            self.styles.append(a["style"])
        if tag == "style":
            self._in_style = True
        if tag not in VOID:
            self.stack.append(tag)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if tag not in VOID and self.stack and self.stack[-1] == tag:
            self.stack.pop()

    def handle_endtag(self, tag):
        if tag == "style":
            self._in_style = False
        if tag in VOID:
            return
        if self.stack and self.stack[-1] == tag:
            self.stack.pop()
        elif tag in self.stack:
            self.errors.append(f"</{tag}> closes over <{self.stack[-1]}>")
            while self.stack and self.stack.pop() != tag:
                pass
        else:
            self.errors.append(f"</{tag}> has no open element")

    def handle_data(self, data):
        if self._in_style:
            self.styles.append(data)


def _remote(url: str) -> bool:
    url = url.strip()
    return bool(re.match(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|//)", url)) and not url.startswith(("data:", "#"))


_CSS_URL = re.compile(r"url\(\s*['\"]?([^'\")]+)['\"]?\s*\)|@import\s+['\"]([^'\"]+)['\"]")


def check(root: Path) -> tuple[list[str], dict[str, int]]:
    """Problems found in a built site, and each page's weight in bytes
    (the page plus every distinct local asset it loads)."""
    root = root.resolve()
    problems: list[str] = []
    pages: dict[Path, _Page] = {}
    for path in sorted(root.rglob("*.html")):
        parser = _Page()
        parser.feed(path.read_text(encoding="utf-8", errors="replace"))
        parser.close()
        pages[path] = parser
        rel = path.relative_to(root).as_posix()
        ours = "/" not in rel
        if ours and (parser.errors or parser.stack):
            problems.append(f"{rel}: not well-formed ({(parser.errors or ['unclosed <' + parser.stack[-1] + '>'])[0]})")
    weights: dict[str, int] = {}
    for path, parser in pages.items():
        rel = path.relative_to(root).as_posix()
        assets: set[Path] = set()
        for url in parser.loads:
            if _remote(url):
                problems.append(f"{rel}: loads from another origin: {url}")
                continue
            if url.startswith("data:"):
                continue
            target = _resolve(path, url, root)
            if target is None or not target.is_file():
                problems.append(f"{rel}: missing asset {url}")
            else:
                assets.add(target)
        for style in parser.styles:
            for m in _CSS_URL.finditer(style):
                url = m.group(1) or m.group(2)
                if _remote(url):
                    problems.append(f"{rel}: inline style loads from another origin: {url}")
        for url in parser.links:
            if _remote(url) or url.startswith("mailto:"):
                continue
            target_path, _, frag = url.partition("#")
            target = path if not target_path else _resolve(path, target_path, root)
            if target is None or not target.exists():
                problems.append(f"{rel}: broken link {url}")
                continue
            if target.is_dir():
                target = target / "index.html"
                if not target.is_file():
                    problems.append(f"{rel}: broken link {url}")
                    continue
            if frag and target.suffix == ".html":
                ids = pages[target].ids if target in pages else set()
                if unquote(frag) not in ids:
                    problems.append(f"{rel}: missing anchor {url}")
        weights[rel] = path.stat().st_size + sum(a.stat().st_size for a in assets)
    for css in sorted(root.rglob("*.css")):
        rel = css.relative_to(root).as_posix()
        for m in _CSS_URL.finditer(css.read_text(encoding="utf-8", errors="replace")):
            url = (m.group(1) or m.group(2)).strip()
            if _remote(url):
                problems.append(f"{rel}: loads from another origin: {url}")
            elif not url.startswith("data:") and not url.startswith("#"):
                target = _resolve(css, url, root)
                if target is None or not target.is_file():
                    problems.append(f"{rel}: missing asset {url}")
    return problems, weights


def _resolve(page_path: Path, url: str, root: Path) -> Path | None:
    path = unquote(urlsplit(url).path)
    if not path:
        return page_path
    base = root if path.startswith("/") else page_path.parent
    target = (base / path.lstrip("/")).resolve()
    try:
        target.relative_to(root.resolve())
    except ValueError:
        return None
    return target


# --------------------------------------------------------------------------- CLI


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("--repo", type=Path, required=True)
    b.add_argument("--root", type=Path, required=True)
    b.add_argument("--commit", required=True)
    b.add_argument("--date", required=True)
    c = sub.add_parser("check")
    c.add_argument("--root", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "build":
            written = build(args.repo.resolve(), args.root, args.commit, args.date)
            print(f"site_build: wrote {len(written)} pages")
            return 0
        problems, weights = check(args.root)
    except SiteError as exc:
        print(f"site_build: {exc}", file=sys.stderr)
        return 1
    top = {k: v for k, v in weights.items() if "/" not in k}
    for name, size in sorted(top.items()):
        print(f"site_build: weight {name} {size} bytes")
    others = [v for k, v in weights.items() if "/" in k]
    if others:
        print(f"site_build: weight reference/ {len(others)} pages, largest {max(others)} bytes")
    for problem in problems:
        print(f"site_build: {problem}", file=sys.stderr)
    if problems:
        print(f"site_build: check failed with {len(problems)} problems", file=sys.stderr)
        return 1
    print(f"site_build: check passed over {len(weights)} pages")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
