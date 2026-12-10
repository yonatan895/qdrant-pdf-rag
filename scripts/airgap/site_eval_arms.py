#!/usr/bin/env python3
"""SITE_EVAL_ARMS against the operator key registry and this site's serving values: the check
validate and deploy run (preflight.sh, before the release values are rendered) and
airgap:config check runs. Unset prints nothing and checks nothing. A refusal is one fixed line,
"FAIL: " and a message naming an arm by its position and a registry key at most, never the
value; exit 1.

The value reaches the chart as the operator typed it (the night parses it the same way this
check does); this module rewrites nothing. Stdlib only (`python3 -I` on the bastion): the
grammar and the allow-list live in src/mainframe_rag/eval/site_arms.py, which the night imports
and this module loads as a file."""

from __future__ import annotations

import os
import re
import sys
from collections.abc import Mapping
from typing import Any

try:
    from scripts.airgap import operator_keys
except ModuleNotFoundError:
    # Run as a file (python3 -I): the sibling, searched after the standard library.
    sys.path.append(os.path.dirname(os.path.abspath(__file__)))
    import operator_keys  # type: ignore[no-redef]


def _site_arms() -> object:
    """src/mainframe_rag/eval/site_arms.py, loaded as a file: the one allow-list of keys an
    arm may set, shared with the night (stdlib only; the bastion cannot import the package)."""
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parents[2] / "src" / "mainframe_rag" / "eval" / "site_arms.py"
    spec = importlib.util.spec_from_file_location("_site_eval_arms", path)
    if not path.is_file() or spec is None or spec.loader is None:
        raise ValueError("SITE_EVAL_ARMS cannot be checked: src/mainframe_rag/eval/site_arms.py "
                         "is not in this checkout")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def site_eval_arms(values: Mapping[str, str], text: str) -> str:
    """SITE_EVAL_ARMS as the night reads it (each arm's keys sorted, integers without leading
    zeros), or ValueError with a fixed message that names an arm by its position and a registry
    key at most, never the supplied text. Refused: the grammar; a key that is not an operator
    key or not on the allow-list; a value outside the key's registered range; a key set to the
    serving value (an arm must change what it names); a rerank arm without the reranker's
    endpoint, a research-mode key while research mode stays off, an effort the served template
    does not list. The night refuses the same list's grammar and allow-list itself."""
    arms_module: Any = _site_arms()
    if text in (arms_module.NO_ARMS, arms_module.RELEASE_LIST):
        # The release list's arms a site cannot run are skipped by the night, not refused.
        return text
    registry = operator_keys.OPERATOR_KEYS_BY_NAME
    try:
        arms = arms_module.parse_arms(text, operator_keys=registry)
    except arms_module.ArmError as exc:
        raise ValueError(str(exc)) from None
    efforts = (values.get("LLM_REASONING_EFFORTS", "") or str(registry["LLM_REASONING_EFFORTS"].default)).split(",")

    def serving(key: str) -> str:
        raw = values.get(key, "").strip()
        if raw != "":
            return str(int(raw)) if raw.isdigit() else raw.lower()
        default = registry[key].default
        return str(default).lower() if isinstance(default, bool) else str(default)

    for number, arm in enumerate(arms, start=1):
        keys = dict(arm)
        for key, value in arm:
            entry = registry[key]
            where = f"SITE_EVAL_ARMS arm {number}: {key}"
            if entry.key_type == "bool" and value not in ("true", "false"):
                raise ValueError(f"{where} must be true or false")
            if entry.key_type == "enum" and value not in entry.allowed_values:
                raise ValueError(f"{where} must be one of {', '.join(entry.allowed_values)}")
            if entry.key_type == "int" and not (value.isdigit() and (
                    entry.min_value is None or int(value) >= entry.min_value) and (
                    entry.max_value is None or int(value) <= entry.max_value)):
                raise ValueError(f"{where} must be an integer from {entry.min_value} to {entry.max_value}")
            if value == serving(key):
                raise ValueError(f"{where} is set to the serving value; an arm must change what it names")
            if key.startswith("LLM_REASONING_EFFORT_") and value not in efforts:
                raise ValueError(f"{where} is an effort LLM_REASONING_EFFORTS does not list")
        if keys.get("RERANK_ENABLED") == "true" and not values.get("RERANK_BASE_URL"):
            # The pod carries the serving environment only: no reranker endpoint, no rerank arm.
            raise ValueError(f"SITE_EVAL_ARMS arm {number} turns RERANK_ENABLED on, but "
                             "RERANK_BASE_URL is not set at the site")
        research = keys.get("RESEARCH_MODE_ENABLED", serving("RESEARCH_MODE_ENABLED"))
        if arms_module.research_arm(arm) and research != "true" and "RESEARCH_MODE_ENABLED" not in keys:
            raise ValueError(f"SITE_EVAL_ARMS arm {number} sets a research-mode key while "
                             "RESEARCH_MODE_ENABLED stays off")
        deadline = values.get("REQUEST_DEADLINE_S", "")
        if keys.get("RESEARCH_MODE_ENABLED") == "true" and not (
                re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", deadline) and float(deadline) > 0):
            # The agent refuses research mode without a request deadline.
            raise ValueError(f"SITE_EVAL_ARMS arm {number} turns RESEARCH_MODE_ENABLED on, but "
                             "REQUEST_DEADLINE_S is not set above 0 at the site")
    return arms_module.render(arms)


def main() -> int:
    text = os.environ.get("SITE_EVAL_ARMS", "")
    if text == "":
        return 0
    try:
        site_eval_arms(os.environ, text)
    except ValueError as exc:
        print(f"FAIL: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
