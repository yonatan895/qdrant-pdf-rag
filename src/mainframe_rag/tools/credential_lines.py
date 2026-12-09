"""Literal credentials in source lines: one pattern shared by the offline converters.

A value naming a variable (&PW, $PW, %PW%, <pw>) is not a literal. Standard library only, so
a tool that must not load the PDF library can share the converter's rule.
"""

from __future__ import annotations

import re
from collections.abc import Sequence

# Literal credentials on keyword operands (PASSWORD=..., API_KEY: ...).
SECRET_RE = re.compile(
    r"\b(?:PASSWORD|PASSWD|PASSWRD|PASSPHRASE|NEWPASS|PWD|PASS|API_?KEY|SECRET|TOKEN)"
    r"\s*[=:]\s*['\"]?(?P<value>[^\s,;)'\"]{3,})",
    re.IGNORECASE,
)
NOT_LITERAL = ("&", "$", "%", "<", "{", "*", "(")


def secret_lines(lines: Sequence[str]) -> list[int]:
    """1-based numbers of the lines holding a literal credential."""
    found = []
    for number, line in enumerate(lines, 1):
        for match in SECRET_RE.finditer(line):
            if not match.group("value").startswith(NOT_LITERAL):
                found.append(number)
                break
    return found
