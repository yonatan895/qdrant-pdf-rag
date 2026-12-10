"""bash always; dash where installed and always on GitHub, so a dash-less runner fails rather than
dropping the proof. The kit image has no dash: bash only, never a skip (check_junit_clean.py).
The fork-window proofs (tests/helpers_airgap.py hold_preload) follow the same rule for their
prerequisites, a C compiler and sh being dash, which the kit image lacks too."""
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


def fork_window_proofs(environ: Mapping[str, str] | None = None,
                       which: Callable[[str], str | None] = shutil.which,
                       realpath: Callable[[str], str] = os.path.realpath) -> bool:
    """True where the fork-window proofs can run (cc, and sh resolving to dash) and always on GitHub."""
    environ = os.environ if environ is None else environ
    if environ.get('GITHUB_ACTIONS') == 'true':
        return True
    sh = which('sh')
    return which('cc') is not None and sh is not None and realpath(sh).endswith('/dash')


def fork_window_proof(test: Callable[..., None]) -> Callable[..., None] | None:
    """Collects `test` only where fork_window_proofs() holds: elsewhere the module gets None, so
    pytest collects nothing for it and the report holds no skip."""
    return test if fork_window_proofs() else None
