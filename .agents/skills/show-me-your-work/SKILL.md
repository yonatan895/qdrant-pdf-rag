---
name: show-me-your-work
description: Keep an append-only decision log (ts, phase, decision, why, evidence, result) for unattended or multi-phase runs, audit it against the transcript and have a fresh-context reviewer scan it before handing back. Use only when asked (/show-me-your-work).
---

Read the [pinned workflow](../../vendor/pstack-skills/show-me-your-work/SKILL.md).
Apply these repository-specific interpretations where it differs:

- The log stays out of git: keep it in a scratch directory outside the worktree,
  never `decisions.tsv` or `.audit/` in the checkout. Cells carry ids, paths,
  SHAs and counts only, never manual text or secrets. Evidence the reviewer needs
  goes in the PR body.
- The helper is
  [log.sh](../../vendor/pstack-skills/show-me-your-work/scripts/log.sh); run it as
  `bash .agents/vendor/pstack-skills/show-me-your-work/scripts/log.sh <logfile> <phase> <decision> <why> <evidence> <result>`
  from the repository root.
- The upstream `unslop` skill is not installed; write plainly. The
  encode-lessons principle is
  [principle-encode-lessons-in-structure](../principle-encode-lessons-in-structure/SKILL.md).
- The upstream `agent-transcripts/` and `~/.cursor/projects/` paths do not apply:
  transcripts are under `~/.claude/projects/`; read only this run's.
- The cross-vendor reviewer becomes a fresh-context reviewer subagent on another
  model tier than the author; the `poteto-mode` Subagents section is not
  installed, so the task brief sets the tier. The Attention section names that
  tier.
