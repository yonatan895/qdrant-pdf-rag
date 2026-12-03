"""Text-free receipts for the read-only site probes: one JSON line per check plus a summary.

String values must match SAFE_VALUE_RE so free text cannot be stored whole; keeping short
identifiers (users, hosts, datasets) out is each probe's job. scripts/gap/sign_vault.py
carries a test-pinned copy. Exit codes: 0 no failure, 1 failed, 2 refused, 3 probe error.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import IO

SCHEMA_VERSION = 1
STATUSES: tuple[str, ...] = ("pass", "fail", "inconclusive")
CHECK_ID_RE = re.compile(r"^[a-z][a-z0-9_]{0,15}\.[a-z][a-z0-9_]{0,47}$")
FIELD_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
SAFE_VALUE_RE = re.compile(r"^[A-Za-z0-9_.+=-]{0,64}$")
RESERVED_FIELDS = frozenset({"probe", "check", "status"})
EXIT_OK, EXIT_FAILED, EXIT_REFUSED, EXIT_PROBE_ERROR = 0, 1, 2, 3
PROBE_ERROR = "probe_error"

FieldValue = bool | int | str | None


class ReceiptError(ValueError):
    """A record that would break the text-free contract (a probe bug)."""


def _checked_value(name: str, value: object) -> FieldValue:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, str) and SAFE_VALUE_RE.fullmatch(value):
        return value
    raise ReceiptError(f"receipt field {name} is not a boolean, integer or safe token")


def exception_class_name(exc: BaseException) -> str:
    """The class name of `exc` as a safe token; never its message."""
    name = type(exc).__name__
    return name if name and SAFE_VALUE_RE.fullmatch(name) else "unnamed"


class Receipt:
    """The records of one probe run, in check order."""

    def __init__(self, probe: str) -> None:
        if not FIELD_RE.fullmatch(probe):
            raise ReceiptError("invalid probe name")
        self.probe = probe
        self.records: list[dict[str, FieldValue]] = []
        self.error_class: str | None = None

    def add(self, check: str, status: str, **fields: object) -> None:
        if not CHECK_ID_RE.fullmatch(check) or not check.startswith(f"{self.probe}."):
            raise ReceiptError("invalid check id")
        if status not in STATUSES:
            raise ReceiptError("invalid status")
        record: dict[str, FieldValue] = {"probe": self.probe, "check": check, "status": status}
        for name, value in fields.items():
            if not FIELD_RE.fullmatch(name) or name in RESERVED_FIELDS:
                raise ReceiptError("invalid receipt field name")
            record[name] = _checked_value(name, value)
        self.records.append(record)

    def status_of(self, check: str) -> str | None:
        for record in self.records:
            if record["check"] == check:
                return str(record["status"])
        return None

    def abort(self, exc: BaseException, checks: Iterable[str] = ()) -> None:
        """Keep finished records, mark unrecorded `checks` inconclusive `probe_error`, and
        keep only the exception's class."""
        if self.error_class is None:
            self.error_class = exception_class_name(exc)
        for check in checks:
            if self.status_of(check) is None:
                self.add(check, "inconclusive", reason=PROBE_ERROR)

    def summary(self) -> dict[str, FieldValue]:
        counts = {status: 0 for status in STATUSES}
        for record in self.records:
            counts[str(record["status"])] += 1
        if counts["fail"]:
            overall = "fail"
        elif counts["inconclusive"]:
            overall = "inconclusive"
        else:
            overall = "pass"
        summary: dict[str, FieldValue] = {
            "probe": self.probe,
            "check": f"{self.probe}.summary",
            "status": "error" if self.error_class else overall,
            "schema": SCHEMA_VERSION,
            **counts,
        }
        if self.error_class:
            summary[PROBE_ERROR] = True
            summary["error_class"] = self.error_class
        return summary

    def exit_code(self) -> int:
        if self.error_class:
            return EXIT_PROBE_ERROR
        failed = any(record["status"] == "fail" for record in self.records)
        return EXIT_FAILED if failed else EXIT_OK

    def lines(self) -> list[str]:
        return [_dumps(record) for record in [*self.records, self.summary()]]


def _dumps(record: Mapping[str, FieldValue]) -> str:
    return json.dumps(record, sort_keys=False, separators=(",", ":"))


def write_receipt(receipt: Receipt, stream: IO[str], path: Path | None = None) -> None:
    """Print the receipt; with `path`, also write it as a 0600 file (symlinks refused)."""
    text = "".join(f"{line}\n" for line in receipt.lines())
    stream.write(text)
    stream.flush()
    if path is None:
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    try:
        os.fchmod(fd, 0o600)
    except OSError:
        os.close(fd)
        raise
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
