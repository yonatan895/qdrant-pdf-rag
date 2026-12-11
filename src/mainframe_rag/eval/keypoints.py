"""Key-point grading of answer reports: a lexical floor and an optional judge.

Reads one private graded set (key points per dev row, sha256-pinned, every row bound to its dev
golden line) and one answers report, and writes a private grade record (it holds the judge's
verbatim answer spans) plus a summary of ids, counts and rates only. ``compare`` pairs two grade
records by row id with the seeded bootstrap of ``eval.statistics``. Statistics only: no verdict.
Contract: docs/eval.md "Key-point grading". The frozen holdout, the release set and feedback
exports are refused before any judge call; a judge error is an error row with a fixed reason."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx2

from mainframe_rag.eval import gold_candidates
from mainframe_rag.eval import judging as _judging
from mainframe_rag.eval.datasets import (
    DEV,
    DEV_GOLDEN_PATH,
    HOLDOUT_FILENAME,
    RELEASE_SET_FILENAME,
    DatasetError,
    read_dev_only_bytes,
    require_rc_for_golden,
)
from mainframe_rag.eval.judging import INLINE_CITE_RE, JSON_BLOCK_RE, JudgeError, gold_text
from mainframe_rag.eval.release_kit import DEFAULT_PRIVATE_DIR as RELEASE_SET_DIR
from mainframe_rag.eval.statistics import DEFAULT_RESAMPLES, DEFAULT_SEED, ci95_paired
from mainframe_rag.feedback.exchange import FORMAT as FEEDBACK_FORMAT

RECORD_KIND = "keypoint-grade-record"
SUMMARY_KIND = "keypoint-grade-summary"
COMPARE_KIND = "keypoint-grade-compare"
TIERS = ("essential", "supporting")
STATUSES = ("covered", "missing", "contradicted")
RELEASE_ID_PREFIX = "REL-"
# Served verification states (agent/answer.py VERIFICATION_STATES) that gate a row.
GENERATION_INCOMPLETE = "generation_incomplete"
INSUFFICIENT_EVIDENCE = "insufficient_evidence"
DEFAULT_USER_AGENT = "keypoint-grader/1"
UNPARSEABLE = "judge_reply_unparseable"
TRUNCATED = "judge_truncated"
# A judge span must show the point: at least this many non-space characters, at most this many
# characters (whitespace-normalised), inside the shown answer and not the whole of it.
SPAN_MIN_NONSPACE = 8
SPAN_MAX_CHARS = 200
# A repeated point keeps its worst status.
_STATUS_RANK = {"covered": 0, "missing": 1, "contradicted": 2}
# The checkout this module runs from; its evals/ holds the frozen holdout's pin.
REPOSITORY_ROOT = Path(__file__).resolve().parents[3]
UNCALIBRATED = (
    "uncalibrated: no hand grades exist yet, so judge scores are not calibrated against a person"
)
LEXICAL_RULE = (
    "a key point is covered when every anchor occurs in the answer, case-folded and "
    "whitespace-normalised; a list anchor is any-of; points without anchors are not scored"
)
LEXICAL_IDENTITY = {"rule": LEXICAL_RULE,
                    "rule_sha256": hashlib.sha256(LEXICAL_RULE.encode("utf-8")).hexdigest()}
NOTES = (
    ("essential coverage scores a gated row 0 and keeps it in the denominator; rows with no "
     "scoreable essential point are left out and counted"),
    "supporting coverage leaves gated rows out",
    "lexical scores only anchored points; the judge scores every point",
)

# One fixed message per refusal; a detail carries ids or a line number, never text.
REFUSALS = {
    "protected_set": "refused: the frozen holdout and the release set are never graded or sent to a judge",
    "feedback": "refused: feedback exports are never graded or sent to a judge",
    "golden": "refused: the dev golden is unreadable or not a dev-only dataset",
    "graded_pin": "refused: the graded set needs an adjacent sha256 record naming it, with a matching digest",
    "graded_schema": "refused: the graded set does not match its schema",
    "new_rows": "refused: rows of origin new have no dev golden binding and are not graded",
    "binding": "refused: graded rows do not match their dev golden rows",
    "anchor_echo": "refused: an anchor occurs in its row's question",
    "report_schema": "refused: the report is not an answers report",
    "report_mismatch": "refused: report rows do not match their graded rows",
    "judge_options": "refused: the judge options are incomplete, or a header names a credential",
    "judge_credential": "refused: the judge credential file or variable is unreadable or empty",
    "output": ("refused: the grade record must be a new file outside any git work tree, "
               "not named like the holdout or the release set"),
    "record": "refused: the file is not a key-point grade record",
    "compare_identity": ("refused: the grade records differ in graded set, grading rule, lexical rule "
                         "or judge identity"),
    "compare_unversioned": ("refused: a grade record has no grading identity (written before the grading "
                            "rule was versioned); grade its report again"),
}

JUDGE_SYSTEM = (
    "You grade one ANSWER against the numbered KEY POINTS of its QUESTION. For every key point "
    "decide one status: covered when the ANSWER states the point, missing when it does not, "
    "contradicted when the ANSWER states something incompatible with the point (CONTRADICTION "
    "CUES name known wrong claims). For covered and contradicted, copy one verbatim span of the "
    "ANSWER, at most 200 characters, that shows it. Grade only what the ANSWER says; length "
    "earns nothing and there is no partial credit. Reply with exactly one JSON object and no "
    'other text: {"points": [{"kp": "K1", "status": "covered", "span": "..."}]}, with one '
    "entry per key point."
)
JUDGE_USER_TEMPLATE = (
    "QUESTION:\n{question}\n\nKEY POINTS:\n{points}\n\nCONTRADICTION CUES:\n{cues}\n\nANSWER:\n{answer}"
)
JUDGE_POINT_TEMPLATE = "{kp_id} [{tier}] {text}"
JUDGE_CUE_TEMPLATE = "- {cue}"
JUDGE_POINT_CUE_TEMPLATE = "{kp_id}: {cue}"
JUDGE_NO_CUES = "none"

_PIN_RE = re.compile(r"([0-9a-fA-F]{64}) [ *]([^\r\n]+)\n?")
_HEX64_RE = re.compile(r"[0-9a-fA-F]{64}")
_FEEDBACK_KINDS = frozenset({"header", "answer", "rating", "trailer"})
_SECRET_HEADER_PARTS = ("auth", "key", "token", "secret", "cookie", "password", "credential")
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9-]+")


class Refusal(Exception):
    """A fixed-message refusal (exit 2); ``detail`` holds ids or a line number only."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.detail = detail

    def message(self) -> str:
        return REFUSALS[self.code] + (f" ({self.detail})" if self.detail else "")


