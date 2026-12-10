"""The z/OS data set name grammar (ADR-0012 D1, D2), shared by the docs-path read target, the
search's dotted-name phrase match (docs/retrieval.md#dotted-name-phrase) and the name sweep
(docs/retrieval.md#name-sweep).

ASCII classes, no IGNORECASE, so a Unicode look-alike never folds into a name. Outside the
extraction rules (ingest/rules_version.py): nothing stored is derived from it.
"""

from __future__ import annotations

import re

MVS_QUALIFIER = r"[A-Z#$@][A-Z0-9#$@-]{0,7}"
# A member, procedure or program name: one to eight characters, not starting with a digit.
MVS_MEMBER = r"[A-Z#$@][A-Z0-9#$@]{0,7}"
# A data set name (group 1) and an optional member (group 2).
MVS_NAME_RE = re.compile(
    rf"({MVS_QUALIFIER}(?:\.{MVS_QUALIFIER})+)(\({MVS_MEMBER}\))?"
)
MVS_DSN_MAX = 44
