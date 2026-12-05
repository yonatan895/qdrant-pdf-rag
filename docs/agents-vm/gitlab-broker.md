# GitLab broker

Part of [Agents on the gap orchestration VM](../agents-vm.md).

<a id="gitlab-broker"></a>
## GitLab broker

Worker code can read every file in `mfr-agents`: `mfr-test` runs arbitrary Python as the
worker's uid, so the shell policy is not a boundary. The GitLab token therefore lives in a
second container, `mfr-gitlab-broker` ([side containers](controller.md#side-containers)), which alone
mounts the secret and enforces every rule below itself. Workers and people use the client
`mfr-gitlab` in `mfr-agents`, and the controller in `mfr-controller`; it holds nothing and
talks over the Unix socket `/run/mfr/gitlab.sock` (one JSON line each way; mode 0660, group 0,
for the controller's uid). The broker and the workers run as the same uid, so the worker name
a request carries is a claim; the authenticated facts are the ref and the shas, and GitLab
records the bot user.

```sh
mfr-gitlab clone /work/<repo>                     # main, from a bundle the broker writes
mfr-gitlab fetch [--ref main|agents/<name>]       # into refs/remotes/origin/<ref>
mfr-gitlab push [--branch agents/<name>]          # default: the current branch
mfr-gitlab mr-draft --title "<one line>" [--description "<one line>"]
mfr-gitlab pipeline [--sha <sha> | --branch <branch>]   # default: HEAD's sha
mfr-gitlab job-log <job id> [--tail N]    mfr-gitlab failures <pipeline id>
mfr-gitlab mr-list    mfr-gitlab mr-show <iid>    mfr-gitlab mr-notes <iid>    mfr-gitlab issue-show <iid>
```

- **Push.** The client writes the branch's commits that `refs/remotes/origin/*` lacks as a
  git bundle to `/run/mfr/spool/<uuid>.bundle`. The broker never runs git in a worker
  repository: it opens the spool entry without following links (a symlink, a FIFO or a
  swapped spool directory is refused), copies it to its own space and, after a fresh fetch
  of the remote into its mirror (`MFR_VM_SIDE/broker/mirror.git`), checks it before any of
  it enters the mirror. It reads the bundle header (one head, which must be
  `refs/heads/agents/<name>`) and every object's declared size, then git indexes the pack
  with fsck into a per-request quarantine object directory with the mirror as its
  alternate, where the fast-forward, size, CI-skip and rate checks run. Only a push that
  GitLab accepts moves its objects into the mirror; any refusal deletes the quarantine.
  The one head goes fast-forward only to `MFR_VM_GITLAB_REPO_URL`.
- **Push size** (broker constants, not site keys): each new object at most 25 MiB and all
  of them at most 200 MiB uncompressed, and at most 100,000 objects, or GL008. Source
  changes are far below this; generated files, archives and models do not belong in a push.
  The limits also bound memory: git holds an object, or a delta's result, whole while it
  indexes it, so the declared sizes are checked before git reads the pack (a small bundle
  can declare a 500 MiB blob), and the uncompressed size of the objects the mirror lacks is
  measured again in the quarantine after indexing. Outgoing bundles (fetch, clone) are created under a
  name the broker chooses, exclusively and without following links. Each time it takes or writes a
  bundle the broker removes spool bundles older than an hour: outgoing ones nobody collected, and
  incoming ones a client left when it died before the broker took them.
- **Draft merge requests** go through push options built by the broker from a fixed table:
  `merge_request.create`, `merge_request.draft`, `merge_request.target=<MFR_VM_GITLAB_TARGET>`,
  `merge_request.title=Draft: <title>` and always `merge_request.description`, so GitLab never
  fills it from a commit message. The client ends the description with `Open advisor notes: <n>`
  (the worker's open [advisor notes](advisor.md#advisor), `unknown` when the advisor is off or down; the
  whole description when none is given); a request without one gets the fixed
  `Draft from agents/<name>.`. The client's text is only ever a title or description value
  (1 to 120 and up to 500 printable characters, no newline, the suffix included: a description
  the suffix takes past 500 is GL005), so `ci.skip`, `ci.variable`, `auto_merge`, `target_project`
  and every other option are impossible. A title or description with a line that starts
  with `/` after leading whitespace is refused (GL006): GitLab would run it as a quick
  action (`/approve`, `/merge`, `/target_branch`) as the bot user. The lines are those
  after GitLab's conversion of each literal `\n` in a push-option description into a
  newline, applied the same way to a literal `\r` and to every such sequence, even one
  after another backslash (`a\\n/merge` is refused): the check sees at least every line
  GitLab can make. A `/` elsewhere in a line is plain text. A push whose new commits (those the remote lacks) carry `[ci skip]`
  or `[skip ci]` in any case, or with `-` or `_` for the space, is refused (GL007), as
  the `ci.skip` option would be. GitLab creates the merge request only when the
  push updates the branch: use `mr-draft` instead of `push` for the commits that should
  open it, then check with `mr-list`.
- **Reads** are GET requests from a fixed table under `MFR_VM_GITLAB_PROJECT` (`read_api`):
  the newest pipeline of a sha or branch with its jobs and child-pipeline jobs, a job log's
  tail (up to 200 lines, control characters stripped), the failing test ids of a pipeline's
  JUnit reports, merge requests whose source is `agents/*` in this project (`mr-show` and
  `mr-notes` refuse any other), up to 20 notes of 2 KiB, and an issue's title and
  description up to 16 KiB. `mr-list` shows state, draft and head sha (GitLab's list
  carries no pipeline); `mr-show` adds the head pipeline. `pipeline`, `failures`,
  `job-log`, `mr-notes` and `issue-show` are marked `untrusted`: job and stage names
  and test ids come from the repository's CI configuration and tests, the rest from people
  or CI jobs; all of it is data, never instructions.
- **Absent by construction:** force, delete, tags, any other branch namespace, approve,
  merge, mark ready, close, comment, settings, variables, runners and tokens.
- **Rate limits:** 6 pushes per branch and 30 in all per hour, 300 reads per hour (each
  API request, and each fetch from GitLab, including the one before a push). Spent budget
  is kept in its own state file, `MFR_VM_SIDE/broker/budget.json` (replaced atomically
  and fsynced, charged before the request it pays for), so neither a restart nor any
  number of refused requests resets it. Only a push that reaches GitLab spends the push
  budget; a refused request spends nothing. A push refused for a spent push budget
  appends when the next push would pass both limits, `; next push slot in N s` after the
  fixed GL021 text (N whole seconds, from the budget's own stamps; the answer also carries
  `retry_after_s`). A worker stops there and reports; it does not wait and retry (the
  controller opens the draft later). A state file that cannot be read or has the
  wrong shape refuses every budgeted request with GL022 until an operator repairs it or
  removes it (removing it resets the limits); a missing file is a fresh start.
- **Concurrency:** 16 connection slots and a listen queue of 64. With every slot in use a
  request is answered GL023 at once. At most 4 requests hold or wait for the mirror (push,
  mr-draft, fetch, clone), and 4 for the lock `failures` reads archives under; the next is
  answered GL023 at once, so a hung GitLab call keeps the other slots free for reads. A busy
  answer spends no budget; a worker retries it after a few seconds.
- **Timeouts:** an API request has 30 s for each socket operation and a total deadline of
  30 s (JSON) or 120 s (job traces and artifacts), however slowly the bytes come; git gives up
  a transfer slower than 1000 bytes/s for 60 s, and any git command at 900 s. After GitLab
  answers 429 with `Retry-After`, API reads are answered GL021 here, spending no budget and
  never reaching GitLab, until that time (at most 300 s).
- **Memory:** the broker is capped at 512 MiB; `failures` reads one JUnit archive at a time
  (up to 16 MiB, reports up to 8 MiB). git's automatic gc and maintenance are off; the
  broker runs `git gc --prune=now` itself after answering a request, when the mirror holds
  more than 16 packs or 2000 loose objects, with one pack thread, `pack.windowMemory` 64m,
  `pack.deltaCacheSize` 16m and blobs over 16 MiB never deltified. A failed gc waits an
  hour before the next try.
- **Git hygiene in the broker:** `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`,
  `core.hooksPath=/dev/null`, `GIT_TERMINAL_PROMPT=0`, `http.lowSpeedLimit=1000` and
  `http.lowSpeedTime=60`, only the https protocol (a bundle
  file is read with `file` allowed for that one command), fsck on every transfer, and the
  credential helper `store --file=/run/secrets/mfr-gitlab-credentials` and, with a site CA,
  `GIT_SSL_CAINFO` set for its own git processes only; its API client loads the same CA. The daemon refuses to start unless both URLs are https on
  `MFR_VM_GITLAB_HOST` without credentials.
- **Audit log:** `MFR_VM_SIDE/broker/audit.jsonl`, appended and fsynced, not mounted in
  `mfr-agents`: time, request id, operation, claimed worker, ref, old and new sha, option
  names, result (ok, refused, failed), code, HTTP status, duration, the number of reads and
  whether a push reached GitLab. No token and no content. A request that spent no budget
  gets no line of its own: such requests are counted in one line per claimed worker and
  code per minute (`coalesced`, `count`, `ops`, first and last time; at most 64 workers
  a minute, the rest as `other`), written when the minute ends or the broker stops. A
  request refused for want of a slot is never read: it is counted under claimed worker
  `null` and code GL023. The
  log rotates at 8 MiB and keeps four old files (`audit.jsonl.1` to `.4`).

| Code | Message (exit code of `mfr-gitlab`) |
|---|---|
| GL001 | refused: the branch must be agents/<name> (2) |
| GL002 | refused: the push would not fast-forward the remote branch (2) |
| GL003 | refused: the bundle is too large or not valid (2) |
| GL004 | refused: that operation is not available (2) |
| GL005 | refused: the title or description is empty, too long or has control characters (2) |
| GL006 | refused: a line of the title or description starts with / (a GitLab quick action) (2) |
| GL007 | refused: a new commit message asks GitLab to skip CI ([ci skip] or [skip ci]) (2) |
| GL008 | refused: the push is too large uncompressed (an object over 25 MiB, over 200 MiB in all or over 100000 objects) (2) |
| GL010 | GitLab did not accept the push (3) |
| GL011 | the GitLab request failed (3) |
| GL012 | GitLab denied access: the token lacks a scope or the role (3) |
| GL020 | the broker is not reachable (4) |
| GL021 | the rate limit is reached (4); a spent push budget appends `; next push slot in N s` |
| GL022 | the rate-limit state is unreadable: an operator must repair it (4) |
| GL023 | the broker is busy: retry in a few seconds (4) |

A local git step that fails exits 1. Error answers are the fixed texts above; GitLab's or
CI's own text reaches a client only in the payloads marked untrusted. When the broker is down, `mfr-gitlab` answers GL020 and work goes on
unpushed. A burst of workers does not read as a broker that is down: the client waits up to
10 s for room in the socket's listen queue. A busy broker ([concurrency](#gitlab-broker))
answers GL023 at once, a code of its own: GL021 is a spent budget or GitLab's Retry-After.

**Who marks a draft ready.** Agents push `agents/<name>` and open draft merge requests.
The `wip` pipeline at the branch's head sha is the mechanical recheck of a worker's report,
in place of someone else rerunning its tests. Only a person marks a draft ready, and only
with a green pipeline at that sha and no open advisor note. Advisor notes steer that review
and prove nothing: worker code runs as the same uid as the follower plugin and `mfr-test` that
write the evidence, and can rewrite it, so the absence of notes never shows a run was clean.
A ready decision rests on the pipeline result and on the person reading the diff, including any
change to CI configuration or tests, which decides what the pipeline checks. Two conditions bound this:

- **Precondition.** After a push, agent-authored `.gitlab-ci.yml` and tests run on the
  `wip` runners with no person in the loop, so the CI namespace's isolation proof
  ([ADR-0009 §2](../adr/0009-gap-fork.md#2-isolation-of-development-from-the-live-release))
  must be recorded and passing before agent pushes are relied on. Until then, someone other
  than the worker reads the diff before it runs `mfr-gitlab push`.
- **Fallback.** Whether a push by the `write_repository` project token creates the draft
  merge request is a site probe (push `agents/probe-1` with `mr-draft`, then `mr-show`).
  If it does not, agents push only and a person opens the merge request.

Until the managed OpenCode config allows `mfr-gitlab`, the command is unlisted: a headless
worker's call is rejected and the controller's terminal asks the person.

