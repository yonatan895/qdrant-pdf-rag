# Agents on the gap orchestration VM

Contract / scope: the coding agents of the air gap (herdr-core plus OpenCode), the
offline settings they need, and the VM that runs them.
Status: implemented in the dev kit image and `scripts/devkit/agents_vm.py`, with unit
evidence. The site steps (preflight, load, fence, proof, start, the first broker push) are
**required, not yet run** on the VM. The trials ran on the connected host in Docker and in rootless Podman
5.7.0; SELinux labels, linger, delegation on a fresh account and the nftables fence were not
exercised there. The nftables layer, `install-fence`, the host-side proof and `start`'s
fence check run against real nftables in a rootless user+net namespace with
`tests/agents_vm_netns_contracts.py` (not a unit test, since CI runners have no
such namespaces, so run it after a fence change; a skip is not a pass). The systemd
layer needs real privilege and was not run. The GitLab broker runs across two kit
containers in `tests/devkit_gitlab_broker_contracts.py` (host-run, Docker; a skip is not
a pass).
Source of authority: this file and the dev kit of [ADR-0009 §8](adr/0009-gap-fork.md#8-dev-workspace-image-and-dev-kit-d3).
Decision owners: `images/devkit/agents/` (pins, licences, config, build verifier),
`images/devkit/bin/mfr-opencode`, `mfr-agent-workers`, `mfr-gitlab` and
`mfr-gitlab-broker`, `scripts/devkit/agents_vm.py` (fence, proof, containers, viewer), and
this file.

## What the kit image holds

| Item | In the image | Pin and check |
|---|---|---|
| herdr-core 0.1.15 | `/usr/local/bin/herdr-core` and the link `hc` (the remote-machine probe looks for `herdr-core`) | `images/devkit/agents/herdr-core-pin.txt`: archive, binary, LICENSE and THIRD-PARTY-NOTICES digests |
| OpenCode 2.2.5 | `/usr/local/bin/opencode` | `images/devkit/agents/opencode-pin.txt`: archive and binary digests; the licence is the v2.2.5 tag's `LICENSE` (the archive has none), kept as `opencode-LICENSE` |
| Licence texts | `/usr/share/licenses/herdr-core/` and `/usr/share/licenses/opencode/` | the kit records `kit-tool:herdr-core` and `kit-tool:opencode` ([licensing](licensing.md#dev-kit)) |
| Hardened config | `/etc/opencode/opencode.json`, OpenCode's managed config on Linux: root-owned, highest precedence | `images/devkit/agents/opencode.json` |
| Wrappers | `mfr-opencode`, `mfr-agent-workers`, `mfr-test`, `mfr-gitlab` (client) and `mfr-gitlab-broker` ([GitLab broker](#gitlab-broker)) | `images/devkit/bin/` |

Trust is HTTPS plus the pinned sha256 (neither project signs its releases). The connected-side image build downloads each pinned origin in its
`agent-tools` stage; `install_agent_tools.py` refuses the archive, the binary, a
licence or the notices when a digest differs, and checks `--version`, before anything
is installed. Nothing is piped to a shell, and nothing is downloaded at run time or in
the gap. A version change is a dedicated pin-bump PR that changes the kit key.

<a id="required-settings"></a>
## Required settings

The trial verdict accepted OpenCode v2.2.5 with five settings. Each one has a single
owner:

| # | Setting | Why | Enforced by |
|---|---|---|---|
| 1 | `OPENCODE_DISABLE_MODELS_FETCH=1` | the hardened config alone still fetches the model catalogue | the image `ENV`, and `mfr-opencode` sets it again whatever the caller's environment says |
| 2 | workers run `opencode run --standalone` | a plain run starts a shared service on `127.0.0.1:49374` that outlives it; the next worker fails on the busy port | `mfr-opencode run` adds `--standalone`; the TUI gets `opencode --standalone`; `serve`, `service`, `web`, `upgrade` and `uninstall` are refused |
| 3 | provider `timeout`, `headerTimeout`, `chunkTimeout` of 30 s | a silently dropped LiteLLM path hung over 300 s without them; with them a run exits after about attempts × 30 s | the managed config |
| 4 | an explicit `permission.shell` | v2 renamed the `bash` tool to `shell`; the trial ran it with no prompt | the managed config: unlisted commands `ask` (a headless `opencode run` rejects them and the model continues), a short allow list for git reads and commits, reads and the test and lint tools, and a deny list (push, remote and config changes, curl, wget, ssh, scp, oc, kubectl, helm, podman, docker, skopeo, pip) after it; `bash` gets the same rules. `mfr-opencode` refuses `--auto`, `--yolo` and `--dangerously-skip-permissions` |
| 5 | the container runs with `--init` | under a `sleep` PID 1 the exited service became a zombie (Podman: 3 orphans gave 3 zombies without it, 0 with it) | `agents_vm.py start` and the proof's container probe |

One more, from the Podman trial: **a serial warm-up turn before parallel workers on a
fresh HOME.** Concurrent cold starts race to create OpenCode's `opencode.db` schema
(`table account_state already exists`); the trial lost 4 of 33 workers without a
warm-up and 0 of 18 with one, under both runtimes. `mfr-agent-workers start` runs one
`mfr-opencode run` warm-up whenever the state database does not exist yet, and starts
no worker if it fails.

While a `--standalone` run lasts, its private `serve --stdio --port 0` child holds an
ephemeral `127.0.0.1` listener inside the container's network namespace (a random port,
so workers never collide). It is gone when the run ends, but anything in that namespace
can reach it meanwhile.

Also set: `autoupdate: false`, `share: disabled`, `webfetch` and `websearch` denied,
`enabled_providers` only the site LiteLLM, and `OPENCODE_DISABLE_AUTOUPDATE=1` and
`OPENCODE_DISABLE_LSP_DOWNLOAD=1`. The provider is the site LiteLLM at
`MFR_LLM_BASE_URL` with the model `MFR_LLM_MODEL`, and its key is read from the Podman
secret `/run/secrets/mfr-dev-litellm`: the **separate dev LiteLLM key**
([ADR-0009 §2](adr/0009-gap-fork.md#2-isolation-of-development-from-the-live-release)), never a
production key. The image holds no key. Model limits are a
conservative 32,000-token context and 12,000-token output: 4,096 and 8,192 were too
small for OpenCode's own compaction summary, which then ends the run, and OpenCode
sends prompts of up to about 18,000 tokens, so 12,000 still fits the context.

Probed on v2.2.5 in a container, not on the VM: with the managed file in place, a config
named by `OPENCODE_CONFIG` that holds only `instructions` and `tools` is loaded as well
(the worker repeated a phrase found only in its instructions file, and the tools set to
false were gone). Not verified on v2.2.5 and left to the site run: that
`/etc/opencode/opencode.json` outranks a project `opencode.json` (OpenCode's
documentation says so); permission keys that a project config adds next to the managed
ones. On the VM, check the delivery once: start one worker whose brief asks it to repeat
a phrase. The egress fence, not the
permission policy, is the network control.

<a id="accounts"></a>
## Accounts and credentials

The VM is inside the gap network but outside the OpenShift namespaces. It reaches
GitLab and LiteLLM, and its egress is set on the VM itself.

- `agents`: a dedicated unprivileged user with no sudo, no docker group, no kubeconfig
  and no `oc` login. Rootless Podman needs, from the admin: an `/etc/subuid` and
  `/etc/subgid` range of at least 65536 ids for `agents` (`usermod --add-subuids
  START-END --add-subgids START-END agents`); cgroups v2 with `cpu memory pids`
  delegated to `user@<uid>.service` (a `Delegate=cpu memory pids` drop-in for
  `user@.service`), or `--memory` and `--cpus` are silently unenforced; and
  `loginctl enable-linger agents`, so the container outlives the SSH session.
  `agents_vm.py preflight` checks all three and fails with the fix; `start` and the
  container proof run it first. It runs rootless Podman, herdr-core and OpenCode. `agents_vm.py
  start` refuses an account with `KUBECONFIG` or `~/.kube`, and the container gets
  `KUBECONFIG=/dev/null`. The image's `oc` binary finds no credentials.
- The admin account (separate) installs the fence and the site env file.
- Credentials of `agents`, as Podman secrets: `mfr-dev-litellm` (the dev LiteLLM key)
  and `mfr-gitlab-credentials`, a git-credential-store line
  (`https://<bot user>:<token>@<host>[:<port>]`, host and port as in
  `MFR_VM_GITLAB_REPO_URL`) for the GitLab project token (Developer role:
  `read_repository`, `write_repository`, `read_api`; never `api`). The token is
  mounted only in the broker container, never in `mfr-agents` ([GitLab broker](#gitlab-broker)).
  Rotation: `podman secret rm`, `podman secret create`, then recreate the broker container.
  **No OpenShift credential of any kind.**
- Containers on OpenShift happen only through GitLab CI (`wip` runners, read with
  `scripts/gap/ci_status.py`). The VM never creates pods.
- What the agents may read, and what stays out of their reach, is the agent class
  of [ADR-0011](adr/0011-gateway-caller-classes.md). It adds no credential or fence
  rule by itself.

<a id="site-inputs"></a>
## Site inputs

The GitLab, LiteLLM and DNS addresses, and who administers the VM's nftables rules, are
site inputs. They are never recorded in git or in an issue. Copy
[`scripts/devkit/agents-vm.env.example`](../scripts/devkit/agents-vm.env.example) to
`/etc/mfr-agents/site.env` (root:agents, 0640) and fill it in. `agents_vm.py` reads it
as literal `KEY=value` lines and refuses: a file inside a git work tree, shell syntax,
host names in an address list, ranges broader than /16 (IPv4) or /48 (IPv6), a missing
negative control, and a negative control inside an allowed address (its proof could
never fail). It also refuses an `MFR_VM_SIDE` (the side containers' state directory) that
is relative, inside `MFR_VM_WORK` or contains it, and GitLab URLs
(`MFR_VM_GITLAB_REPO_URL`, `MFR_VM_GITLAB_API`) that are not https on
`MFR_VM_GITLAB_HOST` or carry credentials, a query or a fragment. The site GitLab is
internal: when its certificate comes from a private CA, set `MFR_VM_GITLAB_CA_FILE` to a
PEM bundle of that CA (an absolute path outside `MFR_VM_WORK` and `MFR_VM_SIDE`, whose `run/`
is mounted in `mfr-agents`, in a file used for nothing
else, since it is relabelled `z` under SELinux). `start` refuses, before any container,
when that file is missing, unreadable or not a regular file, and mounts it read-only into
the broker container only, where git and the API client both use it; without the key the
image's system trust store applies and a private CA makes every broker call answer GL011.
Who owns the firewall rules is noted in the private install record.

<a id="load-the-kit-image"></a>
## Load the kit image (as `agents`)

The image comes from the verified dev kit (`mfr-devkit-<key>/image/`, an OCI layout),
not from a registry: the fence allows no registry. After the kit is verified
([runbook](runbooks/devkit-windows.md) step 1, or `install.sh`'s checks), copy its
`image/` directory to the VM and run:

```sh
podman pull oci:/path/to/mfr-devkit-<key>/image
podman tag <image id printed above> localhost/qdrant-pdf-rag-devkit:<key>
podman image inspect --format '{{.Digest}}' localhost/qdrant-pdf-rag-devkit:<key>
```

The digest must equal `scripts/tools/devkit-pin.txt` at the release commit; put both
in the site env file (`MFR_VM_KIT_IMAGE`, `MFR_VM_KIT_DIGEST`). `start` and `proof`
check the digest again and never pull (`--pull=never`).

## Egress fence (as the admin)

```sh
sudo python3 scripts/devkit/agents_vm.py render-fence --out /root/mfr-fence   # review it
sudo python3 scripts/devkit/agents_vm.py install-fence
```

- **Primary layer, nftables:** table `inet mfr_agents`. Its output chain (policy
  accept) jumps to the chain `agents_egress` only on `meta skuid <agents uid>`; there
  established traffic, DNS, GitLab and LiteLLM are accepted, and everything else is
  counted and dropped. A packet with no socket owner (IPv6 neighbour discovery, kernel
  sockets of NFS, iSCSI or WireGuard) cannot match `meta skuid`, so it stays under the
  base chain's accept: other users and the kernel are unaffected. Rootless
  Podman's network helper (pasta or slirp4netns) runs as `agents`, so container traffic
  is caught too. That includes the
  VM's own services: pasta lets a container reach the host's loopback and addresses as
  `agents` (`host.containers.internal`), so the fence has no blanket loopback accept. A
  local DNS stub such as `127.0.0.53` passes only when it is listed in `MFR_VM_DNS`.
- **Second layer, systemd:** a drop-in for `user-<uid>.slice` with `IPAddressDeny=any`,
  `IPAddressAllow=localhost` and `IPAddressAllow=` the same addresses. It covers every
  process of the user's slice, Podman's `libpod-*` scopes included. It filters both
  directions, so the viewers' SSH clients go in `MFR_VM_SSH_CLIENTS`.
- **Which loopback each layer governs.** The systemd filter is cgroup eBPF: it applies
  to the slice's sockets in every network namespace, the container's included. Without
  `localhost` it would cut the container's own `127.0.0.1`, over which every
  `opencode run --standalone` reaches its child server, so workers and the
  warm-up would fail. The nftables table lives in the host's namespace only, where
  pasta's host-side sockets and the `agents` shell are; it has no loopback accept. So
  the host's loopback is refused to `agents` by nftables alone, and the proof's
  `host-loopback` control checks exactly that layer.
- `install-fence` checks the table with `nft -c` before loading it and changes nothing
  when nft refuses it or is missing. After loading it reads the live table back
  (`nft -j list table`) and refuses unless the output chain only jumps the agents uid
  into `agents_egress` and that chain ends in a drop. It writes
  `/etc/nftables/mfr-agents.nft`; include that file from the distribution's nftables
  service configuration so it survives a reboot (a site admin decision). Re-render
  after any address change. Running it again converges on the same table and files.
- `install-fence --remove` deletes both layers: the proof's negative control only. It
  refuses while any Podman container of `agents` runs (a `conmon` of that uid), since
  that container would run unfenced; stop `mfr-agents` first. Removing again
  converges: no table and no files is the state it wants.

## Egress proof (as `agents`)

```sh
python3 scripts/devkit/agents_vm.py proof --output /path/to/private/proof-fenced.json
podman stop mfr-agents                                                  # if it runs
sudo python3 scripts/devkit/agents_vm.py install-fence --remove        # admin
python3 scripts/devkit/agents_vm.py proof --fence-off --output /path/to/private/proof-open.json
sudo python3 scripts/devkit/agents_vm.py install-fence                 # admin, at once
podman rm -f mfr-gitlab-broker mfr-agents && python3 scripts/devkit/agents_vm.py start  # if they ran
```

Each run probes from the host shell and from inside a kit container (`podman run
--init --pull=never`), with the same probe code. Fenced, it passes only when GitLab,
LiteLLM and DNS answer and every negative control (production Qdrant, the agent, the
OpenShift API, the internet, a service on the VM's loopback and one on its own address)
fails. Inside the container the loopback control targets `host.containers.internal`,
the path pasta gives to the host's loopback, and `container:loopback` must connect in
both modes: a listener on the container's own `127.0.0.1`, one byte each way, the
path OpenCode's workers need. Fence off, it passes only when those same negative
controls connect, which proves the probes can see a working path; a control that
fails either way proves nothing and is reported as such. Stdout carries labels and
states only. The JSON records hold the addresses, so they go in the private install
record, like the isolation proof's.

## Run the agents (as `agents`)

```sh
podman secret create mfr-dev-litellm /path/to/dev-litellm.key
podman secret create mfr-gitlab-credentials /path/to/git-credentials
python3 scripts/devkit/agents_vm.py start
```

To recreate the containers (a new kit image, a rotated secret, a changed site env file):
`podman rm -f mfr-gitlab-broker mfr-agents`, then `start` again.

`start` (like `proof`) refuses unless it runs as `agents` (a uid with no passwd entry
is not `agents`) and the fence is in force for that uid:
every `MFR_VM_BLOCKED` target must be refused from the host. `agents` cannot read the
nftables ruleset (netlink needs `CAP_NET_ADMIN`), so `start` checks the fence by its
effect; that holds while those targets answer without the fence, which the fence-off
proof shows. Then it runs the long-lived container `mfr-agents` from the loaded image: `--init`,
`--userns=keep-id:uid=1000770000,gid=0 --user 1000770000:0` (the default rootless user
namespace cannot map the kit's OpenShift-style uid; this maps `agents` onto it, so its
files are the container user's without `:U`), `--cap-drop=all`, `no-new-privileges`,
`MFR_VM_WORK` mounted at `/work` with the SELinux label `MFR_VM_VOLUME_LABEL` (`Z` by
default, `z` when shared, `none` without SELinux), `HOME=/work/home` (short, so the hc socket path stays under its 107-byte
limit), the LiteLLM URL and model from the site env file, the dev LiteLLM key, and
`MFR_VM_SIDE/run` at `/run/mfr` (the broker's socket and spool).

<a id="side-containers"></a>
**Side containers.** Before `mfr-agents`, `start` checks that the image holds
`mfr-gitlab-broker` and `mfr-gitlab` (a container probe with no network; an older kit is
refused with a fixed message) and runs `mfr-gitlab-broker` from the same image:
`--init`, `--restart=on-failure`, `--cap-drop=all`, `no-new-privileges`, the same
user mapping, 1 CPU, 512 MiB and 256 pids, `MFR_VM_SIDE/run` at `/run/mfr`,
`MFR_VM_SIDE/broker` at `/srv/mfr-broker`, the GitLab site keys as `MFR_GL_*` and the
secret `mfr-gitlab-credentials`, plus `MFR_VM_GITLAB_CA_FILE` read-only at
`/etc/mfr-broker/gitlab-ca.pem` when set. It has no `/work` and no LiteLLM key. The directory both
containers mount takes the shared SELinux label `z` whenever labels are on (`:Z` would
give each container a private label and lock the other out); `broker/` takes
`MFR_VM_VOLUME_LABEL`. Without the secret, `start` says so, starts `mfr-agents` alone,
and `mfr-gitlab` answers GL020. The broker shares the agents uid, so the egress fence
applies to it too.

**Resources.** For one controller and three workers the trial measured about 4
OpenCode instances at 210 to 360 MiB each and a 6 MB hc core, with up to 1.5 CPU per
start-up burst. The container requests 2 CPU and 2 GiB (`--cpu-shares=2048`,
`--memory-reservation=2048m`) and is limited to 4 CPU and 4 GiB of agent overhead plus
the agents' own tools, `MFR_VM_TOOL_CPUS` (default 2) and `MFR_VM_TOOL_MEMORY_MIB`
(default 4096): 6 CPU and 8 GiB by default, swap off. To watch usage, read the
container's cgroup (`cpu.stat` deltas over an interval, `memory.current`) or run
`podman stats` with an interval: `podman stats --no-stream` reports a lifetime-average
CPU (37 to 46% on an idle container in the trial).

**Controller and workers (mode a).** Open the controller inside the container
(`podman exec -it mfr-agents hc`, then `mfr-opencode` in a terminal). Workers are
non-interactive OpenCode runs, each on its own git worktree and branch:

```sh
mfr-agent-workers start --repo /work/<repo> --tasks tasks.txt   # one "<id><TAB><task>" per line
mfr-agent-workers collect --tasks tasks.txt                      # hc wait --json, hc read, summary
```

`start` writes each brief beside the worktrees and runs `hc run --bg --name w-<id> --cwd
<worktree> --no-parent -- env OPENCODE_CONFIG=<brief config> mfr-opencode run "<fixed
start line>"` for each line ([task briefs](#task-briefs)). `hc wait` falls back to the process exit, so no OpenCode
plugin is needed. The workers keep running if the controller, its terminal or a viewer
goes away; `collect` again from any shell. The workers commit on their branches and
push them with `mfr-gitlab` ([GitLab broker](#gitlab-broker)); the shell policy keeps
denying `git push`, `git remote` and `git config`.

### Task briefs

A worker starts with its task text and the repository, nothing else, so the brief
carries everything it is not expected to find out by reading. Write the brief before
starting the worker, in five parts:

- **TITLE**: one line naming the change.
- **PROBLEM**: what is wrong today and the required behaviour, concretely.
- **INTERFACE**: the exact names, signatures, messages, codes and values that callers
  or tests depend on, or `no interface change`.
- **WHERE**: the file paths to change.
- **MUST NOT CHANGE**: what stays as it is.

The tasks file holds one task per line, `<id><TAB><task>`. A brief of several lines goes
in its own file, named in the tasks file as `<id><TAB>@<file>` (relative to the tasks
file). `mfr-agent-workers start` does not send the brief as the prompt: it writes it to
`.briefs/<name>.md` beside the worktrees and gives the worker a config that loads it as
instructions and turns off the tools a worker does not need. OpenCode drops old turns
long before the model's limit, so a brief sent as the first message is gone a few dozen
steps in, and the worker then makes up a task from what is left. A one-line task cannot
begin with `@`. `start` refuses a name that already has a worktree or a brief, before it
writes anything, so a repeated id never changes the brief of a worker that is running.

Rules from running a hosted flash-class model, not the site model, on real fixes in this
repository:

- **One behaviour and its tests per worker.** A brief with four parts ended with nothing
  committed; the same work as single parts completed. Split "write the failing test"
  from "make it pass" when the fix touches several code paths.
- **Take the brief from the issue, word for word.** A brief rewritten from memory left
  out half of its issue.
- **A worker's report is a claim.** Exit code 0 covered runs that committed nothing or
  answered another task, and one report of passing tests on a commit that fails. The
  recheck is the `wip` pipeline at the branch's head sha, not the worker's report
  ([who marks a draft ready](#gitlab-broker)).
- **Tests run through `mfr-test`**, which is `python3 -m pytest` under a time limit
  (`MFR_TEST_LIMIT_S`, default 600 s; exit 124 at the limit). The hardened config allows
  it, denies bare `pytest`, and of the task runner allows a worker only `--list` and the
  context, lint and typecheck tasks, so `run-task.sh test` is not a way round the limit. A worker cannot tell that a test never returns: one that
  awaited forever held its worker for the rest of its hour, and on a host where test
  runs share a lock it blocked every other worker for 21 minutes. A test that is
  expected to hang on unfixed code needs its own timeout.
- **A run that ends in a compaction error is retried as it is**; one that repeats the
  same reads for an hour is stopped and its task split.

In one measurement on 12 scoped fixes with a hosted flash-class model, not the site
model, a full brief solved 23 of 24 runs (12 at each of two reasoning settings) and a
title and path only solved 6 of 12. For scoped fixes use the model's default reasoning setting; the higher
one did not solve more in that measurement.

<a id="gitlab-broker"></a>
## GitLab broker

Worker code can read every file in `mfr-agents`: `mfr-test` runs arbitrary Python as the
worker's uid, so the shell policy is not a boundary. The GitLab token therefore lives in a
second container, `mfr-gitlab-broker` ([side containers](#side-containers)), which alone
mounts the secret and enforces every rule below itself. Workers, the controller and people
use the client `mfr-gitlab` in `mfr-agents`, which holds nothing, over the Unix socket
`/run/mfr/gitlab.sock` (one JSON line each way). Both containers run as the same uid, so the
worker name a request carries is a claim; the authenticated facts are the ref and the shas,
and GitLab records the bot user.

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
  name the broker chooses, exclusively and without following links.
- **Draft merge requests** go through push options built by the broker from a fixed table:
  `merge_request.create`, `merge_request.draft`, `merge_request.target=<MFR_VM_GITLAB_TARGET>`,
  `merge_request.title=Draft: <title>` and always `merge_request.description` (the worker's,
  else the fixed `Draft from agents/<name>.`, so GitLab never fills it from a commit message). The
  client's text is only ever a title or description value (1 to 120 and up to 500 printable
  characters, no newline), so `ci.skip`, `ci.variable`, `auto_merge`, `target_project`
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
  budget; a refused request spends nothing. A state file that cannot be read or has the
  wrong shape refuses every budgeted request with GL022 until an operator repairs it or
  removes it (removing it resets the limits); a missing file is a fresh start.
- **Memory:** the broker is capped at 512 MiB; `failures` reads one JUnit archive at a time
  (up to 16 MiB, reports up to 8 MiB). git's automatic gc and maintenance are off; the
  broker runs `git gc --prune=now` itself after answering a request, when the mirror holds
  more than 16 packs or 2000 loose objects, with one pack thread, `pack.windowMemory` 64m,
  `pack.deltaCacheSize` 16m and blobs over 16 MiB never deltified. A failed gc waits an
  hour before the next try.
- **Git hygiene in the broker:** `GIT_CONFIG_GLOBAL=/dev/null`, `GIT_CONFIG_NOSYSTEM=1`,
  `core.hooksPath=/dev/null`, `GIT_TERMINAL_PROMPT=0`, only the https protocol (a bundle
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
  a minute, the rest as `other`), written when the minute ends or the broker stops. The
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
| GL021 | the rate limit is reached (4) |
| GL022 | the rate-limit state is unreadable: an operator must repair it (4) |

A local git step that fails exits 1. Error answers are the fixed texts above; GitLab's or
CI's own text reaches a client only in the payloads marked untrusted. When the broker is down, `mfr-gitlab` answers GL020 and work goes on
unpushed.

**Who marks a draft ready.** Agents push `agents/<name>` and open draft merge requests.
The `wip` pipeline at the branch's head sha is the mechanical recheck of a worker's report,
in place of someone else rerunning its tests. Only a person marks a draft ready, and only
with a green pipeline at that sha and no open advisor note. Two conditions bound this:

- **Precondition.** After a push, agent-authored `.gitlab-ci.yml` and tests run on the
  `wip` runners with no person in the loop, so the CI namespace's isolation proof
  ([ADR-0009 §2](adr/0009-gap-fork.md#2-isolation-of-development-from-the-live-release))
  must be recorded and passing before agent pushes are relied on. Until then, someone other
  than the worker reads the diff before it runs `mfr-gitlab push`.
- **Fallback.** Whether a push by the `write_repository` project token creates the draft
  merge request is a site probe (push `agents/probe-1` with `mr-draft`, then `mr-show`).
  If it does not, agents push only and a person opens the merge request.

Until the managed OpenCode config allows `mfr-gitlab`, the command is unlisted: a headless
worker's call is rejected and the controller's terminal asks the person.

<a id="windows-viewer"></a>
## Windows: view only

Windows stays a viewer. Give the viewer an SSH key in `~agents/.ssh/authorized_keys`
that can only run the observe command:

```text
restrict,pty,command="/usr/bin/python3 -I /opt/mfr-agents/scripts/devkit/agents_vm.py observe" ssh-ed25519 AAAA... viewer
```

Keep that copy of the scripts (`/opt/mfr-agents`, from the release commit) owned by the
admin and read-only to `agents`, so no agent can change what the viewer's key runs.

From Windows (OpenSSH client): `ssh -t agents@<vm> w-1` attaches to terminal `w-1`
with `hc attach --observe` (it never types or resizes; `Ctrl+\` detaches), and
`ssh agents@<vm>` with no name lists the terminals. Any other request is refused, so the
key opens no shell. Rootless Podman finds its containers through `HOME` and
`XDG_RUNTIME_DIR`, so `observe` keeps the account's own (`/run/user/<uid>` when unset).

The same applies to herdr's own remote-machine path on the VM: with the hc client's
`HOME` or runtime dir moved (to keep the 107-byte socket path short), `podman exec`
fails with "no container with name … found". Run it from the normal `agents` login, or
pass podman's environment explicitly:

```sh
hc machine add --name dev --via 'env HOME=/home/agents XDG_RUNTIME_DIR=/run/user/<uid> podman exec -i mfr-agents sh -c'
```

## Kit identity and pinning

`images/devkit/` is a kit key input, so this change produces a new kit key. Pinning is
one step ([deploy](deploy.md#ci-policy), `scripts/devkit_key.py`): the change merges with
`scripts/tools/devkit-pin.txt` untouched; on main, `.github/workflows/devkit.yml`
builds the image (which downloads and verifies the agent tools), pushes it by digest
and prints the key and digest in its job summary; one pin PR then records them in
`devkit-pin.txt` and in `.gitlab-ci.yml`'s default `CI_PYTHON_IMAGE`. An agent opens
that pin PR from the summary; the maintainer merges it. Kit packing refuses the stale
pin until then.

## Known gaps

- The site run: load, fence, both proofs, start, a worker round, and the Windows viewer.
- The systemd layer (cgroup eBPF, `IPAddressAllow=localhost`) needs real privilege; it
  was reasoned from `systemd.resource-control(5)`, not executed.
- Mode (b), the OpenCode plugin that reports OSC 7501 status, was not run on v2.
- An interactive `hc attach` from a host TTY was not run in the trial.
- The OpenCode binary bundles JavaScript dependencies whose notices it does not list
  ([licensing](licensing.md#dev-kit)).
- GitLab broker, site-only: two rootless Podman containers of one account sharing
  `MFR_VM_SIDE/run` under SELinux with the `z` label and keep-id; a push over https to
  the site GitLab with the credential-store helper (the host-run contract pushes to a TLS
  stand-in with Basic auth, under Docker); draft merge requests through push options by a
  `write_repository` project token, and their pipeline on `wip` (see the fallback above).
- `start`'s Podman arguments for the broker were checked by unit tests against a fake
  Podman only; the host-run contract runs the same pair under Docker, with the secret as a
  read-only bind mount.
- The GitLab API response shapes (pipelines, jobs, bridges, traces, artifacts, merge
  requests, notes, issues) are proven against a stub that mirrors `scripts/gap/ci_status.py`
  and GitLab's documentation, not against a GitLab server.
- The dev pod still mounts `mfr-dev-gitlab` beside agent code; the same split there needs
  a sidecar and its own change.
- GitLab broker, open limits: a worker that knows the 40-hex sha of a commit on another
  branch can name it as a parent, push it to `agents/<name>` and fetch it back (the broker
  offers no way to learn such a sha). Workers share `/run/mfr` with the broker: one can put
  an impostor socket or a directory at the socket path, hold all 8 connection slots or
  remove the spool, and a directory at the socket path stops the broker's next start; the
  uid separation of the controller-isolation track removes this. `issue-show`, `job-log`,
  `failures` and `pipeline --sha` take any id in the project, including a confidential
  issue the bot's role can read. A garbage bundle can answer GL011 instead of GL003, a
  no-op push spends push budget, and an absent sha prints as `None`.
- Whether GitLab runs quick actions from a description set by push option is not probed;
  the broker refuses either way every title or description in which a line, after that
  conversion, starts with `/`.
