"""Job-step proof shells: GitLab and the kit image run bash; GitHub's and Debian's `sh` is dash.

bash is always collected; dash where installed and always on GitHub, so a runner without dash
fails ("dash is required") rather than dropping the proof. The dash-less kit image collects
bash cases only, never a skip (check_junit_clean.py rejects skips)."""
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
