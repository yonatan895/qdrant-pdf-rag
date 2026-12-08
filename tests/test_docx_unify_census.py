"""docx_unify against packages and expectations written apart from the tool, from the file
format and the independent review: no word of a Word document is lost or renumbered without the
tool saying so.

Two sets under tests/fixtures/docx_unify/: census/ (every construct that can hold document text:
carried, or counted under a named reason, with the hand-counted text elements and attribute values
per part) and
numbering/ (the label Word prints per ECMA-376 for each numbered item, and whether this tool may
print it or must flag it). Their README.txt files say how they were written. The expectations
were committed before the tool's fix ran on them; a disagreement found later goes back to the
spec, never to the tool's output."""

from __future__ import annotations

import io
import json
import os
import zipfile
from pathlib import Path
from typing import Any
from xml.etree import ElementTree as ET

import pytest

from mainframe_rag.tools.docx_unify import extract as ex
from tests.helpers_docx_oracle import run_pipeline

FIXTURES = Path(__file__).parent / "fixtures" / "docx_unify"
CASES = sorted(p for d in ("census", "numbering") for p in (FIXTURES / d).glob("*.expect.json"))
BODY = ("body", "cell", "textbox", "footnote", "endnote")


def pack(root: Path) -> bytes:
    found = sorted(str(p.relative_to(root)).replace(os.sep, "/") for p in root.rglob("*") if p.is_file())
    first = ["[Content_Types].xml", "_rels/.rels"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for part in first + [p for p in found if p not in first]:
            info = zipfile.ZipInfo(part, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, (root / part).read_bytes())
    return buf.getvalue()


def _units_by_part(docx: Path, unit: str = "text") -> dict[str, int]:
    out = {}
    with zipfile.ZipFile(docx) as z:
        for name in z.namelist():
            if (name.startswith(("docProps/", "customXml/")) or name.endswith(".rels")
                    or name == "[Content_Types].xml" or not name.endswith(".xml")):
                continue
            n = sum(1 for _, kind in ex._units(ET.fromstring(z.read(name))) if kind == unit)
            if n:
                out[name] = n
    return out


def score(expect: dict[str, Any], run: dict[str, Any], docx: Path) -> dict[str, Any]:
    """Each expectation compared with the tool's output: {field: [disagreements]}."""
    doc, report = run["doc"], run["report"]
    lines = doc["lines"]
    body = []
    for x in lines:
        if x["where"] in BODY:
            body += [x["text"]] if x["kind"] == "p" else [c for row in x["rows"] for c in row]
    margins = [x["text"] for x in lines if x["where"] in ("header", "footer")]
    out: dict[str, list[str]] = {}
    cursor, joined = 0, "\n".join(body)
    for phrase in expect["carried_in_order"]:
        at = joined.find(phrase, cursor)
        if at < 0:
            out.setdefault("carried_in_order", []).append(f"not found in order: phrase #{expect['carried_in_order'].index(phrase)}")
        else:
            cursor = at + len(phrase)
    for i, phrase in enumerate(expect["carried_header_footer"]):
        if not any(phrase in m for m in margins):
            out.setdefault("carried_header_footer", []).append(f"phrase #{i}")
    everything = "\n".join([joined, *margins, run["markdown"]])
    for i, phrase in enumerate(expect["must_not_appear"]):
        if phrase in everything:
            out.setdefault("must_not_appear", []).append(f"phrase #{i}")
    markers = sum(len(x["images"]) for x in lines if x["where"] in BODY)
    if markers != expect["image_markers"]:
        out["image_markers"] = [f"expected {expect['image_markers']}, got {markers}"]
    for i, item in enumerate(expect["labels"]):
        found = [x for x in lines if x["kind"] == "p" and x["text"] == item["text"]]
        if len(found) != 1:
            out.setdefault("labels", []).append(f"label #{i}: {len(found)} lines with its text")
            continue
        line = found[0]
        if item["expect"] == "label":
            # the contract: a bullet prints no number (a list item, ""); "none" prints nothing (not a list item)
            want = None if item["format"] == "none" else ("" if item["word_label"] is None else item["word_label"])
            if line["num_label"] != want or line["num_unrendered"]:
                out.setdefault("labels", []).append(f"label #{i} ({item['format']}): printed differs")
        elif line["num_label"] != "" or not line["num_unrendered"]:
            out.setdefault("labels", []).append(f"label #{i} ({item['format']}): not flagged")
    counts = doc["counts"]
    flags = set(counts["census"]["flagged"])
    if counts["unrendered_numbering"]:
        flags.add("unrendered_number_format")
    if counts["empty_numbered_items"]:
        flags.add("empty_numbered_items")
    if flags != set(expect["flags"]):
        out["flags"] = [f"expected {sorted(expect['flags'])}, got {sorted(flags)}"]
    if expect["needs_person"] and not report.get("needs_person"):
        out["needs_person"] = ["expected true"]
    got_parts = _units_by_part(docx)
    if got_parts != expect["census"]:
        diff = sorted(k for k in set(got_parts) | set(expect["census"]) if got_parts.get(k) != expect["census"].get(k))
        out["census_by_part"] = [f"{k}: expected {expect['census'].get(k, 0)}, got {got_parts.get(k, 0)}" for k in diff]
    want_values = expect.get("census_values", {})
    got_values = _units_by_part(docx, "value")
    if got_values != want_values:
        diff = sorted(k for k in set(got_values) | set(want_values) if got_values.get(k) != want_values.get(k))
        out["census_values_by_part"] = [f"{k}: expected {want_values.get(k, 0)}, got {got_values.get(k, 0)}" for k in diff]
    census = counts["census"]
    if (not census["balanced"] or census["text"]["total"] != sum(expect["census"].values())
            or census["value"]["total"] != sum(want_values.values())):
        out["census_balance"] = [(f"balanced {census['balanced']}, total {census['text']['total']}, "
                                  f"unaccounted {census['unaccounted']}, twice {census['counted_twice']}")]
    if run["codes"] != [0, 0, 0, 0]:
        out["exit_codes"] = [str(run["codes"])]
    return out


@pytest.mark.parametrize("expect_path", CASES, ids=lambda p: f"{p.parent.name}/{p.name.removesuffix('.expect.json')}")
def test_every_word_is_carried_or_counted_and_every_number_is_words_or_flagged(expect_path: Path, tmp_path: Path) -> None:
    """G3, G5, G7, G8: the census balances, nothing carried that must not be, every flagged
    reason is reported, and every label is what Word prints or is not printed and flagged."""
    expect = json.loads(expect_path.read_text(encoding="utf-8"))
    stem = expect_path.name.removesuffix(".expect.json")
    docx = tmp_path / f"{stem}.docx"
    docx.write_bytes(pack(expect_path.parent / stem))
    run = run_pipeline(docx, tmp_path / "work", "SITE-" + stem.upper().replace("_", "-"))
    disagreements = score(expect, run, docx)
    assert disagreements == {}, json.dumps(disagreements, sort_keys=True)


def test_both_sets_are_present() -> None:
    assert len([p for p in CASES if p.parent.name == "census"]) >= 30
    assert len([p for p in CASES if p.parent.name == "numbering"]) >= 22
