# Running the agents and controller isolation

Part of [Agents on the gap orchestration VM](../agents-vm.md).

<a id="run-the-agents-as-agents"></a>
## Run the agents (as `agents`)

```sh
podman secret create mfr-dev-litellm /path/to/dev-litellm.key
podman secret create mfr-gitlab-credentials /path/to/git-credentials
python3 scripts/devkit/agents_vm.py start
```

To recreate the containers (a new kit image, a rotated secret, a changed site env file):
`podman rm -f mfr-gitlab-broker mfr-advisor-llm mfr-advisor mfr-agents mfr-controller`, then `start` again.

`start` (like `proof`) refuses unless it runs as `agents` (a uid with no passwd entry
is not `agents`) and the fence is in force for that uid:
every `MFR_VM_BLOCKED` target must be refused from the host. `agents` cannot read the
nftables ruleset (netlink needs `CAP_NET_ADMIN`), so `start` checks the fence by its
effect; that holds while those targets answer without the fence, which the fence-off
proof shows. Then it runs the long-lived container `mfr-agents` from the loaded image: `--init`,
`--userns=keep-id:uid=1000770000,gid=0 --user 1000770000:0` (the default rootless user
namespace cannot map the kit's OpenShift-style uid; this maps `agents` onto it, so its
files are the container user's without `:U`), `--cap-drop=all`, `no-new-privileges`,
the no-user-namespace seccomp profile ([container boundary](#container-boundary)),
`MFR_VM_WORK` mounted at `/work` with the shared SELinux label `z` (none when
`MFR_VM_VOLUME_LABEL` is `none`; the controller reads it too), `HOME=/work/home`, the LiteLLM URL and model from the site env file, the dev LiteLLM key,
`MFR_VM_SIDE/run` at `/run/mfr` (the broker's socket and spool), `MFR_VM_SIDE/hc` at
`/run/mfr-hc` with `HC_SOCKET=/run/mfr-hc/hc.sock` (the workers' hc core; short, under the
socket path's 107-byte limit), and the
standing-decisions file read-only at its own path with `MFR_DECISIONS_FILE` naming it
(when the file is absent, `start` says `standing-decisions=absent` and mounts nothing).
No GitLab secret is mounted in `mfr-agents`: the token lives only in the broker container
([GitLab broker](gitlab-broker.md#gitlab-broker)). Before the side containers and `mfr-agents` start, it makes `notes = false` hc's top-level setting in
`MFR_VM_WORK/home/.config/herdr-core/config.toml` (keeping any other setting), so hc
never types into an agent's terminal on its own. It parses the file and writes only a
result whose parse is the old one with `notes = false` (`nan` counts as equal to itself):
it prefixes `notes = false` and drops the one line that looks like a notes key whose removal
the parse confirms. It refuses with a fixed message, leaving the file as it is, when a
directory on that path is a symbolic link, when the file is not a readable regular file (a
directory, FIFO or socket), is larger than 64 KiB (it never reads more) or is not valid
TOML, when it sets `notes` in a form no such rewrite confirms (a table, a dotted or escaped
key, a value over several lines), or when a directory on the path or the file cannot be
written (nothing is left staged). A link at the file is replaced, never followed. On python3
before 3.11 (no `tomllib`) it accepts only an absent file or the one it writes.

<a id="container-boundary"></a>
**Container boundary.** The shell permission rules (setting 4) and the edit denies steer the
model; they are not a security boundary. A worker runs any command a rule refused through
`python3` or `mfr-test`, which it needs. The boundary is the container: its uid (the kit uid,
or the controller's own), its mounts (what it can read and write), its network (the egress
fence) and its secrets (the dev LiteLLM key; the GitLab token only in the broker). So no
container may make a user namespace, which would give a worker private mounts (over
`/run/secrets`, say) and a network namespace of its own. Every container `start` runs, and
the probe containers of `start` and `proof`, carry
`--security-opt=seccomp=MFR_VM_SIDE/seccomp-no-userns.json`. `start` (and `proof`) derives
that file from Podman's own default profile (`/etc/containers/seccomp.json` when the admin
put one there, else containers-common's `/usr/share/containers/seccomp.json`; refused with
neither): `clone`, `clone3` and `unshare` leave every rule and come back gated. `clone`
and `unshare` with `CLONE_NEWUSER` answer EPERM and otherwise run as before; `clone3`
answers ENOSYS, since seccomp cannot read its flags, and glibc and the tools' runtimes fall back
to `clone`. The rest of the default stays as it is. Rootless Podman refuses
`--sysctl user.max_user_namespaces=0` ("not allowed"), which leaves a profile. Nothing in the
kit needs a user namespace: under the profile the contract below runs git, `mfr-test`, hc's
cores and the `--version` of OpenCode, uv, rg, fd and ast-grep, and a full OpenCode worker run
with a shell call passed once by hand. The bwrap sandbox of the OpenCode contracts runs on the
host, not in a kit container. `tests/agents_vm_controller_contracts.py` proves the refusal in all four
containers (`unshare`, `clone`, `clone3` and the `unshare` command, with a control arm
without the profile) and the worker path under it. This takes away namespaces, not the bypass:
a refused command still runs, with the container's rights.

<a id="side-containers"></a>
**Side containers.** Before `mfr-agents`, `start` checks that the image holds
`mfr-gitlab-broker` and `mfr-gitlab` (a container probe with no network; an older kit is
refused with a fixed message) and runs `mfr-gitlab-broker` from the same image:
`--init`, `--restart=on-failure`, `--cap-drop=all`, `no-new-privileges`, the
no-user-namespace profile, the same user mapping, 1 CPU, 512 MiB and 256 pids, `MFR_VM_SIDE/run` at `/run/mfr`,
`MFR_VM_SIDE/broker` at `/srv/mfr-broker`, the GitLab site keys as `MFR_GL_*` and the
secret `mfr-gitlab-credentials`, plus `MFR_VM_GITLAB_CA_FILE` read-only at
`/etc/mfr-broker/gitlab-ca.pem` when set. It has no `/work` and no LiteLLM key. The directory both
containers mount takes the shared SELinux label `z` whenever labels are on (`:Z` would
give each container a private label and lock the other out); `broker/` takes
`MFR_VM_VOLUME_LABEL`. Without the secret, `start` says so, starts `mfr-agents` alone,
and `mfr-gitlab` answers GL020. The broker shares the agents uid, so the egress fence
applies to it too.

With `MFR_VM_ADVISOR=on` (the default) `start` also checks that the image holds `mfr-advisor`
and `mfr-notes` (an older kit is refused with a fixed message; `MFR_VM_ADVISOR=off` starts
without it) and runs `mfr-advisor` ([advisor](advisor.md#advisor)): the same flags and user mapping,
1 CPU, 1 GiB and 256 pids, `MFR_VM_WORK` read-only at `/work`, `MFR_VM_SIDE/notes` at
`/srv/mfr-notes`, `MFR_VM_SIDE/advisor` at `/srv/mfr-advisor`, the standing-decisions file
and, when it exists, the gate record read-only at their own paths (`MFR_ADVISOR_GATE_FILE`; a path
that is not a readable regular file is refused), and always `--network=none` with no secret. With
the model stage on (`MFR_VM_ADVISOR_MODEL=on`) it also mounts `MFR_VM_SIDE/advisor-llm` at `/srv/mfr-advisor-llm`
(the relay's spool) and gets the model's name (`MFR_LLM_MODEL`, for the gate record only), and
`start` first checks that the image holds `mfr-advisor-llm` (refused with a fixed message otherwise)
and runs `mfr-advisor-llm` before it: the same flags and user mapping, `--read-only`, 1 CPU,
256 MiB and 64 pids, the spool (shared label `z`) as its only volume, the LiteLLM URL and
model, and the secret `MFR_VM_ADVISOR_LLM_SECRET`; no `/work`, notes, decisions or GitLab
secret. `mfr-agents` gets `MFR_VM_SIDE/notes` read-only at
`/work/.mfr/notes` and `MFR_VM_SIDE/acks` read-only at `/srv/mfr-acks` (`MFR_NOTES_ACKS`, so
`mfr-gitlab mr-draft` counts only unacknowledged notes); `start` creates the notes mount point as a plain directory and refuses a link
on its path. The advisor also mounts `MFR_VM_WORK`, read-only.

<a id="controller-container"></a>
**Controller container.** After `mfr-agents`, `start` runs `mfr-controller` from the same image
([controller isolation](#controller-isolation)): `--init`, `--cap-drop=all`,
`no-new-privileges`, the no-user-namespace profile, the same user namespace with `--user 2000:2000 --group-add 0`, 2 CPU,
2 GiB and 1024 pids, `MFR_VM_SIDE/controller` at `/home/ctl` (`:U`, `MFR_VM_VOLUME_LABEL`),
`MFR_VM_WORK` and `MFR_VM_SIDE/hc` read-only, `MFR_VM_SIDE/run` at `/run/mfr`, the
standing-decisions file read-only, the LiteLLM URL, model and key, `MFR_WORKERS_HC_SOCKET`,
`MFR_LEDGER_DIR=/home/ctl/ledger` and `KUBECONFIG=/dev/null`; no GitLab token. With the advisor
on it also gets `MFR_VM_SIDE/notes` read-only at `/work/.mfr/notes`, `MFR_VM_SIDE/acks` at
`/srv/mfr-acks` (`:U`; `MFR_NOTES_ACKS`), and `MFR_ADVISOR_SEND` and `MFR_ADVISOR_CONTROLLER`. Both containers' main program keeps their own hc core running, the
controller's also runs `mfr-notes relay` when `MFR_VM_ADVISOR_SEND=controller`; `start` makes
`MFR_VM_SIDE/hc` mode 0770.

**Resources.** For one controller and three workers the trial measured about 4
OpenCode instances at 210 to 360 MiB each and a 6 MB hc core, with up to 1.5 CPU per
start-up burst. The container requests 2 CPU and 2 GiB (`--cpu-shares=2048`,
`--memory-reservation=2048m`) and is limited to 4 CPU and 4 GiB of agent overhead plus
the agents' own tools, `MFR_VM_TOOL_CPUS` (default 2) and `MFR_VM_TOOL_MEMORY_MIB`
(default 4096): 6 CPU and 8 GiB by default, swap off. To watch usage, read the
container's cgroup (`cpu.stat` deltas over an interval, `memory.current`) or run
`podman stats` with an interval: `podman stats --no-stream` reports a lifetime-average
CPU (37 to 46% on an idle container in the trial).

**Controller and workers (mode a).** Open the controller in its own container
(`podman exec -it mfr-controller hc`, then `mfr-opencode` in a terminal; it starts in
`/etc/opencode/controller`, see [controller plugins](#controller-plugins) and
[controller isolation](#controller-isolation)). Workers are non-interactive OpenCode runs in
`mfr-agents`, each on its own git worktree and branch, driven from the controller:

```sh
mfr-agent-workers start --repo /work/<repo> --tasks tasks.txt   # one "<id><TAB><task>" per line; paced
mfr-agent-workers collect --repo /work/<repo> --tasks tasks.txt  # hc wait --json, hc read, overlaps, summary
mfr-agent-workers hc read w-1                                     # hc against the workers' core
mfr-agent-workers review --repo /work/<repo>                      # their branches, into ~/review/<repo>
mfr-agent-workers prune --repo /work/<repo>                       # finished workers GitLab holds (retention)
```

In the controller `start` writes the tasks and briefs (read from the controller's files) under
`/work/.mfr/handoff/` with `hc file write` and runs itself in `mfr-agents` as the foreground hc
terminal `mfr-start-<hex>`, passing its output and exit code through; `collect` saves logs
under `~/agent-logs` unless `--logs` says otherwise. In `mfr-agents` both behave as below.

`collect` takes the same `--repo` and `--worktrees` as `start` to find what each worker
started under ([standing decisions](workers.md#standing-decisions)); without either, every worker
is `decisions=stale` while a decisions file exists.

`start` writes each brief beside the worktrees and runs `hc run --bg --name w-<id> --cwd
<worktree> --no-parent --label herdr.space=mfr --label herdr.tab=w-<id> -- <python>
mfr-agent-workers supervise --limit <seconds> --queue <briefs>/queue --ticket <ticket>
--max-parallel <N> --stagger <s> --ledgers <ledger dir> -- mfr-opencode run --mfr-config <brief
config> --mfr-worker w-<id> "<fixed start line>"` for each line ([task briefs](workers.md#task-briefs),
[time limit](workers.md#worker-time-limit), [paced starts](workers.md#paced-starts)). `hc run` passes no environment, so `mfr-opencode` takes the
brief config and the worker name as flags and exports `OPENCODE_CONFIG` and `MFR_WORKER`
itself; the worker name names its [ledger](workers.md#follower-plugin). The labels put the workers in
herdr-app's view (space `mfr`, one tab per worker). `hc wait` falls back to the process
exit, so `collect` needs no plugin; with one, each worker's line also gives `retries=<n>`, the
provider retries (a rate limit, say) its run met: the `retry_total` of the last `end` record in its
[ledger](workers.md#follower-plugin), read as the worker's data (no link, a regular file, its last 64 KiB;
`unknown` without such a record). The workers keep running if the controller, its terminal or a viewer
goes away; `collect` again from any shell. The workers commit on their branches and
push them with `mfr-gitlab` ([GitLab broker](gitlab-broker.md#gitlab-broker)); the shell policy denies
`git push`, `git remote` and `git config` to steer the model there, but the token's absence
from `mfr-agents` is what stops a push ([container boundary](#container-boundary)).


<a id="controller-plugins"></a>
### Controller plugins

The controller TUI loads TUI plugins itself, with no `plugin.use` check: every directory
in the `plugins/` directory of its config directory (`OPENCODE_CONFIG_DIR`, else
`$XDG_CONFIG_HOME/opencode` or `~/.config/opencode`) and of each `.opencode/` from the
project root down to its working directory, and the `plugins` of that config directory's
`cli.json` (or a legacy `tui.json`'s `plugin`) and of `OPENCODE_CLI_CONFIG_CONTENT`. With
`HOME=/work/home` and the repositories under `/work`, a worker can write every one of
those, and a plugin planted there ran in the controller. So `mfr-opencode` without `run`:

- starts the TUI in the root-owned `/etc/opencode/controller` (which holds only the kit's
  `AGENTS.md`, read as that directory's project instructions: the [advisor](advisor.md#advisor)'s notes
  instructions, which workers never load, and the `opencode.json` that selects the
  [controller profile](#controller-profile), without which it refuses to start) and sets
  `OPENCODE_CONFIG_DIR` to it (that wins over `XDG_CONFIG_HOME`), and refuses to start when
  the directory is missing or writable;
- removes every other `OPENCODE_*` variable of the caller (several name a config or code to
  load), and every variable that names native code, assets or startup code for the TUI, its
  runtime or its shell: `OTUI_*` (`OTUI_ASSET_ROOT` loaded a native library from a worker's
  directory), `OPENTUI_*`, `BUN_*`, `FFF_*`, `NODE_*`, `LD_*`, `BASH_ENV`, `ENV`, `ZDOTDIR`
  and `CLAUDE_CONFIG_DIR` (names read in the v2.4.4 binary; only `OTUI_ASSET_ROOT` and `SHELL`
  were run as attacks); sets `SHELL` to `/bin/bash` (`/bin/sh` without bash), which the shell
  tool runs; and always runs the kit's `/usr/local/bin/opencode` (`MFR_OPENCODE_BIN` applies
  to `run` only, and the TUI does not inherit it);
- sets `OPENCODE_DISABLE_PROJECT_CONFIG=1`: `--session` can open a worker's session, whose
  directory then becomes the private server's project, and that project's `opencode.json`
  (a provider `file://` module, a `formatter` command), `AGENTS.md` and `instructions` ran
  or reached the model in the controller. The controller's own `AGENTS.md` still loads, as
  the config directory's. `OPENCODE_DISABLE_CLAUDE_CODE=1` keeps `~/.claude` instructions
  and skills out of its prompt;
- takes only `--continue`, `--session` and `--prompt` (and `--print-logs`, which copies
  OpenCode's own log lines to the terminal's stderr): a directory argument would move the
  TUI into a worker-writable tree before it looks, and `--server` would hand it another
  server's plugin list.

Proven on the pinned binary by the last proof of `tests/opencode_policy_contracts.py`,
in a pty: plugins planted in the repository's `.opencode/plugins/`, the shared HOME's
`~/.config/opencode/plugins/` and `cli.json`, an `XDG_CONFIG_HOME` directory and its legacy
`tui.json`, an `OPENCODE_CONFIG_DIR` directory and `OPENCODE_CLI_CONFIG_CONTENT` do not
load, a plugin in `/etc/opencode/controller/plugins/` does, the kit's server plugin loads in
the TUI's private server, and a prompt reaches the model; through the TUI line the wrapper
had before, every planted plugin loads. The same module's session proof opens a worker's
session after the worker poisons its project and HOME: no provider module or formatter
runs, no project or `~/.claude` instruction reaches the model, and the controller's own
`AGENTS.md` does; without the two switches the provider and formatter run, and the
project's `AGENTS.md` and `instructions` and a `~/.claude` skill reach the model. The TUI loads nothing from `/etc/opencode/plugins/`
itself. Costs: the controller's session directory is `/etc/opencode/controller`, so it
works on repositories through absolute paths and `cd` in shell commands, and TUI settings
(theme, keybinds) are not saved, as that directory's `cli.json` cannot be written.

This closes the TUI's plugin loaders in any container. The controller runs in its own
container with its own uid and `HOME` ([controller isolation](#controller-isolation)), so
those loaders' other places are not the workers' to write either.

<a id="controller-profile"></a>
### Controller profile

The controller TUI has its own permission profile: the managed config's agent `controller`
(`images/devkit/agents/opencode.json`), which `/etc/opencode/controller/opencode.json` makes
the default for the TUI. Its session directory is `/etc/opencode/controller`, so under the
workers' profile every `/work` path asked, and so did its own commands. The agent's rules
follow the global ones and its shell map starts with `*`, so it decides alone:

- **Allowed:** `mfr-agent-workers` (start, collect, review, git, observe, hc, prune without
  `--force`), `mfr-notes`,
  the `mfr-gitlab` reads and `mr-draft` (`push`, `fetch` and `clone` ask); `cat`, `head`,
  `tail`, `sed -n`, `wc`, `ls`, `find`, `rg`, `grep`, `fd`, `pwd`, `cd`, `echo`, `ruff` and
  `command -v` (neither runs worker code); the read tools and `cd`/`workdir` under `/work` (`external_directory`; `/work` is read-only there).
- **Git reads:** `mfr-agent-workers git --repo /work/<repo> {log,show,diff} [args]` fetches
  as `review` does and runs the read in the review clone with `--no-ext-diff` and
  `--no-textconv`, refusing `--output`, `--ext-diff`, `--textconv`, `--no-index`,
  `--show-signature`, `-O` and the options that run a program. There is no `status`: git
  would need the worker repository's own configuration, whose filters it runs.
- **Denied:** `mfr-agent-workers prune --force` (a person's call: it skips the proof that
  GitLab holds the work; [retention and disk](workers.md#retention-and-disk)), every line that names `safe.directory` (the demo's `git config --global --add
  safe.directory '*'` among them), `find -fprint`/`-fls`, the `task` tool (a subagent would
  run under the global rules), and every deny of the workers' profile.
- **Everything else asks**, `python3`, `mfr-test`, `date` and raw `git` included. A test run imports
  worker-written code (a `conftest.py`, say), so it never runs under the controller's uid: a
  reviewer's blocking evidence test reruns through `mfr-agent-workers verify-review`, in the
  workers' container ([collect facts and review](workers.md#collect-facts-and-review)), and
  `mfr-agent-workers supervise` (the program hc runs for a worker) refuses to run here.

`mfr-opencode run` passes `--agent build` and refuses `--agent`, so a worker never runs this
profile. Proven on the pinned binary in `tests/opencode_shell_permission_contracts.py`, with
the TUI's config resolution (its environment and directory) and a plain `opencode run` in
place of the TUI, which cannot run headless: every row of `CONTROLLER_TABLE`
(`tests/helpers_opencode_shell_table.py`); `mfr-agent-workers start`, reading a worker's
ledger and a `workdir` under `/work` run without asking (control: without the directory's
`default_agent` they ask); a `HOME` `default_agent` does not switch it, and an `agent.controller` block in `HOME` or the
TUI's config directory does not widen it (control: without the managed block the planted one
does); a project or
`HOME` `default_agent` leaves a worker on `build` (control: without `--agent build` it
selects `controller`). CI checks the rows with the matcher port. The controller's own
follower ledger is `MFR_LEDGER_DIR` (`/home/ctl/ledger/ctl-<pid>.jsonl` in its container),
written in the same proof. Like the workers' profile it is a guardrail, not the boundary:
the controller's container, uid and read-only `/work` are.

**What the guardrail does not stop.** OpenCode matches a command's text as written, so the rules
steer the model and cannot stop a command built to pass them. Run on the pinned binary under this
profile: output redirection (`>`) after almost any allowed command, `fd` with a bundled `-x`,
`rg` with `--pre` after a tab, an option written in quoted pieces (`--for''ce`), a program named
in the review clone's git configuration once a redirection has written it, and `ruff` creating
its cache where a worker's `pyproject.toml` points. So a controller misled by worker-written text
can write any file its uid can write, acknowledgements included, and run a program. What bounds
that is not the rules: workers cannot reach the controller's container, uid or core
([controller isolation](#controller-isolation)); an acknowledgement is a claim, never a merge
gate; only a person marks a draft ready or merges; and `prune` keeps a verified archive of what it
removes ([retention and disk](workers.md#retention-and-disk)). Maintainer decision 2026-12-05:
keep the rules as a steer rather than make the controller ask on every shell search, lint run or
redirection.

<a id="controller-isolation"></a>
### Controller isolation

Worker code runs as the kit uid with `/work` writable: `mfr-test` and `python3` run any code a
worker writes, so anything that uid can write is worker-controlled. When the controller shared
the workers' container, uid and `HOME` (`/work/home`), a worker could plant code the controller
ran: shell startup files, git configuration and hooks, OpenCode's config, cache and data
directories, hc's config, and a repository's own `.git/config` (`core.fsmonitor` runs on
`git status`). The controller's terminal also lived in the workers' hc core, and every hc client
of a core can type into, read and end any of its terminals (`send`, `keys`, `attach`, `kill`)
and run programs and write files through it (`run`, `exec`, `file write`): a worker could type
commands into the controller's TUI or shell. The controller therefore runs in its own container,
`mfr-controller`, from the same image:

| | `mfr-agents` (workers) | `mfr-controller` |
|---|---|---|
| uid:gid | kit uid `1000770000:0` (the `agents` user) | `2000:2000` plus group 0, a subuid of `agents` in the same user namespace |
| `HOME` | `/work/home` | `/home/ctl`: `MFR_VM_SIDE/controller`, chowned to its uid by `:U`, mounted nowhere else |
| `/work` | read-write | read-only |
| hc core | its own, socket `/run/mfr-hc/hc.sock` (`MFR_VM_SIDE/hc`, `HC_SOCKET`) | its own, under `/home/ctl`; the workers' socket read-only, named by `MFR_WORKERS_HC_SOCKET` |
| `/run/mfr` (broker) | read-write | read-write |
| Advisor notes (`MFR_VM_SIDE/notes`) | read-only at `/work/.mfr/notes` | read-only at `/work/.mfr/notes`; with `MFR_VM_ADVISOR_SEND=controller`, `mfr-notes relay` types the line about a new note into its own terminal, retrying while the terminal is busy or absent |
| Acknowledgements (`MFR_VM_SIDE/acks`) | read-only at `/srv/mfr-acks` (`MFR_NOTES_ACKS`, for `mfr-gitlab mr-draft`'s count) | read-write at `/srv/mfr-acks` (read-only in the advisor) |
| Secrets | dev LiteLLM key | dev LiteLLM key (no GitLab token) |

- **Nothing the controller runs is the workers' to write.** Its `HOME` (shell startup files, git,
  OpenCode and hc configuration, `~/.cache/opencode/bin`), its image filesystem and every `PATH`
  directory are outside every mount `mfr-agents` has; the TUI still starts in
  `/etc/opencode/controller` ([controller plugins](#controller-plugins)), and its ledger is
  `/home/ctl/ledger` (`MFR_LEDGER_DIR`). A worker cannot reach the controller's processes
  either: another PID namespace, another host uid.
- **Git.** Worker files belong to another user, so git refuses the workers' repositories to the
  controller ("dubious ownership") before it reads their configuration. Review them with
  `mfr-agent-workers review --repo /work/<repo>`: it fetches every branch into
  `~/review/<repo>` (`refs/remotes/worker/*`) with `GIT_CONFIG_NOSYSTEM=1`,
  `GIT_CONFIG_GLOBAL=/dev/null`, `core.hooksPath=/dev/null`, `core.fsmonitor=false`, only the file
  protocol and `transfer.fsckObjects`; git's upload-pack ignores the serving repository's
  dangerous settings. Then `git log` and `git diff` in the clone, whose configuration is the
  controller's, or `mfr-agent-workers git`, which fetches and reads in one step
  ([controller profile](#controller-profile)). Read uncommitted files under `/work` directly. Never add a worker path to
  `safe.directory`.
- **Driving the workers.** The workers' core runs in `mfr-agents` as the kit uid: the container's
  main program keeps it running with the container's environment under `umask 002` (each pass runs
  `hc server status`, which on the pinned core starts one with its caller's environment when none
  answers, then `hc server start` if that failed), so its sockets are group-writable and the
  controller's group 0 connects through the read-only mount.
  `tests/opencode_follower_contracts.py` (host-run) reads those settings inside a worker's terminal
  under that line, at container start and after a viewer row restarted the core. In the controller,
  `mfr-agent-workers hc <args>` runs hc against that core (`ls`, `read`, `send`, `kill`,
  `attach`), without the variables of the controller's own core; `start` hands the tasks over
  with `hc file write` and runs in `mfr-agents`; `collect` runs in the controller. With the
  workers' core down, an hc client in the controller cannot start one in its place (the socket
  directory is read-only there) and fails. The workers have no route to the controller's core:
  its socket is under `/home/ctl`. Nor has the advisor, which reads worker-written data: the
  line about a new note (`MFR_VM_ADVISOR_SEND=controller`) is typed by the controller's own `mfr-notes relay` ([advisor](advisor.md#advisor)).
  Never mount the controller's core socket into another container.
- **What the controller still trusts from workers is data.** The workers' core, its socket
  directory, `/run/mfr`, the ledgers and the test runs are worker-writable: a worker can replace the core or the
  broker socket with its own server, and `hc read` or `attach` output, collect lines, ledgers and
  broker replies can say anything, including terminal escape sequences. The hc client and
  `mfr-gitlab` parse such replies; neither has been reviewed for hostile servers. A broker reply
  names at most a spool file, which `mfr-gitlab` fetches into the controller's own repository.
- **Broker.** Its socket is mode 0660 and its spool 0770, group 0, and the bundles it writes are
  0640, so the controller uses `mfr-gitlab`; the controller's bundles are readable by others
  (umask 022). Group 0 adds no one else: the workers and the broker already run as the kit uid.
- **Fence.** The controller's traffic leaves through the `agents` user's pasta, like the workers',
  so the same fence applies; `proof` probes from the controller's uid too.
- **SELinux.** `/work`, `MFR_VM_SIDE/hc` and `MFR_VM_SIDE/run` are mounted by two containers, so
  they take the shared label `z` whenever labels are on; the controller's `HOME` and
  `broker/` take `MFR_VM_VOLUME_LABEL`.

Proven under rootless Podman by `tests/agents_vm_controller_contracts.py` (host-run, like the
fence check): a worker-uid process plants each vector above, and none runs in the controller,
while each runs in a control arm that uses the shared `HOME` or bypasses git's ownership check;
the controller starts a worker, reads its tree, ledger and terminal, sends to it and ends it, and
fetches its branch for review.

