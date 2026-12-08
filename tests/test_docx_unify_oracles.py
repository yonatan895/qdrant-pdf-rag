"""docx_unify against model-level oracles: 48 generated documents (8 style families x 6
variants, English and Hebrew) and 12 hand-written packages with hand-written expectations.

Guarantees held here (each assertion names its own): the name travels with the step; order
and step numbers survive; no silent loss (every oracle phrase is in the rendered document,
nothing that must not appear is); an image is never silently dropped; the word check passes on
every document the tool renders."""

from __future__ import annotations

import collections
import hashlib
import io
import json
import os
import zipfile
from pathlib import Path
from typing import Any

import pytest

from tests.helpers_docx_gen import HE_NUM, generate
from tests.helpers_docx_oracle import model_of, run_pipeline, structure_score, text_presence

HANDWRITTEN = Path(__file__).parent / "fixtures" / "docx_unify" / "handwritten"
# A regression floor, not an unseen measure: the prototype's rules were tuned once on this set
# before the tool was written, and these are its scores then. A rule change may raise these
# floors; it must never lower them.
HAND_FLOOR = {"procs_found": 29, "steps_found": 118, "title_ok": 11}


def _score(runs: dict[str, dict[str, Any]], oracles: dict[str, dict[str, Any]]) -> dict[str, collections.Counter[str]]:
    by: dict[str, collections.Counter[str]] = collections.defaultdict(collections.Counter)
    for stem, run in runs.items():
        exp = oracles[stem]
        group = by[exp.get("language", "en")]
        group.update(structure_score(model_of(run["doc"], run["roles"]), exp))
        group.update(text_presence(run["markdown"], exp))
        images = run["doc"]["counts"]["images"]
        group["images_ok"] += int(images.get("total", 0) == exp["images"]["total"]
                                  and images.get("without_text", 0) == exp["images"]["without_any_text"])
        group["word_check_pass"] += int(run["report"]["word_check"]["result"] == "pass")
        group["all_steps_exit_0"] += int(run["codes"] == [0, 0, 0, 0])
        group["docs"] += 1
    return by


@pytest.fixture(scope="module")
def generated(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, Any], dict[str, Any]]:
    src = tmp_path_factory.mktemp("generated")
    work = tmp_path_factory.mktemp("work")  # one folder: near-duplicates are looked for across it
    stems = generate(src)
    oracles = {s: json.loads((src / f"{s}.expect.json").read_text(encoding="utf-8")) for s in stems}
    runs = {s: run_pipeline(src / f"{s}.docx", work, s) for s in stems}
    return runs, oracles


def test_generated_english_procedures_file_every_text_step_and_flag_every_image_only_step(generated) -> None:
    """The name travels with the step; an image is never silently dropped."""
    en = _score(*generated)["en"]
    assert en["docs"] == 36
    assert (en["procs_found"], en["extra_procs"]) == (en["procs"], 0) == (60, 0)
    text_steps = en["steps"] - en["img_only"]
    assert (en["steps_found"] - en["img_only_flagged"], text_steps) == (518, 518)
    assert (en["img_only_flagged"], en["img_only"]) == (6, 6)
    assert en["labels_ok"] == en["steps"]  # the number Word printed, on every step
    assert (en["warnings_in_proc"], en["pre_in_proc"]) == (en["warnings"], en["pre"])


def test_generated_hebrew_families_meet_the_same_oracle(generated) -> None:
    """Every step number is the one Word prints, or is not printed and flagged: the generated
    Hebrew lists use hebrew1, which prints 1-11, 15, 16 and the round tens; the values whose letter
    order the standard does not settle (12-14, 17-19, the other combined values) are flagged,
    exactly as many as the generator wrote."""
    runs, oracles = generated
    he = _score(runs, oracles)["he"]
    assert he["docs"] == 12
    assert (he["procs_found"], he["extra_procs"], he["steps_found"]) == (he["procs"], 0, he["steps"])
    unrendered = [x for stem, run in runs.items() if oracles[stem]["language"] == "he"
                  for x in run["doc"]["lines"] if x.get("num_unrendered")]
    settled = {*range(1, 12), 15, 16, *range(20, 100, 10), 100, 200, 300, 400, 123}
    unsettled_labels = {label for n, label in HE_NUM.items() if n not in settled}
    want = sum(1 for stem in runs if oracles[stem]["language"] == "he" for proc in oracles[stem]["procedures"]
               for step in proc["steps"] if step["label"] in unsettled_labels)
    assert want > 0 and len(unrendered) == want
    assert {x["num_unrendered"] for x in unrendered} == {"hebrew1_out_of_range"}
    assert he["labels_ok"] + len(unrendered) == he["steps"]
    assert all("unrendered_numbering" in run["report"]["needs_person_because"] for stem, run in runs.items()
               if any(x.get("num_unrendered") for x in run["doc"]["lines"]))
    assert he["img_only_flagged"] == he["img_only"] == 2


