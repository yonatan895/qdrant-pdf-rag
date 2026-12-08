#!/usr/bin/env python3
"""The one reader of a release bundle's MANIFEST.txt and SHA256SUMS (docs/deploy.md section 4).

Every stage asks this module for a release fact, so no two stages can read one bundle differently.
bootstrap.sh alone keeps its own reading (it runs before a checkout exists); the differential test in
tests/test_airgap_release_facts.py holds it to this module's verdicts. Standard library only; the
shell stages run it as `python3 -I` through release_fact in common.sh.

A line ends at a newline and nowhere else, and a value is every character after the first ": ".
No line holds a character at which another reader would end a line or a field (_NOT_IN_A_LINE).

MANIFEST.txt  `key: value` lines. A line of only blanks is skipped; any other line without ": ",
              or with one of those characters, refuses the file. A fact is a key that occurs
              exactly once; `sha` is 40 lowercase hex.
              Every line that begins `origin:` or a gap field's name and a colon counts as a line of
              that name, so one with no space after that colon refuses the origin or the gap fields.
SHA256SUMS    `<64 lowercase hex><two spaces><name>` lines, a name of letters, digits, ".", "_" and
              "-", each name once. No blank line, comment, binary marker or other form, and none of
              those characters anywhere in the list.

Command line (prints the answer, one value per line; no text on a refusal, each stage prints its own):
  fact MANIFEST KEY | origin MANIFEST | gap-fields MANIFEST ORIGIN | checksum SHA256SUMS NAME | names SHA256SUMS
Exit status 0: answered. 3: the fact or entry is absent. Any other status is a refusal.
"""
from __future__ import annotations

import re
import sys
from collections.abc import Mapping, Sequence
from typing import NamedTuple

ABSENT = "absent"
ORIGINS: tuple[str, ...] = ("upstream", "gap")
GAP_FIELDS: tuple[str, ...] = ("gap_base", "gap_issue", "gap_tag", "gap_tree")
OPTIONAL_IMAGE_MEMBERS: tuple[str, ...] = (
    "oauth-proxy-image.tar",
    "openwebui-image.tar",
    "openwebui-proxy-image.tar",
)
# The bundle's members in the order pack.sh signs them; the optional images sit between the two.
_MEMBERS_BEFORE_OPTIONAL: tuple[str, ...] = (
    "bootstrap.sh",
    "repo.bundle",
    "reference-docs.tar.gz",
    "task_linux_amd64.tar.gz",
    "task-pin.txt",
    "task-LICENSE",
    "qdrant-image.tar",
    "openobserve-image.tar",
    "otelcol-image.tar",
    "app-ingest-{sha}.tar",
    "app-agent-{sha}.tar",
)
_MEMBERS_AFTER_OPTIONAL: tuple[str, ...] = (
    "MANIFEST.txt",
    "PACKING_RECORD.txt",
    "sbom.json",
    "THIRD-PARTY-NOTICES.txt",
    "sneakernet-signing.pub",
)

_BLANKS = " \t\n\r\x0b\x0c"
# What no line of either file may hold: a control character (U+0000 to U+001F, U+007F to U+009F),
# U+2028 or U+2029. These are the places where str.splitlines() ends a line other than the newline
# (CR, VT, FF, FS, GS, RS, NEL, U+2028, U+2029), the tab awk splits fields at, the NUL a shell
# variable drops, and the other control characters, so no reader of the same bytes can see a line,
# a field or a value this module does not. A space stays a value character: only `sha` and a
# checksum line were ever split at one, and each has a full form of its own. bootstrap.sh states
# the same set on bytes.
_NOT_IN_A_LINE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u2028\u2029]")
_HEX40 = re.compile(r"[0-9a-f]{40}")
_GAP_FIELD_FORMS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("gap_base", _HEX40),
    ("gap_tree", _HEX40),
    ("gap_issue", re.compile(r"GL#[0-9]+")),
    ("gap_tag", re.compile(r"[A-Za-z0-9._/-]+")),
)
_SUMS_LINE = re.compile(r"([0-9a-f]{64})  ([A-Za-z0-9._-]+)")
_FIELD_GAP = re.compile(r"[ \t]+")


class Refused(ValueError):
    """A refusal. `reason` is ABSENT or names the broken rule; `detail` names the key or member."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(f"{reason} {detail}".strip())
        self.reason = reason
        self.detail = detail


class ImageFacts(NamedTuple):
    """One role's image reference, archive manifest digest and config digest (None: no such fact)."""

    ref: str | None
    digest: str | None
    config_digest: str | None


def manifest_pairs(text: str) -> list[tuple[str, str]]:
    """Every `key: value` line of a MANIFEST, in file order."""
    pairs: list[tuple[str, str]] = []
    for line in text.split("\n"):
        if not line.strip(_BLANKS):
            continue
        key, separator, value = line.partition(": ")
        if not separator or _NOT_IN_A_LINE.search(line):
            raise Refused("manifest-line")
        pairs.append((key, value))
    return pairs


def parse_manifest(text: str) -> tuple[dict[str, str], dict[str, int]]:
    """The last value and the number of lines of every key."""
    values: dict[str, str] = {}
    counts: dict[str, int] = {}
    for key, value in manifest_pairs(text):
        counts[key] = counts.get(key, 0) + 1
        values[key] = value
    return values, counts


