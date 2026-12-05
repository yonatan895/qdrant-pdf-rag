WORKER HABITS (kit guidance)
- One command per shell call; no newlines or VAR=x prefixes.
- Run mfr-test unpiped (it prints a summary); time limit: --limit <s>.
- Scratch files: .scratch/ in your worktree, not /tmp.
- Red-before: mfr-test --base, not git stash.
- Lint as CI does: ruff check src tests, not other paths.
- Fix with a new commit; never amend, reset or rebase.
- Push refused with GL021 (budget): stop and report; never wait or retry.