def test_generated_documents_lose_and_add_no_word(generated) -> None:
    """No silent loss; the word check passes on every document."""
    for group in _score(*generated).values():
        assert group["all_steps_exit_0"] == group["word_check_pass"] == group["docs"]
        assert (group["lost"], group["leaked"]) == (0, 0)
        assert group["images_ok"] == group["docs"]
        assert group["title_ok"] == group["docs"]
        assert group["decoys_as_heading"] == 0


def test_a_stale_copy_is_reported_as_a_near_duplicate_of_its_current_copy(generated) -> None:
    runs, oracles = generated
    for stem, run in runs.items():
        listed = [n["lines_file"] for n in run["report"]["near_duplicates"]]
        current = oracles[stem]["near_duplicate_of"]
        assert listed == ([f"{current}.lines.json"] if current else []), stem
        assert run["report"]["needs_person"] or not current


def _sums() -> dict[str, str]:
    sums = {}
    for line in (HANDWRITTEN / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        if line.strip() and not line.startswith("#"):
            digest, name = line.split()
            sums[name] = digest
    return sums


def pack(root: Path) -> bytes:
    """The package from its hand-written parts: [Content_Types].xml, _rels/.rels, then the other
    parts sorted, deflated, fixed timestamps (the fixture's README)."""
    found = sorted(str(p.relative_to(root)).replace(os.sep, "/") for p in root.rglob("*") if p.is_file())
    first = ["[Content_Types].xml", "_rels/.rels"]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for part in first + [p for p in found if p not in first]:
            info = zipfile.ZipInfo(part, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0
            z.writestr(info, (root / part).read_bytes())
    return buf.getvalue()


@pytest.fixture(scope="module")
def handwritten(tmp_path_factory: pytest.TempPathFactory) -> tuple[dict[str, Any], dict[str, Any]]:
    src, work = tmp_path_factory.mktemp("hand"), tmp_path_factory.mktemp("hand-work")
    runs, oracles = {}, {}
    for n in range(1, 13):
        stem = f"doc{n:02d}"
        (src / f"{stem}.docx").write_bytes(pack(HANDWRITTEN / stem))
        oracles[stem] = json.loads((HANDWRITTEN / f"{stem}.expect.json").read_text(encoding="utf-8"))
        runs[stem] = run_pipeline(src / f"{stem}.docx", work, f"HAND-{stem.upper()}")
    return runs, oracles


def test_handwritten_expectations_are_the_frozen_ones() -> None:
    sums = _sums()
    for n in range(1, 13):
        name = f"doc{n:02d}.expect.json"
        assert hashlib.sha256((HANDWRITTEN / name).read_bytes()).hexdigest() == sums[name], name


def test_handwritten_documents_lose_and_add_no_word(handwritten) -> None:
    """No silent loss on documents written by someone who never saw the reader."""
    hand = _score(*handwritten)
    total = sum(hand.values(), collections.Counter())
    assert total["docs"] == 12
    assert total["all_steps_exit_0"] == total["word_check_pass"] == 12
    assert (total["phrases"], total["lost"], total["leaked"]) == (267, 0, 0)
    assert total["images_ok"] == 12
    assert (total["img_only_flagged"], total["img_only"]) == (2, 2)


def test_handwritten_structure_holds_the_first_run_floor(handwritten) -> None:
    total = sum(_score(*handwritten).values(), collections.Counter())
    assert (total["procs"], total["steps"]) == (32, 130)
    for key, floor in HAND_FLOOR.items():
        assert total[key] >= floor, (key, total[key])
    assert total["decoys_as_heading"] <= 1


def test_handwritten_stale_copy_and_pending_changes_need_a_person(handwritten) -> None:
    runs, _ = handwritten
    assert [n["lines_file"] for n in runs["doc11"]["report"]["near_duplicates"]] == ["doc10.lines.json"]
    assert "pending_tracked_changes" in runs["doc06"]["report"]["needs_person_because"]
    assert runs["doc06"]["report"]["comments"] == 2
    assert runs["doc07"]["report"]["right_to_left_lines"] > 0
