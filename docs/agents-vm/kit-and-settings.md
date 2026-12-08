# Kit image contents and required settings

Part of [Agents on the gap orchestration VM](../agents-vm.md).

## What the kit image holds

| Item | In the image | Pin and check |
|---|---|---|
| herdr-core 0.1.22 | `/usr/local/bin/herdr-core` and the link `hc` (the remote-machine probe looks for `herdr-core`) | `images/devkit/agents/herdr-core-pin.txt`: archive, binary, LICENSE and THIRD-PARTY-NOTICES digests |
| OpenCode 2.4.4 | `/usr/local/bin/opencode` | `images/devkit/agents/opencode-pin.txt`: archive and binary digests; the licence is the v2.4.4 tag's `LICENSE` (the archive has none), kept as `opencode-LICENSE` |
| Search and inspection tools | `rg` (ripgrep 15.2.0), `fd` 10.5.2, `ast-grep` 0.51.3 (not its `sg`, which is shadow-utils' command), `uv` and `uvx` 0.13.12, all in `/usr/local/bin` ([search tools](#search-tools)) | `images/devkit/agents/<tool>-pin.txt`: asset and binary digests, every licence text's digest |
| Licence texts | `/usr/share/licenses/<tool>/` for each tool above | the kit records `kit-tool:<tool>` ([licensing](../licensing.md#dev-kit)) |
| Hardened config | `/etc/opencode/opencode.json`, OpenCode's managed config on Linux: root-owned, highest precedence; `/etc/opencode` mode 0755 | `images/devkit/agents/opencode.json` |
| Search and habits guidance | `/etc/opencode/instructions/search.md` and `habits.md` (directory root:root 0755, files 0644), the managed config's `instructions`: every worker's and the controller's system prompt ([search tools](#search-tools), [worker habits](#worker-habits)) | `images/devkit/agents/instructions/` |
| Kit plugin directory | `/etc/opencode/plugins/`, root:root 0755, the only place OpenCode's server loads plugins from (setting 6) | `images/Containerfile.devkit` |
| Follower plugin | `/etc/opencode/plugins/mfr-follower.js`, root:root 0644: every OpenCode run's ledger and the standing decisions in every request ([follower plugin](workers.md#follower-plugin)) | `images/devkit/agents/plugins/mfr-follower.js` |
| Controller directory | `/etc/opencode/controller/`, root:root 0755, holding only `AGENTS.md` (root:root 0644, the controller's instructions for the [advisor's notes](advisor.md#advisor)) and `opencode.json` (root:root 0644, `default_agent` `controller`: the [controller profile](controller.md#controller-profile)): the controller TUI's working and config directory ([controller plugins](controller.md#controller-plugins)) | `images/Containerfile.devkit`, `images/devkit/agents/controller-notes.md`, `images/devkit/agents/controller-opencode.json` |
| Wrappers | `mfr-opencode`, `mfr-agent-workers`, `mfr-test`, `mfr-gitlab` (client) and `mfr-gitlab-broker` ([GitLab broker](gitlab-broker.md#gitlab-broker)), `mfr-advisor`, its model relay `mfr-advisor-llm` and `mfr-notes` ([advisor](advisor.md#advisor)) | `images/devkit/bin/` |

Trust is HTTPS plus the pinned sha256 (neither project signs its releases). The connected-side image build downloads each pinned origin in its
`agent-tools` stage; `install_agent_tools.py` refuses the archive, the binary, a
licence or the notices when a digest differs, and checks `--version`, before anything
is installed. Nothing is piped to a shell, and nothing is downloaded at run time or in
the gap. A version change is a dedicated pin-bump PR that changes the kit key.

<a id="search-tools"></a>
### Search tools

OpenCode's grep and glob tools run ripgrep: `rg` on PATH, else
`~/.local/share/opencode/bin/rg`, else a download of the ripgrep 15.2.0 archive from
github.com, checked against the digest OpenCode 2.4.4 embeds. Without `rg` on PATH both tools
return `ripgrep execution failed` and the attempt shows as DNS and TLS to github.com
(executed in the sandbox: `tests/opencode_search_contracts.py`, host-run). The kit pins that
same archive (`rg-pin.txt`), so the tools answer offline.

For agents: prefer `rg` over `grep -r`, `fd` over `find` for name searches, `python3`
for JSON (the kit has no `jq`), and `ast-grep run -p '<pattern>' -l python` for structural Python search.
The model is told this by the managed config's `instructions`, the kit's `search.md` (grep and glob tools
first, the read tool for whole files); a project, user or brief config that lists its own or no
instructions does not drop it (executed on v2.4.4: `tests/opencode_policy_contracts.py`). It is guidance
only: the permission profile is unchanged. `grep`,
`find`, `sed` and `awk` stay: the gap scripts call them
(`tests/helpers_devkit_commands.py`; the agents' tools are `AGENT_COMMANDS` there). The
shell permission profile, not this list, decides which of these a worker may run.
`uv` is for agents only: no project tooling calls it, and the image sets
`UV_PYTHON_DOWNLOADS=never`, so it uses the image's Python and fetches none; an install
without an index fails at once (`UV_OFFLINE=1 uv pip install --no-index …`).

<a id="worker-habits"></a>
### Worker habits

A headless `opencode run` rejects every `ask`, and the model sees only "Permission denied" or
"cannot ask the user", so it tries variants. The kit's `habits.md` (beside `search.md`, under 900
bytes together, sent with every request) names the forms the profile allows instead of the ones a
2026-12-04 calibration saw refused:

- one command per shell call, without an `MFR_` prefix: a multi-line command is refused whole
  when one line is unlisted (lines that are each allowed pass);
- `mfr-test` without pipes (it prints its own summary), and `mfr-test --limit <s>` instead of
  `MFR_TEST_LIMIT_S` (the same 1 to 3600 s; the flag is read anywhere before `--`; `mfr-test --help`
  fits one screen);
- scratch files in `.scratch/` of the worktree, written with the edit tools: `start` adds
  `/.scratch/` to the repository's `info/exclude`, which every worktree reads, so they never reach
  a commit. Nothing outside the worktree is opened for it; `/tmp` stays an external directory;
- red-before with `mfr-test --base` ([red-before](workers.md#red-before)), not `git stash` (denied);
- lint as CI does, `ruff check src tests`, not paths outside CI's scope (a script outside it can
  carry a finding at the base);
- a fix after a commit is a new commit: `git commit --amend`, `git reset` and `git rebase` are
  denied (setting 4), so a pushed draft's head never diverges from the local one;
- on a push refused with GL021 for the push budget (it says when the next push slot opens), stop
  and report instead of waiting or retrying; the controller opens the draft later.

The guidance itself changes no permission. OpenCode 2.4.4 cannot attach a message to a refusal: a permission rule is
`ask`, `allow` or `deny`, and a policy statement is `action`, `resource` and `effect` only, so a
refusal cannot name the alternative; the guidance is the only hint. `tests/opencode_policy_contracts.py`
proves the file reaches every request on the pin, and `tests/opencode_follower_contracts.py` that a
scripted worker using these forms meets no refusal while the refused forms still are refused.

The kit suite (`tests/test_devkit_*.py`) runs clean at the base inside the workers' container
(0 failed, 0 errors): the tests of the Task archive skip with a fixed reason where it is not
provisioned (`TASK_CONTRACTS_REQUIRE_RUNNER=1`, set by the CI unit lanes and `qa:local`, keeps that a
failure); the agents-account fixture accepts the container's numeric passwd name; the workers tests
read an empty notes directory, not the live advisor's, and the broker tests' client a missing
`mfr-notes`; and a killed process its parent has not reaped yet counts as stopped (a worker's own supervisor,
which adopts it when a test's supervisor exits, reaps only at its end).

<a id="required-settings"></a>
## Required settings

The trial verdict accepted OpenCode v2.2.5 with five settings; the plugin lockdown added
a sixth and the worker tool catalogue a seventh. The bump to v2.4.4 re-ran
the probes for settings 1 to 4 offline, in a user and network namespace with a stub
provider: removing any one of them still breaks what it guards (the catalogue fetch
reached `models.opencode.ai`; a hung provider held the run past 200 s; with no
`shell` or `bash` rule an unlisted command ran unprompted), except setting 2, whose
plain run left no service behind on v2.4.4. `--standalone` stays: it is the documented
private-server mode and costs nothing. Setting 5 needs Podman and was not re-run. Each
setting has a single owner:

| # | Setting | Why | Enforced by |
|---|---|---|---|
| 1 | `OPENCODE_DISABLE_MODELS_FETCH=1` | the hardened config alone still fetches the model catalogue | the image `ENV`, and `mfr-opencode` sets it again whatever the caller's environment says |
| 2 | workers run `opencode run --standalone` | a plain run starts a shared service on `127.0.0.1:49374` that outlives it; the next worker fails on the busy port | `mfr-opencode run` adds `--standalone`; the TUI gets `opencode --standalone` and takes only `--continue`, `--session` and `--prompt` ([controller plugins](controller.md#controller-plugins)); `serve`, `service`, `web`, `upgrade` and `uninstall` are refused, and so is every other subcommand |
| 3 | provider `headerTimeout` and `chunkTimeout` of 30 s, and no total `timeout` | a silently dropped LiteLLM path hung over 300 s without them; with them a hung provider or a stalled stream ends the run after about attempts × 30 s (rc 1 at about 135 s on v2.4.4). A total `timeout` caps a whole response, however steadily it streams: at 30 s it cut a 45 s stream on every retry and the run failed on v2.2.5 and v2.4.4, while the same stream completes under the header and chunk limits | the managed config |
| 4 | an explicit `permission.shell` | v2 renamed the `bash` tool to `shell`; the trial ran it with no prompt | the managed config, a steer for the model, not a security boundary (`mfr-test` and `python3` run any code the worker writes, including any command a rule refused; the [container boundary](controller.md#container-boundary) is the boundary). Unlisted commands `ask` (a headless `opencode run` rejects them and the model continues). Allowed: reads, search and inspection (`cat`, `rg`, `fd`, `ast-grep run` and `scan`, `sed -n`, `find`, `stat`, `nl`, `which`, `date`, `ps`, `df`, `du`, `free`, `id`, `realpath`, `readlink`, bare `mount`...), scratch files (`mkdir`, `touch`, `rm` of files), `python3` and `/usr/bin/python3`, `ruff`, `mypy`, `mfr-test` (it keeps its own time limit), local git reads and commits, tag listing (bare `git tag`, `git tag -l` and `--list`; git refuses a create, delete or force in list mode, and every other tag form asks), the context and lint tasks, `mfr-gitlab` and `mfr-notes`. No allow has a `*` before a later word, because a `*` spans words: `git -C * log*` would allow `git -C . config core.hooksPath /x log`. So `git -C` (a worker runs in its own worktree, where plain git does the same), a venv tool or `mfr-test` by absolute path, an `MFR_` or `TMPDIR=` prefix and a `timeout` wrapper ask. Denied after every allow (the last matching rule wins): remote, config and destructive git (push, remote, config, stash, `reset`, `commit --amend` (also after other options), clean, checkout, switch, rebase, merge, pull, fetch, clone, worktree, submodule, gc, `branch -D`), each also after `git -C` and `git -c`; a `git -C` tag line ending in the word `tag` after its arguments; recursive `rm`; `find -delete`, `-exec` and `-ok`; `rg --pre` and `--hostname-bin`, `fd -x`/`-X`/`--exec`/`--exec-batch`, `ast-grep -U`/`--update-all`/`-i`/`--interactive` (a rewrite's operand is not resolved, so it could land outside the worktree); a `TMPDIR=` prefix whose value holds a blank or `..`; a test runner (`mfr-test` or any `pytest` form) given `--basetemp` (pytest clears that directory first), `--rootdir` or a `cache_dir` override (pytest writes its cache there); pip, bare pytest, uv, npm, dnf, sudo; curl, wget, ssh, scp, nc, gh, glab, oc, kubectl, helm, podman, docker, skopeo. `external_directory` asks, except the notes mount `/work/.mfr/notes`. `bash` gets the same rules. `mfr-opencode` refuses `--auto`, `--yolo` and `--dangerously-skip-permissions`. Every command of `tests/helpers_opencode_shell_table.py` (chains, pipes, substitutions, env prefixes, absolute paths, `timeout` wrappers, the `git -C` and `git -c` form of every denied verb, out-of-worktree paths) and replays of the 2026-12-03 calibration's rejected calls and the 2026-12-04 interactive demo's asked calls get their tabled decision on the pinned binary in `tests/opencode_shell_permission_contracts.py`, with control arms; there, project, user and brief configs that allow everything do not widen it. CI evaluates the rows one rule decides with a port of the matcher |
| 5 | the container runs with `--init` | under a `sleep` PID 1 the exited service became a zombie (Podman: 3 orphans gave 3 zombies without it, 0 with it) | `agents_vm.py start` and the proof's container probe |
| 6 | managed `policies`: `plugin.use` deny `*`, allow `/etc/opencode/plugins/*`, deny `*..*`; `mcp.use` deny `*`; `tool.use` deny `edit:*.opencode/*`, `edit:*opencode.json`, `edit:*opencode.jsonc` | a plugin runs any code outside the shell policy (a denied `curl` reached the network) and can turn `ask` into `allow`; a worker's write tool created `.opencode/plugins/x.js`, which loaded on the next run; a project config could load its own plugin or MCP server, or deny the kit's plugin | the managed config, in this order (the last matching statement wins; managed statements outrank every other config). The policies bind OpenCode's server: every `opencode run` and the controller TUI's private server; the TUI's own plugin loader has none ([controller plugins](controller.md#controller-plugins)). The policy matches the raw plugin path, so `/etc/opencode/plugins/../..` matched the allow until the `*..*` deny followed it. Proven on the pinned binary by `tests/opencode_policy_contracts.py`, each with a control arm: plugins from the project's `.opencode/plugins/` and `opencode.json`, the user config under `HOME` and the brief config do not load, a project deny-all does not unload a kit plugin, no project or brief MCP server starts, and the write, edit and patch tools are refused on those paths. `/etc/opencode` must stay searchable: with it at mode 0644 (what `COPY --chmod=0644` made of it) OpenCode silently ran on its default provider, tried `opencode.ai` and loaded project plugins |
| 7 | managed `agent.build.permission` denies `execute`, `question`, `subagent`, `task`, `automation_*` and `opencode_*`; managed `experimental.all_flags: false` | a worker had 21 direct tools nobody chose, among them automations whose shell command fires later with no record and a worktree tool the shell rules deny; a project `opencode.json` a worker's shell can write put the tools the brief config switched off back on the next run | the managed config ([worker tools](#worker-tools)). Proven on the pinned binary by `tests/opencode_policy_contracts.py`, each with a control arm: the exact catalogue, every withheld tool called directly, every worker-writable config and agent file, the environment, and the controller's catalogue |

One more, from the Podman trial: **a serial warm-up turn before parallel workers on a
fresh HOME.** Concurrent cold starts race to create OpenCode's `opencode.db` schema
(`table account_state already exists`); the trial lost 4 of 33 workers without a
warm-up and 0 of 18 with one, under both runtimes. Re-measured on v2.4.4 in the sandbox:
10 of 32 cold-start workers failed (`Standalone server exited before reporting
readiness`, `already exists` in the log), 0 of 32 after a warm-up.
`mfr-agent-workers start` runs one `mfr-opencode run` warm-up whenever the state
database does not exist yet, and starts no worker if it fails (the briefs it wrote go too).

Since v2.2.6 `opencode run` waits, with no time limit, for the background jobs its
prompt started, and since v2.3.1 a shell command that outlives its timeout (default
120 s) moves to the background instead of being stopped. A worker whose test or server
never exits therefore keeps running until the [worker time limit](workers.md#worker-time-limit)
stops it, and `collect` marks it `stopped=time-limit` (a SIGTERM ends such a run with exit
code 143 on v2.4.4).

While a `--standalone` run lasts, its private `serve --stdio --port 0` child holds an
ephemeral `127.0.0.1` listener inside the container's network namespace (a random port,
so workers never collide). It is gone when the run ends, but anything in that namespace
can reach it meanwhile.

Also set: `autoupdate: false`, `share: disabled`, `webfetch` and `websearch` denied,
`enabled_providers` only the site LiteLLM, and `OPENCODE_DISABLE_AUTOUPDATE=1` and
`OPENCODE_DISABLE_LSP_DOWNLOAD=1`. The provider is the site LiteLLM at
`MFR_LLM_BASE_URL` with the model `MFR_LLM_MODEL`, and its key is read from the Podman
secret `/run/secrets/mfr-dev-litellm`: the **separate dev LiteLLM key**
([ADR-0009 §2](../adr/0009-gap-fork.md#2-isolation-of-development-from-the-live-release)), never a
production key. The image holds no key. Model limits are the site model's 262,144-token
(256k) context, the window the site serves (the maintainer's decision of 2026-12-04; the
earlier 32,000 was a stand-in for a smaller test model), and a 12,000-token output:
4,096 and 8,192 were too small for OpenCode's own compaction summary, which then ends
the run. OpenCode compacts against the declared context, so a site whose LiteLLM route
serves a smaller window must lower this value, or requests fail at the end of a long run.

Probed on v2.2.5 in a container, not on the VM: with the managed file in place, a config
named by `OPENCODE_CONFIG` that holds only `instructions` and `tools` is loaded as well
(the worker repeated a phrase found only in its instructions file, and the tools set to
false were gone). The brief config no longer names tools: a project file outranks it
([worker tools](#worker-tools)). Managed `policies` outrank a project's (setting 6, executed). Re-probed
on v2.4.4 in the sandbox: the brief's instructions and the managed `instructions` reach
every request (the search guidance: `tests/opencode_policy_contracts.py`), and an edited managed instructions file arrives as a `<system-update>`
message on the next step. Permission keys that a project, user or brief config adds do not
widen the managed ones (setting 4, executed on v2.4.4). On the VM, check the delivery once: start one worker whose brief asks it to repeat
a phrase. The egress fence, not the
permission policy, is the network control.

<a id="worker-tools"></a>
## Worker tools

A worker is offered eight tools: `edit`, `glob`, `grep`, `read`, `shell`, `skill`, `write` and
`opencode_worktree_remove` (which removes nothing a worker can reach, below). The managed config withholds
the rest from the `build` agent, the only agent `mfr-opencode run` starts: `execute` (Code Mode),
`question`, `subagent`, `task`, every `automation_*` tool and every other `opencode_*` housekeeping tool
(worktree create and list, session move, rename and interrupt, the model list, the three MCP tools).

Why each is withheld (executed on v2.4.4 in the sandbox with a worker's own config before the rule):

- **Automations.** The shell command of an `automation_create` call is checked against the shell rules
  once, at creation. It fires later with no tool hook: the ledger holds `automation_create` without the
  command, and no ledger holds the command when it fires. It is stored in OpenCode's database under the
  workers' shared HOME, and one created in a run fired in a later run started from another worktree.
- **Housekeeping.** `opencode_worktree_create` made a git worktree under HOME although the shell rules
  deny `git worktree`. The others (session move and rename, model and MCP listings) serve a person at
  the TUI, not a brief.
- **`question`, `subagent`, `task`.** A headless worker has nobody to answer a question, and no brief
  asks for a second agent.
- **Code Mode** stays off for workers on this pin (below).

**Where the rule lives.** `agent.build.permission` in the managed config denies `execute`, `question`,
`subagent`, `task`, `automation_*` and `opencode_*`, and the managed config sets
`experimental.all_flags: false`. It rests on these facts of the pin; re-run
`tests/opencode_policy_contracts.py` after an OpenCode pin change, since each is a proof there:

1. OpenCode offers a tool unless the agent's rules deny its permission action for every resource; the
   action is the tool's name unless the tool registers another.
2. A permission key is a wildcard pattern over action names, so `opencode_*` also covers a tool a flag adds.
3. The managed config's agent-level rules are the last layer of the `build` agent: its deny beats a
   `tools` key, a top-level `permission` and an `agent.build.permission` allow (`"*": "allow"` included)
   in a project, HOME or brief config, in `OPENCODE_CONFIG_CONTENT` and in an agent Markdown file. A
   managed top-level `tools` or `permission` entry does not: a project's agent-level allow beats it.
4. With `execute` denied OpenCode turns Code Mode's catalogue tools into direct tools, so both groups are
   denied by name as well.
5. Flags are read from the highest-priority config that sets `experimental`, so the managed block decides
   and a project's `experimental` block is ignored (without it a project file added `todowrite`, `cd`
   and five `machine_*` tools). `OPENCODE_FLAGS` in the environment outranks every config.
6. The rules sit in the `build` agent's block only, so the `controller` agent keeps its catalogue.

**No file a worker can write brings a withheld tool back** (each with a control arm in which the same
file does change what is offered): `opencode.json` and `opencode.jsonc` at the worktree root, in
`.opencode/`, in the worktrees directory above it, in a subdirectory (for a run started there) and under
HOME; an `agent/build.md` in `.opencode/` or under HOME; the brief config; a file holding only
`experimental` flags; and files the worker's own shell wrote in one run, on the next run. Each of them
carried the `tools` key, a top-level and an agent-level allow, `full_codemode`, `all_flags` and `todo`.
Before this rule the brief config switched four tools off, and a project `opencode.json` written by a
worker's shell put `execute`, `question` and `subagent` back on the next run.

**The environment of a run** is the workers' container's: `agents_vm.py start` passes it to Podman, the
container's main program starts the hc core with it, and `hc run` gives a worker that core's environment
and none of its caller's (read in `scripts/devkit/_agents_vm/containers.py`, not run here). A worker runs as the same uid in the same container as that core (it can
replace it), so the environment is not treated as out of a worker's reach and the rule does not rest on
it: with `OPENCODE_FLAGS=full_codemode` and an `OPENCODE_CONFIG_CONTENT` holding every allow, a
worker is offered the same eight tools, and `OPENCODE_FLAGS=all` adds `cd` and five `machine_*` tools
and no withheld one.

**`opencode_worktree_remove` stays listed.** OpenCode offers it under the `edit` permission, not under
its own name, so only denying `edit` withholds it, and that takes `edit` and `write` with it (executed).
It removes only a worktree that OpenCode's own `worktree_create` recorded, and a worker cannot make one:
called with `force` on another worker's git worktree, on the worker's own tree and on HOME it answers
"it is not a worktree of this project" and all three stay (executed). One case is left: a worktree that a
worker of an earlier kit made with `worktree_create`, under HOME, can still be removed with it.

**Cost per step.** Measured on v2.4.4 in the sandbox as the bytes of a model request's tool definitions
plus its system prompt, with a one-line brief; tokens were not counted.

| Worker config | Direct tools | Tool definitions | System prompt | Sum |
|---|---|---|---|---|
| Before: the brief config's `tools` list (`execute`, `question`, `subagent`, `task` off) | 21 | 18,496 | 4,725 | 23,221 |
| The same list with `execute` left on | 8 | 8,584 | 13,628 | 22,212 |
| Now: the managed rule | 8 | 7,763 | 4,509 | 12,272 |

The earlier list was said to save prompt tokens on every step. It did the opposite: with `execute` off,
OpenCode offered Code Mode's 14 catalogue tools as direct tools (`automation_create` alone is 4,354
bytes), which cost more than leaving Code Mode on. The managed rule costs 47% less than that list.

**Code Mode stays off for workers on this pin.** In v2.4.4's release behaviour a script inside
`execute` cannot call `read`, `shell`, `edit` or `write` ("Unknown tool", executed); its catalogue
holds only the automation and housekeeping tools. Batching file and shell calls exists only behind the
`full_codemode` flag. Look again when all three hold: OpenCode ships it unflagged with limits on a
script (time, calls, memory); the follower can record what a script does; and one comparison on the
site model shows a saving.

**The controller** keeps what it had: `edit`, `glob`, `grep`, `question`, `read`, `shell`, `skill`,
`write` and `execute`, with the five automation and nine housekeeping tools inside Code Mode (the same
with and without the worker rule, executed through the TUI's config resolution). Its automations and
the scheduler are a [known gap](setup-and-viewer.md#known-gaps).