def facts(text: str) -> dict[str, str]:
    """Every fact of a MANIFEST: the keys that occur exactly once. A repeated key is no fact."""
    values, counts = parse_manifest(text)
    return {key: value for key, value in values.items() if counts[key] == 1}


def fact(text: str, key: str) -> str:
    """One fact by name."""
    values, counts = parse_manifest(text)
    if key not in counts:
        raise Refused(ABSENT, key)
    if counts[key] != 1:
        raise Refused("repeated", key)
    if key == "sha" and not _HEX40.fullmatch(values[key]):
        raise Refused("sha")
    return values[key]


def _lines_named(text: str, name: str) -> list[tuple[str, str]]:
    """The lines that begin `<name>:`, whether or not a space follows that colon."""
    return [(key, value) for key, value in manifest_pairs(text) if key == name or key.startswith(f"{name}:")]


def origin(text: str) -> str:
    """The release origin: exactly one line begins `origin:`, and it is `origin: upstream` or `origin: gap`."""
    lines = _lines_named(text, "origin")
    if not lines:
        raise Refused(ABSENT, "origin")
    if len(lines) != 1 or lines[0][0] != "origin" or lines[0][1] not in ORIGINS:
        raise Refused("origin")
    return lines[0][1]


def gap_fields(text: str, release_origin: str) -> dict[str, str]:
    """The gap fields that go with an origin: none for upstream, each once and well formed for gap."""
    named = {field: _lines_named(text, field) for field in GAP_FIELDS}
    if release_origin == "upstream":
        if any(named.values()):
            raise Refused("gap-on-upstream")
        return {}
    if release_origin != "gap":
        raise Refused("origin")
    for field in GAP_FIELDS:
        if [key for key, _ in named[field]] != [field]:
            raise Refused("gap-count", field)
    for field, form in _GAP_FIELD_FORMS:
        if not form.fullmatch(named[field][0][1]):
            raise Refused("gap-value", field)
    return {field: named[field][0][1] for field in GAP_FIELDS}


def image(text: str, role: str) -> ImageFacts:
    """The image facts of one role (qdrant, agent, ingest, openobserve, otelcol, oauth_proxy, ...)."""
    known = facts(text)
    return ImageFacts(known.get(role), known.get(f"{role}_digest"), known.get(f"{role}_config_digest"))


def member_names(sha: str, optional: Sequence[str] = ()) -> list[str]:
    """The members of the bundle of one commit, with the optional images that are named."""
    names = [name.format(sha=sha) for name in _MEMBERS_BEFORE_OPTIONAL]
    names += [name for name in OPTIONAL_IMAGE_MEMBERS if name in optional]
    names += _MEMBERS_AFTER_OPTIONAL
    return names


def _sums_lines(text: str) -> list[str]:
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    return lines


def parse_sums(text: str) -> dict[str, str]:
    """The checksum of every listed name, in file order."""
    sums: dict[str, str] = {}
    for line in _sums_lines(text):
        if not line:
            raise Refused("sums-blank")
        match = _SUMS_LINE.fullmatch(line)
        if not match:
            raise Refused("sums-line")
        if match[2] in sums:
            raise Refused("sums-repeated", match[2])
        sums[match[2]] = match[1]
    return sums


def checksum(text: str, name: str) -> str:
    """The checksum entry of one name, whatever other form a line of the list has: the name is the
    second blank-separated word of exactly one line, and that line has the one accepted form."""
    if _NOT_IN_A_LINE.search(text):
        raise Refused("sums-entry", name)
    entries = [line for line in _sums_lines(text) if _FIELD_GAP.split(line.strip(" \t"))[1:2] == [name]]
    if not entries:
        raise Refused(ABSENT, name)
    match = _SUMS_LINE.fullmatch(entries[0])
    if len(entries) != 1 or not match:
        raise Refused("sums-entry", name)
    return match[1]


def optional_members(sums: Mapping[str, str], sha: str) -> tuple[str, ...]:
    """The optional images a checksum list names; the list must name exactly the bundle's members."""
    optional = tuple(name for name in OPTIONAL_IMAGE_MEMBERS if name in sums)
    if set(sums) != set(member_names(sha, optional)):
        raise Refused("members")
    return optional


def members(manifest_text: str, sums_text: str) -> dict[str, str]:
    """The member list with checksums: exactly the members of the commit the MANIFEST names."""
    sums = parse_sums(sums_text)
    optional_members(sums, fact(manifest_text, "sha"))
    return sums


def main(argv: Sequence[str]) -> int:
    try:
        command, path, *rest = argv
        with open(path, "rb") as handle:
            # UTF-8, as release.py reads the files, so every stage judges the same characters. A
            # byte that is not UTF-8 is kept as it is and written back unchanged.
            text = handle.read().decode("utf-8", "surrogateescape")
        if command == "fact" and len(rest) == 1:
            answer = [fact(text, rest[0])]
        elif command == "origin" and not rest:
            answer = [origin(text)]
        elif command == "gap-fields" and len(rest) == 1:
            answer = list(gap_fields(text, rest[0]).values())
        elif command == "checksum" and len(rest) == 1:
            answer = [checksum(text, rest[0])]
        elif command == "names" and not rest:
            answer = list(parse_sums(text))
        else:
            return 2
    except Refused as refusal:
        return 3 if refusal.reason == ABSENT else 2
    except (OSError, ValueError):
        return 2
    sys.stdout.buffer.write("".join(f"{line}\n" for line in answer).encode("utf-8", "surrogateescape"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