@dataclass(frozen=True)
class KeyPoint:
    kp_id: str
    text: str
    tier: str
    anchors: tuple[tuple[str, ...], ...]
    cues: tuple[str, ...]


@dataclass(frozen=True)
class GradedRow:
    id: str
    query_class: str
    question: str
    points: tuple[KeyPoint, ...]
    cues: tuple[str, ...]
    status: str = ""


@dataclass(frozen=True)
class GradedSet:
    basename: str
    sha256: str
    set_id: str
    version: str
    rows: dict[str, GradedRow]
    golden_basename: str
    golden_sha256: str
    manifest_golden_sha256: str
    protected_digests: frozenset[str]


@dataclass(frozen=True)
class Report:
    basename: str
    sha256: str
    rows_total: int
    graded: list[dict[str, Any]]
    ungraded: int


@dataclass(frozen=True)
class JudgeConfig:
    url: str
    model: str
    seed: int = 0
    max_tokens: int = 4096
    timeout_s: float = 120.0
    concurrency: int = 1
    reasoning_effort: str | None = None
    user_agent: str = DEFAULT_USER_AGENT
    headers: tuple[tuple[str, str], ...] = ()
    credential: str | None = field(default=None, repr=False)

    def identity(self, keypoint_set_sha256: str) -> dict[str, Any]:
        return {"model": self.model, "prompt_sha256": PROMPT_SHA256,
                "keypoint_set_sha256": keypoint_set_sha256, "seed": self.seed, "temperature": 0,
                "max_tokens": self.max_tokens, "reasoning_effort": self.reasoning_effort,
                "endpoint_host": urlsplit(self.url).netloc}


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _norm(text: str) -> str:
    return " ".join(str(text).split()).casefold()


def _ws(text: str) -> str:
    return " ".join(text.split())


def _protected(path: Path) -> bool:
    """The holdout or the release set by literal or resolved file name (the dataset guards)."""
    try:
        require_rc_for_golden([path], DEV)
        require_rc_for_golden([path.resolve()], DEV)
    except DatasetError:
        return True
    except OSError:
        return False
    return False


def _is_feedback(obj: dict[str, Any]) -> bool:
    return obj.get("format") == FEEDBACK_FORMAT or (
        "record" not in obj and obj.get("kind") in _FEEDBACK_KINDS)


def lexical_covered(anchors: Sequence[Sequence[str]], answer: str) -> bool | None:
    """The lexical floor: None without anchors; else every anchor (any of its forms) present."""
    if not anchors:
        return None
    hay = _norm(answer)
    return all(any(_norm(form) in hay for form in forms) for forms in anchors)


def report_gate(row: dict[str, Any]) -> str | None:
    """Row gate from the report: error, incomplete generation, or a false refusal."""
    if row.get("verdict") == "error":
        return "error"
    if row.get("verification_state") == GENERATION_INCOMPLETE:
        return "incomplete_generation"
    if row.get("expected_behavior") == "answer" and row.get("verification_state") == INSUFFICIENT_EVIDENCE:
        return "false_refusal"
    return None


# --- graded set ---------------------------------------------------------------------------


def _pinned_bytes(path: Path) -> tuple[bytes, str]:
    try:
        record = path.with_name(path.name + ".sha256").read_text(encoding="utf-8")
        data = path.read_bytes()
    except (OSError, UnicodeError):
        raise Refusal("graded_pin") from None
    match = _PIN_RE.fullmatch(record)
    if match is None or Path(match[2]).name != path.name or _sha256(data) != match[1].lower():
        raise Refusal("graded_pin")
    return data, match[1].lower()


def _golden(path: Path) -> tuple[dict[str, tuple[str, str]], str]:
    """id -> (query, sha256 of its line without the newline), and the file's sha256."""
    try:
        raw = read_dev_only_bytes(path)
        rows: dict[str, tuple[str, str]] = {}
        for line in raw.decode("utf-8").split("\n"):
            if not line.strip():
                continue
            obj = json.loads(line)
            if isinstance(obj, dict) and isinstance(obj.get("id"), str) and isinstance(obj.get("query"), str):
                rows[obj["id"]] = (obj["query"], _sha256(line.encode("utf-8")))
    except (DatasetError, UnicodeError, ValueError):
        raise Refusal("golden") from None
    return rows, _sha256(raw)


def protected_pin_files(golden: Path) -> list[Path]:
    """Every place this host keeps a pin of the frozen holdout or the release set: beside the
    golden, the checkout's and the working directory's evals/, and the release set's private
    directory. Only the pin files are read, never a protected set."""
    names = (HOLDOUT_FILENAME + ".sha256", RELEASE_SET_FILENAME + ".sha256")
    dirs = (golden.parent, REPOSITORY_ROOT / "evals", Path("evals"), RELEASE_SET_DIR)
    return [d / n for d in dirs for n in names]


def _protected_digests(golden: Path) -> frozenset[str]:
    digests: set[str] = set()
    for pin in protected_pin_files(golden):
        try:
            match = _HEX64_RE.match(pin.read_text(encoding="utf-8"))
        except (OSError, UnicodeError):
            continue
        if match:
            digests.add(match[0].lower())
    return frozenset(digests)


def _strings(value: Any, line: int) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise Refusal("graded_schema", f"line {line}")
    return tuple(value)


