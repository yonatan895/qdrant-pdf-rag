"""Estate map against hand-written cases (tests/fixtures/estate/hand).

Each case is a small estate about one JCL rule, with the rows and evidence records a
correct reading produces. Members are original and synthetic; expectations were written
from the JCL reference chapter each case names and from the row schema, before the parser
read them. Every row type a case lists is compared exactly, in both directions; the types in
ALWAYS and the statements not parsed are compared in every case, a case that lists none
expecting none.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from mainframe_rag.tools.estate_map.relations import build_snapshot

CASES = sorted(path for path in (Path(__file__).parent / "fixtures" / "estate" / "hand").iterdir() if path.is_dir())
ALWAYS = ("program_run", "proc_use", "dd", "dd_other", "include_use", "proc_override", "override_orphan", "job_card",
          "member_dd", "member_program", "member_not_expanded")


def differences(case: Path, scratch: Path) -> list[str]:
    """What the parser reads differently from the case's expectation; empty when they agree.
    A case may declare an exported library that holds no member; git keeps no empty folder,
    so the case is copied and the folder made."""
    expected: dict[str, Any] = json.loads((case / "expected.json").read_text(encoding="utf-8"))
    src = scratch / case.name
    shutil.copytree(case, src)
    for library in json.loads((case / "manifest.json").read_text(encoding="utf-8"))["libraries"]:
        (src / library).mkdir(exist_ok=True)
    snapshot = build_snapshot(src / "manifest.json", src)
    found: list[str] = []
    for kind in sorted(set(expected["rows"]) | set(ALWAYS)):
        want = {tuple(row) for row in expected["rows"].get(kind, [])}
        got = set(snapshot.rows.get(kind, {}))
        found += [f"{kind}: missing {row}" for row in sorted(want - got, key=repr)]
        found += [f"{kind}: not expected {row}" for row in sorted(got - want, key=repr)]
    for item in expected.get("evidence", []):
        refs = snapshot.rows.get(item["type"], {}).get(tuple(item["row"]))
        if refs is None:
            continue  # the row itself is reported above
        want_items = {tuple(entry) for entry in item["items"]}
        got_items = {(ref.role, ref.library, ref.member, ref.line) for ref in refs}
        if want_items != got_items:
            found.append(f"evidence of {item['type']} {item['row']}: missing {sorted(want_items - got_items)}, "
                         f"not expected {sorted(got_items - want_items)}")
    want_lines = sorted(tuple(entry) for entry in expected.get("not_parsed", []))
    got_lines = sorted((library, member, line) for library, member, line, _ in snapshot.not_parsed)
    if want_lines != got_lines:
        found.append(f"not parsed: expected {want_lines}, got {got_lines}")
    for rows in snapshot.rows.values():
        for row, refs in rows.items():
            for ref in refs:
                record = snapshot.lines.get((ref.library, ref.member, ref.line), "")
                if not ref.token or ref.token not in record[:71]:
                    found.append(f"evidence record {ref.library}({ref.member}) {ref.line} of {row} lacks {ref.token!r}")
    return found


def test_there_are_at_least_ninety_cases_and_each_names_its_chapter():
    assert len(CASES) >= 90
    for case in CASES:
        expected = json.loads((case / "expected.json").read_text(encoding="utf-8"))
        assert expected["title"] and expected["reference"].startswith("Chapter "), case.name


@pytest.mark.parametrize("case", CASES, ids=[case.name for case in CASES])
def test_hand_written_case(case, tmp_path):
    assert differences(case, tmp_path) == []
