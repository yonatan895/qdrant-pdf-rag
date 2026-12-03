"""bash always; dash where installed and always on GitHub, so a dash-less runner fails rather than
dropping the proof. The kit image has no dash: bash only, never a skip (check_junit_clean.py)."""
from __future__ import annotations

import os
import shutil
from collections.abc import Callable, Mapping


def posix_shells(environ: Mapping[str, str] | None = None,
                 which: Callable[[str], str | None] = shutil.which) -> tuple[str, ...]:
    environ = os.environ if environ is None else environ
    if which('dash') or environ.get('GITHUB_ACTIONS') == 'true':
        return ('bash', 'dash')
    return ('bash',)