def _anchors(value: Any, line: int) -> tuple[tuple[str, ...], ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise Refusal("graded_schema", f"line {line}")
    return tuple((a,) if isinstance(a, str) and a.strip() else _strings(a, line) or _bad(line) for a in value)


def _bad(line: int) -> tuple[str, ...]:
    raise Refusal("graded_schema", f"line {line}")


def _points(value: Any, line: int) -> tuple[KeyPoint, ...]:
    if not isinstance(value, list) or not value:
        raise Refusal("graded_schema", f"line {line}")
    points: list[KeyPoint] = []
    for item in value:
        if (not isinstance(item, dict) or not isinstance(item.get("kp_id"), str)
                or not isinstance(item.get("text"), str) or not item["text"].strip()
                or item.get("tier") not in TIERS
                or any(p.kp_id == item["kp_id"] for p in points)):
            raise Refusal("graded_schema", f"line {line}")
        points.append(KeyPoint(item["kp_id"], item["text"], item["tier"],
                               _anchors(item.get("anchors"), line),
                               _strings(item.get("contradiction_cues"), line)))
    return tuple(points)


def load_graded_set(path: Path, golden_path: Path) -> GradedSet:
    """The validated graded set; any defect is a ``Refusal`` before anything is graded."""
    if _protected(path) or _protected(golden_path):
        raise Refusal("protected_set")
    data, digest = _pinned_bytes(path)
    try:
        text = data.decode("utf-8")
    except UnicodeError:
        raise Refusal("graded_schema") from None
    records: list[tuple[int, dict[str, Any]]] = []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            raise Refusal("graded_schema", f"line {number}") from None
        if not isinstance(obj, dict):
            raise Refusal("graded_schema", f"line {number}")
        if _is_feedback(obj):
            raise Refusal("feedback")
        if obj.get("record") == "case" or str(obj.get("id") or "").startswith(RELEASE_ID_PREFIX):
            raise Refusal("protected_set")
        records.append((number, obj))
    new = sorted(str(o.get("id")) for _, o in records if o.get("origin") == "new")
    if new:
        raise Refusal("new_rows", ", ".join(new))
    if not records or records[0][1].get("record") != "manifest":
        raise Refusal("graded_schema", "line 1")
    manifest = records[0][1]
    if (not isinstance(manifest.get("set_id"), str) or not isinstance(manifest.get("version"), str)
            or not _HEX64_RE.fullmatch(str(manifest.get("golden_sha256") or ""))):
        raise Refusal("graded_schema", f"line {records[0][0]}")
    golden, golden_sha = _golden(golden_path)
    protected = _protected_digests(golden_path)
    # A renamed copy of a protected set is refused by its own digest (an edited copy is not).
    if golden_sha in protected or digest in protected:
        raise Refusal("protected_set")
    rows: dict[str, GradedRow] = {}
    unbound: list[str] = []
    for number, obj in records[1:]:
        rid = obj.get("id")
        if (obj.get("record") != "row" or not isinstance(rid, str) or not rid or rid in rows
                or obj.get("origin") != "dev_golden" or not isinstance(obj.get("query_class"), str)
                or not isinstance(obj.get("golden_row_sha256"), str)):
            raise Refusal("graded_schema", f"line {number}")
        points = _points(obj.get("key_points"), number)
        cues = _strings(obj.get("contradiction_cues"), number)
        bound = golden.get(rid)
        if bound is None or bound[1] != obj["golden_row_sha256"]:
            unbound.append(rid)
            continue
        question = bound[0]
        for point in points:
            if any(_norm(form) in _norm(question) for forms in point.anchors for form in forms):
                raise Refusal("anchor_echo", f"{rid} {point.kp_id}")
        status = obj.get("status")
        rows[rid] = GradedRow(rid, obj["query_class"], question, points, cues,
                              status if isinstance(status, str) else "")
    if unbound:
        raise Refusal("binding", ", ".join(sorted(unbound)))
    return GradedSet(path.name, digest, manifest["set_id"], manifest["version"], rows,
                     golden_path.name, golden_sha, str(manifest["golden_sha256"]).lower(),
                     protected)


# --- report -------------------------------------------------------------------------------


def load_report(path: Path, graded: GradedSet) -> Report:
    """The answers report's rows for graded ids; protected or mismatched input is refused."""
    if _protected(path):
        raise Refusal("protected_set")
    try:
        raw = path.read_bytes()
    except OSError:
        raise Refusal("report_schema") from None
    text = raw.decode("utf-8", "replace")
    try:
        first = json.loads(text.lstrip().split("\n", 1)[0])
    except ValueError:
        first = None
    if isinstance(first, dict) and _is_feedback(first):
        raise Refusal("feedback")
    try:
        body = json.loads(text)
    except ValueError:
        raise Refusal("report_schema") from None
    results = body.get("results") if isinstance(body, dict) else None
    if _sha256(raw) in graded.protected_digests:
        raise Refusal("protected_set")
    if not isinstance(results, list) or not all(
            isinstance(r, dict) and isinstance(r.get("id"), str) for r in results):
        raise Refusal("report_schema")
    params = body.get("params")
    sample = params.get("sample") if isinstance(params, dict) else None
    found = sample.get("datasets") if isinstance(sample, dict) else None
    datasets: list[Any] = found if isinstance(found, list) else []
    names = {HOLDOUT_FILENAME.casefold(), RELEASE_SET_FILENAME.casefold()}
    for entry in datasets:
        if isinstance(entry, dict) and (
                str(entry.get("name") or "").casefold() in names
                or str(entry.get("sha256") or "").lower() in graded.protected_digests):
            raise Refusal("protected_set")
    for row in results:
        if _is_feedback(row):
            raise Refusal("feedback")
        if row["id"].startswith(RELEASE_ID_PREFIX):
            raise Refusal("protected_set")
    rows: list[dict[str, Any]] = []
    mismatched: set[str] = set()
    for row in results:
        target = graded.rows.get(row["id"])
        if target is None:
            continue
        if row.get("query") != target.question:
            mismatched.add(row["id"])
        rows.append(row)
    if mismatched:
        raise Refusal("report_mismatch", ", ".join(sorted(mismatched)))
    return Report(path.name, _sha256(raw), len(results), rows, len(results) - len(rows))


# --- judge --------------------------------------------------------------------------------


def answer_parts(body: str, script: object) -> tuple[str, ...]:
    """The graded text in its parts: the body, then the extracted script when there is one,
    split from the answers evaluation's own gold_text join (no second joiner)."""
    joined = gold_text(body, script)
    return (body,) if joined == body else (body, joined[len(body) + 1:])


def judge_answer_parts(answer: str, script: object) -> tuple[str, ...]:
    """What the judge sees, and the parts a span is checked against: the body with citation
    markers removed, then the script verbatim. The judge sees the parts joined by gold_text's rule."""
    return answer_parts(INLINE_CITE_RE.sub("", answer), script)


def judge_messages(row: GradedRow, answer_shown: str) -> list[dict[str, str]]:
    points = "\n".join(JUDGE_POINT_TEMPLATE.format(kp_id=p.kp_id, tier=p.tier, text=p.text)
                       for p in row.points)
    cues = [*row.cues, *(JUDGE_POINT_CUE_TEMPLATE.format(kp_id=p.kp_id, cue=c)
                         for p in row.points for c in p.cues)]
    user = JUDGE_USER_TEMPLATE.format(
        question=row.question, points=points, answer=answer_shown,
        cues="\n".join(JUDGE_CUE_TEMPLATE.format(cue=c) for c in cues) or JUDGE_NO_CUES)
    return [{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": user}]


def parse_judge_reply(
    text: str, row: GradedRow, answer_shown: str | Sequence[str]
) -> tuple[dict[str, dict[str, Any]], Counter[str]]:
    """Per-point statuses from one reply (fences and prose tolerated, as for the L2 labels).
    A reply without one ``points`` list of known statuses raises JudgeError with a fixed
    message; a span that fails the span rule downgrades its point to missing. The shown answer may come
    in parts (body, script): a span must lie inside one part, never across the join."""
    match = JSON_BLOCK_RE.search(text) if isinstance(text, str) else None
    if match is None:
        raise JudgeError(UNPARSEABLE)
    try:
        obj = json.loads(match.group(0))
    except ValueError:
        raise JudgeError(UNPARSEABLE) from None
    items = obj.get("points") if isinstance(obj, dict) else None
    if not isinstance(items, list) or not all(
            isinstance(i, dict) and isinstance(i.get("kp"), str) and i.get("status") in STATUSES
            and (i.get("span") is None or isinstance(i.get("span"), str)) for i in items):
        raise JudgeError(UNPARSEABLE)
    known = {p.kp_id for p in row.points}
    parts = (answer_shown,) if isinstance(answer_shown, str) else tuple(answer_shown)
    faults: Counter[str] = Counter()
    out: dict[str, dict[str, Any]] = {}
    for item in items:
        kp_id = item["kp"]
        if kp_id not in known:
            faults["unknown_point"] += 1
            continue
        status, span = item["status"], item.get("span") or ""
        fault = _span_fault(span, parts) if status != "missing" else None
        if fault is not None:
            status = "missing"
            faults[fault] += 1
        entry = {"status": status, "span": span or None, "fault": fault}
        if kp_id in out:
            faults["duplicate_point"] += 1
            if _STATUS_RANK[status] > _STATUS_RANK[out[kp_id]["status"]]:
                out[kp_id] = entry
            continue
        out[kp_id] = entry
    for point in row.points:
        if point.kp_id not in out:
            faults["point_omitted"] += 1
            out[point.kp_id] = {"status": "missing", "span": None, "fault": "point_omitted"}
    return out, faults


def _span_fault(span: str, parts: Sequence[str]) -> str | None:
    """Why a span cannot show its point, or None (see SPAN_MIN_NONSPACE, SPAN_MAX_CHARS)."""
    shown = _ws(span)
    if len(shown.replace(" ", "")) < SPAN_MIN_NONSPACE:
        return "span_too_short"
    if len(shown) > SPAN_MAX_CHARS:
        return "span_too_long"
    if not any(shown in _ws(part) for part in parts):
        return "span_not_in_answer"
    if any(shown == _ws(part) for part in parts):
        return "span_whole_answer"
    return None


def _judge_client(cfg: JudgeConfig) -> httpx2.Client:
    headers = {"User-Agent": cfg.user_agent, **dict(cfg.headers)}
    if cfg.credential:
        headers["Authorization"] = f"Bearer {cfg.credential}"
    # No environment proxies and no redirects: the operator names the one endpoint.
    return httpx2.Client(headers=headers, timeout=cfg.timeout_s, trust_env=False, follow_redirects=False)


def _judge_call(client: httpx2.Client, cfg: JudgeConfig, messages: list[dict[str, str]]) -> dict[str, Any]:
    """One single-shot call (no retry, as every judge leg). Returns the raw reply: content,
    finish reason and token usage when reported. Failures before a reply carry a fixed reason."""
    body: dict[str, Any] = {"model": cfg.model, "messages": messages, "temperature": 0,
                            "seed": cfg.seed, "max_tokens": cfg.max_tokens}
    if cfg.reasoning_effort:
        body["reasoning_effort"] = cfg.reasoning_effort
    try:
        resp = client.post(f"{cfg.url}/chat/completions", json=body)
    except httpx2.HTTPError:
        raise JudgeError("judge_transport") from None
    if resp.status_code != 200:
        raise JudgeError("judge_http_status")
    try:
        payload = resp.json()
        choice = payload["choices"][0]
        content = choice["message"]["content"]
    except (ValueError, KeyError, IndexError, TypeError):
        raise JudgeError("judge_response_malformed") from None
    usage = payload.get("usage") if isinstance(payload, dict) else None
    finish = choice.get("finish_reason") if isinstance(choice, dict) else None
    return {"content": content if isinstance(content, str) else None,
            "finish_reason": finish if isinstance(finish, str) else None,
            "usage": ({k: v for k, v in usage.items() if isinstance(v, int) and not isinstance(v, bool)}
                      if isinstance(usage, dict) else None)}


def _judge_one(client: httpx2.Client, cfg: JudgeConfig, row: GradedRow, answer: str,
               script: object) -> dict[str, Any]:
    """One answer's judge result; the raw reply stays with it for the private record only."""
    shown = judge_answer_parts(answer, script)
    reply: dict[str, Any] | None = None
    try:
        reply = _judge_call(client, cfg, judge_messages(row, "\n".join(shown)))
        if reply["finish_reason"] == "length":
            raise JudgeError(TRUNCATED)  # the output limit cut the reply
        if reply["content"] is None:
            raise JudgeError("judge_response_malformed")
        points, faults = parse_judge_reply(reply["content"], row, shown)
    except JudgeError as exc:
        return {"error": str(exc), "points": {}, "faults": {}, "reply": reply}
    except Exception:  # noqa: BLE001 - judge infrastructure fails closed, with a fixed reason
        return {"error": "judge_failed", "points": {}, "faults": {}, "reply": reply}
    return {"error": None, "points": points, "faults": dict(faults), "reply": reply}


# --- grading ------------------------------------------------------------------------------


def _share(hits: int, total: int) -> float | None:
    return hits / total if total else None


def _lexical(row: GradedRow, answer: str, gate: str | None) -> dict[str, Any]:
    points = []
    for p in row.points:
        covered = lexical_covered(p.anchors, answer)
        points.append({"kp_id": p.kp_id, "tier": p.tier,
                       "status": None if covered is None else ("covered" if covered else "missing")})
    ess = [p for p in points if p["tier"] == "essential" and p["status"] is not None]
    sup = [p for p in points if p["tier"] == "supporting" and p["status"] is not None]
    ungated = _share(sum(p["status"] == "covered" for p in ess), len(ess))
    return {"points": points, "essential_ungated": ungated,
            "essential": None if ungated is None else (0.0 if gate else ungated),
            "supporting": None if gate else _share(sum(p["status"] == "covered" for p in sup), len(sup))}


def _judged(row: GradedRow, gate: str | None, result: dict[str, Any] | None) -> dict[str, Any]:
    statuses = (result or {}).get("points") or {}
    error = (result or {}).get("error")
    ess = [p.kp_id for p in row.points if p.tier == "essential"]
    sup = [p.kp_id for p in row.points if p.tier == "supporting"]
    if gate is None and error:
        gate = "judge_error"
    if gate is None and any(statuses[k]["status"] == "contradicted" for k in ess):
        gate = "contradicted_essential"

    def cover(ids: list[str]) -> float | None:
        return _share(sum(statuses[k]["status"] == "covered" for k in ids), len(ids))

    return {
        "called": result is not None, "error": error, "gate": gate,
        "reply": (result or {}).get("reply"),
        "faults": (result or {}).get("faults") or {},
        "points": [{"kp_id": p.kp_id, "tier": p.tier, **statuses[p.kp_id]}
                   for p in row.points if p.kp_id in statuses],
        "essential": None if not ess else (0.0 if gate else cover(ess)),
        "supporting": None if gate or not sup else cover(sup),
    }


def _repeat(row: dict[str, Any]) -> int:
    value = row.get("repeat")
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 1


def grade(graded: GradedSet, report: Report, cfg: JudgeConfig | None,
          progress: Callable[[str], None] = lambda _line: None) -> dict[str, Any]:
    """The grade record: one entry per report answer of a graded row, then the summary."""
    answers: list[dict[str, Any]] = []
    texts: list[tuple[str, object]] = []
    for row in report.graded:
        target = graded.rows[row["id"]]
        body = row["answer"] if isinstance(row.get("answer"), str) else ""
        parts = answer_parts(body, row.get("script"))
        gate = report_gate(row)
        # Graded text: the body plus the extracted script, joined as the answers evaluation does.
        answers.append({"id": row["id"], "repeat": _repeat(row), "query_class": target.query_class,
                        "report_gate": gate,
                        "script": {"present": len(parts) > 1, "chars": len(parts[1]) if len(parts) > 1 else 0},
                        "lexical": _lexical(target, "\n".join(parts), gate), "judge": None})
        texts.append((body, row.get("script")))
    if cfg is not None:
        todo = [i for i, a in enumerate(answers) if a["report_gate"] is None]
        results: dict[int, dict[str, Any]] = {}
        with _judge_client(cfg) as client, ThreadPoolExecutor(max_workers=cfg.concurrency) as pool:
            done = pool.map(lambda i: _judge_one(client, cfg, graded.rows[answers[i]["id"]], *texts[i]), todo)
            for n, (i, result) in enumerate(zip(todo, done, strict=True), 1):
                results[i] = result
                outcome = f"judge error {result['error']}" if result["error"] else "judged"
                progress(f"[{n}/{len(todo)}] {answers[i]['id']} {outcome}")
        for i, entry in enumerate(answers):
            entry["judge"] = _judged(graded.rows[entry["id"]], entry["report_gate"], results.get(i))
    record = {"kind": RECORD_KIND, "version": 1, "answers": answers}
    record["summary"] = summarize(graded, report, answers, cfg)
    return record


def _block(answers: list[dict[str, Any]], scorer: str, key: str) -> dict[str, Any]:
    """Macro mean over rows (each row the mean over its repeats), overall and per class."""
    per_row: dict[str, list[float]] = defaultdict(list)
    classes: dict[str, str] = {}
    for entry in answers:
        classes[entry["id"]] = entry["query_class"]
        value = (entry.get(scorer) or {}).get(key)
        if value is not None:
            per_row[entry["id"]].append(value)
    means = {rid: sum(v) / len(v) for rid, v in per_row.items()}

    def mean(values: list[float]) -> float | None:
        return round(sum(values) / len(values), 4) if values else None

    by_class: dict[str, dict[str, Any]] = {}
    for cls in sorted({classes[r] for r in means}):
        vals = [m for r, m in means.items() if classes[r] == cls]
        by_class[cls] = {"n": len(vals), "mean": mean(vals)}
    return {"n": len(means), "mean": mean(list(means.values())),
            "rows_below_1": sum(m < 1 for m in means.values()),
            "left_out": len(set(classes) - set(means)), "by_class": by_class}


def _agreement(answers: list[dict[str, Any]]) -> dict[str, Any]:
    cells: Counter[str] = Counter()
    for entry in answers:
        judge = entry.get("judge") or {}
        if not judge.get("called") or judge.get("error"):
            continue
        statuses = {p["kp_id"]: p["status"] for p in judge["points"]}
        for point in entry["lexical"]["points"]:
            if point["status"] is None:
                continue
            lex = point["status"] == "covered"
            jdg = statuses.get(point["kp_id"]) == "covered"
            cells["both_covered" if lex and jdg else "lexical_only" if lex
                  else "judge_only" if jdg else "neither"] += 1
    total = sum(cells.values())
    agree = cells["both_covered"] + cells["neither"]
    return {"points": total, "agree": agree, "rate": round(agree / total, 4) if total else None,
            **{k: cells[k] for k in ("both_covered", "lexical_only", "judge_only", "neither")}}


def summarize(graded: GradedSet, report: Report, answers: list[dict[str, Any]],
              cfg: JudgeConfig | None) -> dict[str, Any]:
    """Ids, counts, rates and fixed strings only: never question, key-point or answer text."""
    seen = {a["id"] for a in answers}
    summary: dict[str, Any] = {
        "kind": SUMMARY_KIND, "version": 1,
        "grading_identity": dict(GRADING_IDENTITY),
        "graded_set": {"basename": graded.basename, "sha256": graded.sha256, "set_id": graded.set_id,
                       "version": graded.version, "rows": len(graded.rows),
                       "status": dict(sorted(Counter(r.status or "unset" for r in graded.rows.values()).items()))},
        "golden": {"basename": graded.golden_basename, "sha256": graded.golden_sha256,
                   "manifest_matches": graded.golden_sha256 == graded.manifest_golden_sha256},
        "report": {"basename": report.basename, "sha256": report.sha256, "rows": report.rows_total,
                   "graded_answers": len(answers), "ungraded_rows": report.ungraded},
        "rows_not_in_report": sorted(set(graded.rows) - seen),
        "lexical": {"identity": LEXICAL_IDENTITY,
                    "gates": dict(sorted(Counter(a["report_gate"] for a in answers if a["report_gate"]).items())),
                    "essential": _block(answers, "lexical", "essential"),
                    "essential_ungated": _block(answers, "lexical", "essential_ungated"),
                    "supporting": _block(answers, "lexical", "supporting")},
        "judge": None,
        "notes": list(NOTES),
    }
    if cfg is not None:
        judged = [a["judge"] for a in answers]
        faults: Counter[str] = Counter()
        for j in judged:
            faults.update(j["faults"])
        errored = [a for a in answers if a["judge"]["error"]]
        to_judge = sum(a["report_gate"] is None for a in answers)
        essential = _block(answers, "judge", "essential")
        essential["error_answers_at_0"] = sum(a["judge"]["essential"] is not None for a in errored)
        # Counts first: a mean read without them could hide error rows scored 0.
        summary["judge"] = {
            "identity": cfg.identity(graded.sha256),
            "calibration": UNCALIBRATED,
            "answers_to_judge": to_judge,
            "judged": to_judge - len(errored),
            "errored": len(errored),
            "errors": dict(sorted(Counter(j["error"] for j in judged if j["error"]).items())),
            "error_ids": sorted({a["id"] for a in errored}),
            "calls": sum(j["called"] for j in judged),
            "gates": dict(sorted(Counter(j["gate"] for j in judged if j["gate"]).items())),
            "faults": dict(sorted(faults.items())),
            "essential": essential,
            "essential_judged_only": _block([a for a in answers if not a["judge"]["error"]],
                                            "judge", "essential"),
            "supporting": _block(answers, "judge", "supporting"),
            "agreement": _agreement(answers),
        }
    return summary


# --- compare ------------------------------------------------------------------------------


def load_record(path: Path) -> dict[str, Any]:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise Refusal("record") from None
    if not isinstance(record, dict) or record.get("kind") != RECORD_KIND or not isinstance(record.get("answers"), list):
        raise Refusal("record")
    return record


def _rows(record: dict[str, Any], scorer: str) -> dict[str, tuple[str, float | None, list[str]]]:
    """id -> (class, mean essential coverage over repeats or None, sorted gate labels)."""
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for entry in record["answers"]:
        if entry.get(scorer) is not None:
            groups[entry["id"]].append(entry)
    out: dict[str, tuple[str, float | None, list[str]]] = {}
    for rid, items in groups.items():
        values = [e[scorer]["essential"] for e in items if e[scorer]["essential"] is not None]
        gates = {e["report_gate"] if scorer == "lexical" else e["judge"]["gate"] for e in items}
        out[rid] = (items[0]["query_class"], sum(values) / len(values) if values else None,
                    sorted(g for g in gates if g))
    return out


def _paired(a: dict[str, Any], b: dict[str, Any], scorer: str, seed: int, resamples: int) -> dict[str, Any]:
    rows_a, rows_b = _rows(a, scorer), _rows(b, scorer)
    paired = sorted(r for r in rows_a if r in rows_b and rows_a[r][1] is not None and rows_b[r][1] is not None)
    deltas = {r: rows_b[r][1] - rows_a[r][1] for r in paired}  # type: ignore[operator]
    pairs = [(rows_b[r][1], rows_a[r][1]) for r in paired]
    ci = ci95_paired(pairs, resamples=resamples, seed=seed)  # type: ignore[arg-type]
    by_class: dict[str, dict[str, Any]] = {}
    for cls in sorted({rows_a[r][0] for r in paired}):
        ds = [deltas[r] for r in paired if rows_a[r][0] == cls]
        by_class[cls] = {"n": len(ds), "mean_delta": round(sum(ds) / len(ds), 4)}
    both = sorted(set(rows_a) & set(rows_b))

    def mean(values: list[float]) -> float | None:
        return round(sum(values) / len(values), 4) if values else None

    return {
        "pairs": len(paired),
        "mean_a": mean([rows_a[r][1] for r in paired]),  # type: ignore[misc]
        "mean_b": mean([rows_b[r][1] for r in paired]),  # type: ignore[misc]
        "mean_delta": mean(list(deltas.values())),
        "ci95": [round(ci[0], 4), round(ci[1], 4)] if ci else None,
        "rows_up": [r for r in paired if deltas[r] > 0],
        "rows_down": [r for r in paired if deltas[r] < 0],
        "ties": sum(deltas[r] == 0 for r in paired),
        "only_in_a": sorted(r for r in rows_a if r not in paired and rows_a[r][1] is not None),
        "only_in_b": sorted(r for r in rows_b if r not in paired and rows_b[r][1] is not None),
        "gate_changes": {
            "new": [r for r in both if not rows_a[r][2] and rows_b[r][2]],
            "cleared": [r for r in both if rows_a[r][2] and not rows_b[r][2]],
            "changed": [r for r in both if rows_a[r][2] and rows_b[r][2] and rows_a[r][2] != rows_b[r][2]],
        },
        "by_class": by_class,
    }


def compare(a: dict[str, Any], b: dict[str, Any], *, seed: int = DEFAULT_SEED,
            resamples: int = DEFAULT_RESAMPLES) -> dict[str, Any]:
    """Paired statistics of B minus A by row id; refuses unlike graded sets or judges."""
    sa, sb = a.get("summary") or {}, b.get("summary") or {}

    def identity(s: dict[str, Any]) -> tuple[Any, Any, Any, Any]:
        return ((s.get("graded_set") or {}).get("sha256"), s.get("grading_identity"),
                (s.get("lexical") or {}).get("identity"), (s.get("judge") or {}).get("identity"))

    # A record without a grading identity predates it: its graded text or rules may differ.
    if not sa.get("grading_identity") or not sb.get("grading_identity"):
        raise Refusal("compare_unversioned")
    if identity(sa) != identity(sb) or identity(sa)[0] is None:
        raise Refusal("compare_identity")
    judged = sa.get("judge") is not None
    return {
        "kind": COMPARE_KIND, "version": 1, "graded_set_sha256": identity(sa)[0],
        "grading_identity": identity(sa)[1], "judge_identity": identity(sa)[3], "seed": seed, "resamples": resamples,
        "delta": "b minus a, essential coverage per row (mean over repeats)",
        "metrics": {"lexical": _paired(a, b, "lexical", seed, resamples),
                    "judge": _paired(a, b, "judge", seed, resamples) if judged else None},
        "note": "statistics only; the rule that reads them is registered separately",
    }


# --- identities -------------------------------------------------------------------------


# The source files whose exact bytes define the grading: this module (graded-text parts, both
# joins, the lexical, span and gate rules, the scores, the prompt and its assembly) and the module
# that holds gold_text, the citation-marker pattern and the reply-block pattern. Any edit to
# either, a comment included, changes both digests below.
IDENTITY_SOURCES = (Path(__file__).resolve(), Path(str(_judging.__file__)).resolve())


def source_digest(literals: Sequence[str], paths: Sequence[Path]) -> str:
    """sha256 over the literals, then each file's name and exact bytes."""
    digest = hashlib.sha256(json.dumps(list(literals)).encode("utf-8"))
    for path in paths:
        digest.update(path.name.encode("utf-8") + b"\0")
        digest.update(path.read_bytes())
    return digest.hexdigest()


# The judge identity's prompt digest: every literal prompt byte and the source files that assemble
# the text the judge sees.
PROMPT_SHA256 = source_digest(
    (JUDGE_SYSTEM, JUDGE_USER_TEMPLATE, JUDGE_POINT_TEMPLATE, JUDGE_CUE_TEMPLATE,
     JUDGE_POINT_CUE_TEMPLATE, JUDGE_NO_CUES), IDENTITY_SOURCES)

# The grading rule's identity, apart from any judge: the graded text, the lexical rule, the
# span rule, the gates and the per-answer scores. Version 1 was the body-only text (no field).
GRADING_RULE_VERSION = "2"
GRADING_IDENTITY = {"version": GRADING_RULE_VERSION,
                    "sha256": source_digest((GRADING_RULE_VERSION, LEXICAL_RULE), IDENTITY_SOURCES)}


# --- command line -------------------------------------------------------------------------


def _judge_url(raw: str) -> str:
    try:
        parts = urlsplit(raw.strip())
        _ = parts.port
    except ValueError:
        raise argparse.ArgumentTypeError("judge URL must be an http(s) URL") from None
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.password is not None or parts.query or parts.fragment):
        raise argparse.ArgumentTypeError("judge URL must be http(s), without credentials, query or fragment")
    return f"{parts.scheme}://{parts.netloc}{parts.path.rstrip('/')}"


def _bounded(kind: type[int | float], low: float, high: float) -> Callable[[str], Any]:
    def parse(raw: str) -> Any:
        try:
            value = kind(raw)
        except ValueError:
            raise argparse.ArgumentTypeError(f"expected a number from {low} to {high}") from None
        if not low <= value <= high:
            raise argparse.ArgumentTypeError(f"expected a number from {low} to {high}")
        return value
    return parse


def _judge_config(args: argparse.Namespace) -> JudgeConfig | None:
    extras = (args.judge_model, args.judge_key_file, args.judge_key_env, args.judge_header,
              args.judge_reasoning_effort)
    if args.judge_url is None:
        if any(extras):
            raise Refusal("judge_options")
        return None
    if not args.judge_model or (args.judge_key_file and args.judge_key_env):
        raise Refusal("judge_options")
    headers: list[tuple[str, str]] = []
    for raw in args.judge_header or []:
        name, sep, value = raw.partition(":")
        name = name.strip()
        if (not sep or not _HEADER_NAME_RE.fullmatch(name) or not value.strip()
                or any(part in name.casefold() for part in _SECRET_HEADER_PARTS)
                or name.casefold() == "user-agent"):
            raise Refusal("judge_options")
        headers.append((name, value.strip()))
    credential: str | None = None
    if args.judge_key_file:
        try:
            credential = Path(args.judge_key_file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise Refusal("judge_credential") from None
    elif args.judge_key_env:
        credential = os.environ.get(args.judge_key_env, "").strip()
    # It travels as a header value: printable ASCII with no whitespace, else a fixed refusal.
    if credential is not None and (not credential or not credential.isascii()
                                   or not credential.isprintable() or any(c.isspace() for c in credential)):
        raise Refusal("judge_credential")
    return JudgeConfig(url=args.judge_url, model=args.judge_model, seed=args.judge_seed,
                       max_tokens=args.judge_max_tokens, timeout_s=args.judge_timeout,
                       concurrency=args.judge_concurrency, reasoning_effort=args.judge_reasoning_effort,
                       user_agent=args.judge_user_agent, headers=tuple(headers), credential=credential)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m mainframe_rag.eval.keypoints",
        description="Key-point grading of one answers report (docs/eval.md, Key-point grading)")
    sub = p.add_subparsers(dest="command", required=True)
    g = sub.add_parser("grade", help="grade one report against the private graded set")
    g.add_argument("--graded-set", type=Path, required=True, help="private graded set (adjacent .sha256 pin)")
    g.add_argument("--golden", type=Path, default=DEV_GOLDEN_PATH, help="dev golden the rows bind to")
    g.add_argument("--report", type=Path, required=True, help="one answers-evaluation report (JSON)")
    g.add_argument("--out", type=Path, required=True,
                   help="new private grade record (mode 0600, outside any git work tree); holds spans")
    g.add_argument("--summary", type=Path, help="summary JSON: ids, counts and rates only")
    g.add_argument("--judge-url", type=_judge_url,
                   help="OpenAI-compatible base URL; /chat/completions is appended. Omit for lexical only")
    g.add_argument("--judge-model", help="judge model id sent in each request")
    g.add_argument("--judge-key-file", help="file holding the judge credential (sent as a bearer token)")
    g.add_argument("--judge-key-env", help="NAME of the environment variable holding the credential")
    g.add_argument("--judge-header", action="append", metavar="'NAME: value'",
                   help="extra non-secret request header (repeatable); credential-like names are refused")
    g.add_argument("--judge-user-agent", default=DEFAULT_USER_AGENT)
    g.add_argument("--judge-timeout", type=_bounded(float, 1, 1800), default=120.0, help="seconds per call")
    g.add_argument("--judge-max-tokens", type=_bounded(int, 1, 65536), default=4096)
    g.add_argument("--judge-seed", type=_bounded(int, 0, 2**31 - 1), default=0)
    g.add_argument("--judge-reasoning-effort", help="passed through as reasoning_effort when set")
    g.add_argument("--judge-concurrency", type=_bounded(int, 1, 8), default=1, help="calls in flight")
    c = sub.add_parser("compare", help="paired statistics of two grade records (b minus a)")
    c.add_argument("--a", type=Path, required=True)
    c.add_argument("--b", type=Path, required=True)
    c.add_argument("--summary", type=Path, help="write the comparison JSON here (default: stdout)")
    c.add_argument("--seed", type=_bounded(int, 0, 2**31 - 1), default=DEFAULT_SEED)
    c.add_argument("--resamples", type=_bounded(int, 100, 100000), default=DEFAULT_RESAMPLES)
    return p


def _write_summary(path: Path, data: dict[str, Any]) -> None:
    if _protected(path):
        raise Refusal("output")
    path.write_text(json.dumps(data, indent=1) + "\n", encoding="utf-8")


def _run_grade(args: argparse.Namespace) -> int:
    cfg = _judge_config(args)
    graded = load_graded_set(args.graded_set, args.golden)
    report = load_report(args.report, graded)
    try:
        gold_candidates.refuse_output(args.out)
    except gold_candidates.Refused:
        raise Refusal("output") from None
    if args.summary is not None and (
            _protected(args.summary) or args.summary.resolve() == args.out.resolve()):
        raise Refusal("output")
    record = grade(graded, report, cfg, progress=lambda line: print(line, file=sys.stderr))
    try:
        gold_candidates.write_private(args.out, (json.dumps(record, indent=1, sort_keys=True,
                                                            ensure_ascii=False) + "\n").encode("utf-8"))
    except gold_candidates.Refused:
        raise Refusal("output") from None
    summary = record["summary"]
    if args.summary is not None:
        _write_summary(args.summary, summary)
    lex = summary["lexical"]["essential"]
    judge = summary["judge"]
    line = f"graded answers {len(record['answers'])}"
    if judge is not None:
        reasons = ", ".join(f"{k} {v}" for k, v in judge["errors"].items()) or "none"
        line += f"; judged {judge['judged']} of {judge['answers_to_judge']}, errored {judge['errored']} ({reasons})"
    line += f"; lexical essential {lex['mean']} (rows {lex['n']})"
    if judge is not None:
        ess, only = judge["essential"], judge["essential_judged_only"]
        line += (f"; judge essential {ess['mean']} (rows {ess['n']}, {ess['error_answers_at_0']} error "
                 f"answers at 0), {only['mean']} over judged answers only (rows {only['n']}); "
                 "judge scores are uncalibrated")
    print(line)
    return 1 if judge is not None and judge["errors"] else 0


def _run_compare(args: argparse.Namespace) -> int:
    result = compare(load_record(args.a), load_record(args.b), seed=args.seed, resamples=args.resamples)
    if args.summary is not None:
        _write_summary(args.summary, result)
    else:
        print(json.dumps(result, indent=1, sort_keys=True))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return _run_grade(args) if args.command == "grade" else _run_compare(args)
    except Refusal as refusal:
        print(refusal.message(), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
