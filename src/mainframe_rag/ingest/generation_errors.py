"""Refusals, read failures and exit codes of the retained-generation commands.
Not in `generations`: `python -m` loads that as `__main__`, so its classes would
differ from the ones `disposal` imports and a refusal would miss its handler."""

from __future__ import annotations

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_UNREADABLE = 3
EXIT_REFUSED = 4


class Refused(Exception):
    """A fixed operator-facing refusal (exit 4); nothing further changes."""


class Unreadable(Exception):
    """A read, or a write or delete readback, could not be confirmed (exit 3); fixed text only."""
