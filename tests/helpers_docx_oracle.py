"""Scoring the docx_unify outputs against model-level oracles (the generator's expect dicts and
the hand-written expectation files). Structure is read from the tool's own files (lines.json +
roles.txt), text presence from the rendered Markdown."""

from __future__ import annotations

import json
import re
import unicodedata
from pathlib import Path
from typing import Any

from mainframe_rag.tools.docx_unify import unified
from mainframe_rag.tools.docx_unify.cli import main as cli

_IMAGE_ONLY_TEXT = re.compile(r"^(?:(?:step|שלב)\s*)?\(?[\dA-Za-zא-ת]{1,3}\)?\s*[:.)-]?\s*$", re.IGNORECASE)


def norm(s: str | None, lower: bool = True) -> str:
    s = unicodedata.normalize("NFC", s or "")
    s = re.sub(r"[\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s.lower() if lower else s


def _label(s: str | None) -> str:
    return re.sub(r"(?i)step|שלב|[^\w]", "", s or "").lower()


def run_pipeline(docx: Path, work: Path, doc_id: str, *extra: str) -> dict[str, Any]:
    """extract -> propose -> render -> check through the command line, as an operator runs it."""
    work.mkdir(parents=True, exist_ok=True)
    lines, roles = work / f"{docx.stem}.lines.json", work / f"{docx.stem}.roles.txt"
    codes = [cli(["extract", str(docx), "--out", str(lines), "--allow-secret-like", *extra]),
             cli(["propose", str(lines), "--out", str(roles)])]
    codes.append(cli(["render", str(lines), "--roles", str(roles), "--doc-id", doc_id, "--out-dir", str(work)]))
    md = work / f"{doc_id}.md"
    codes.append(cli(["check", str(md), "--lines", str(lines), "--roles", str(roles)]) if md.exists() else 2)
    doc = json.loads(lines.read_text(encoding="utf-8"))
    role_map = unified.parse_roles(roles.read_text(encoding="utf-8"), doc, roles.name)
    report = json.loads((work / f"{doc_id}.report.json").read_text(encoding="utf-8")) if md.exists() else {}
    return {"codes": codes, "doc": doc, "roles": role_map, "markdown": md.read_text(encoding="utf-8")
            if md.exists() else "", "report": report}


def model_of(doc: dict[str, Any], roles: dict[int, tuple[str, str, bool]]) -> dict[str, Any]:
    """Procedures with their items, as the roles file files them."""
    procs: list[dict[str, Any]] = []
    cur: dict[str, Any] | None = None
    pre: dict[str, Any] = {"name": None, "items": []}
    title, source = unified.title_of(doc, roles, "-")
    for line in doc["lines"]:
        role = roles[line["n"]][0]
        if role == "TITLE" or line["where"] in ("property", "header", "footer"):
            continue
        if role == "SECTION":
            cur = None
            continue
        if role == "PROC":
            cur = {"name": line["text"], "items": []}
            procs.append(cur)
            continue
        target = cur if cur is not None else pre
        if line["kind"] == "tbl":
            rows = [[(c + unified._images(line["cell_images"][r][i])).strip() for i, c in enumerate(row)]
                    for r, row in enumerate(line["rows"])]
            target["items"].append({"role": role, "rows": rows, "n": line["n"]})
            continue
        text = line["text"].replace("\n", " ")
        target["items"].append({"role": role, "label": line["num_label"], "text": text, "n": line["n"],
                                "image_only": bool(line["images"]) and not _IMAGE_ONLY_TEXT.sub("", text.strip())})
    return {"title": title, "title_source": source, "preamble": pre, "procedures": procs}


def _find(name: str, procs: list[dict[str, Any]]) -> dict[str, Any] | None:
    n = norm(name)
    for p in procs:
        pn = norm(p["name"])
        if pn == n or (len(n) > 8 and (n in pn or pn in n)):
            return p
    return None


def _items(proc: dict[str, Any]) -> list[dict[str, Any]]:
    items = []
    for it in proc["items"]:
        if "rows" not in it:
            items.append(it)
            continue
        for row in it["rows"]:
            joined = " ".join(row[1:])
            no_text = "[image without text" in " ".join(row) and not re.sub(
                r"\[image without text[^\]]*\]", "", joined).strip(" ok")
            items.append({"role": "STEP" if it["role"] == "T_STEPS" else it["role"], "label": row[0] if row else "",
                          "text": " ".join(row[1:] if it["role"] == "T_STEPS" else row),
                          "image_only": it["role"] == "T_STEPS" and no_text})
    return items


def structure_score(model: dict[str, Any], exp: dict[str, Any]) -> dict[str, int]:
    """Procedures found, steps found under their procedure, image-only steps flagged, labels,
    warnings and preconditions inside their procedure, decoys taken as headings, title."""
    r = dict.fromkeys(("procs_found", "steps", "steps_found", "labels_ok", "warnings", "warnings_in_proc",
                       "pre", "pre_in_proc", "img_only", "img_only_flagged", "decoys_as_heading"), 0)
    r["procs"] = len(exp["procedures"])
    r["title_ok"] = int(norm(model["title"]) == norm(exp.get("title") or ""))
    names = [norm(p["name"]) for p in model["procedures"]]
    decoys = exp.get("decoys_not_headings", [])
    r["decoys"] = len(decoys)
    r["decoys_as_heading"] = sum(1 for d in decoys if any(norm(d) in n or n in norm(d) for n in names))
    matched = []
    for ep in exp["procedures"]:
        mp = _find(ep["name"], model["procedures"])
        r["steps"] += len(ep["steps"])
        r["warnings"] += len(ep["warnings"])
        r["pre"] += len(ep["preconditions"])
        r["img_only"] += sum(1 for s in ep["steps"] if s.get("image_only"))
        if not mp:
            continue
        matched.append(mp)
        r["procs_found"] += 1
        items = _items(mp)
        texts = [norm((it.get("label") or "") + " " + it["text"]) for it in items]
        for st in ep["steps"]:
            if st.get("image_only"):
                if any(it["role"] == "STEP" and it.get("image_only")
                       and _label(it.get("label") or it["text"]).startswith(_label(st["label"])) for it in items):
                    r["img_only_flagged"] += 1
                    r["steps_found"] += 1
                    r["labels_ok"] += 1
                continue
            t = norm(st["text"])
            hits = [i for i, x in enumerate(texts) if t in x and items[i]["role"] in ("STEP", "SUB")]
            if not hits:
                continue
            i = hits[0]
            r["steps_found"] += 1
            label = items[i].get("label") or ""
            shown = _label(label) if label else _label(texts[i][: max(0, texts[i].find(t))])
            r["labels_ok"] += int(shown == _label(st["label"]) and items[i]["role"] == "STEP")
        r["warnings_in_proc"] += sum(1 for w in ep["warnings"] if any(norm(w["text"]) in x for x in texts))
        r["pre_in_proc"] += sum(1 for p in ep["preconditions"] if any(norm(p) in x for x in texts))
    r["extra_procs"] = len(model["procedures"]) - len(matched)
    return r


def text_presence(markdown: str, exp: dict[str, Any]) -> dict[str, int]:
    """Oracle phrases absent from the rendered document, and must-not-appear phrases present in
    it; case-sensitive, as the hand-written expectations specify."""
    text = norm(markdown, lower=False)
    phrases = list(exp.get("must_appear", []))
    for ep in exp["procedures"]:
        phrases += [ep["name"], *ep["preconditions"], *(w["text"] for w in ep["warnings"])]
        phrases += [s["text"] for s in ep["steps"] if s["text"]]
        phrases += [q["text"] for s in ep["steps"] for q in s.get("substeps") or []]
    lost = [p for p in phrases if norm(p, lower=False) not in text]
    leaked = [p for p in exp.get("must_not_appear", []) if norm(p, lower=False) in text]
    return {"phrases": len(phrases), "lost": len(lost), "leaked": len(leaked)}
