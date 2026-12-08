# Site setup, egress fence, proof, and viewer

Part of [Agents on the gap orchestration VM](../agents-vm.md).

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
- The admin account (separate) installs the fence, the site env file and the
  [standing-decisions file](workers.md#standing-decisions).
- Credentials of `agents`, as Podman secrets: `mfr-dev-litellm` (the dev LiteLLM key)
  and `mfr-gitlab-credentials`, a git-credential-store line
  (`https://<bot user>:<token>@<host>[:<port>]`, host and port as in
  `MFR_VM_GITLAB_REPO_URL`) for the GitLab project token (Developer role:
  `read_repository`, `write_repository`, `read_api`; never `api`). The token is
  mounted only in the broker container, never in `mfr-agents` ([GitLab broker](gitlab-broker.md#gitlab-broker)).
  Rotation: `podman secret rm`, `podman secret create`, then recreate the broker container.
  **No OpenShift credential of any kind.**
- Containers on OpenShift happen only through GitLab CI (`wip` runners, read with
  `scripts/gap/ci_status.py`). The VM never creates pods.
- What the agents may read, and what stays out of their reach, is the agent class
  of [ADR-0011](../adr/0011-gateway-caller-classes.md). It adds no credential or fence
  rule by itself.

<a id="site-inputs"></a>
## Site inputs

The GitLab, LiteLLM and DNS addresses, and who administers the VM's nftables rules, are
site inputs. They are never recorded in git or in an issue. Copy
[`scripts/devkit/agents-vm.env.example`](../../scripts/devkit/agents-vm.env.example) to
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

`MFR_VM_ADVISOR` (`on` by default) runs the [advisor](advisor.md#advisor) beside the workers;
`MFR_VM_ADVISOR_MODEL` (`off` by default until the site's calibration gate record exists; `on` turns
it on, with or without one) runs its model stage, which starts the
model relay `mfr-advisor-llm` beside it: the relay holds the LiteLLM key and a network, the advisor
keeps neither. `MFR_VM_ADVISOR_LLM_SECRET` (default `mfr-dev-litellm`, the workers' dev key; no
second key exists today) names the Podman secret the relay mounts: when the platform issues a key
for review traffic, create that secret and set this one line (for example
`MFR_VM_ADVISOR_LLM_SECRET=mfr-advisor-litellm`); nothing else changes. `start` refuses a name
that is not a Podman secret name or that names the GitLab token, and without that secret it
prints `start: advisor-model=unconfigured (...)` and runs the advisor with its model stage off.
`MFR_VM_ADVISOR_SEND` is `off` by default (the controller reads open notes in the one digest
each `collect` prints); `controller` also types a line about each new validated
note into the controller terminal named by
`MFR_VM_ADVISOR_CONTROLLER` (default `ctl`, an hc terminal name in the controller's own core;
the controller's container types it). `MFR_VM_ADVISOR_GATE` (default
`/etc/mfr-agents/advisor-gate.json`, outside `MFR_VM_WORK` and `MFR_VM_SIDE`) names the site's
gate record for the model stage; without that file its notes are UNVALIDATED. `start` refuses other
values.

`MFR_VM_MAX_PARALLEL` (optional, 1 to 64) sets how many workers run at once; `start` passes it to
`mfr-agents` as `MFR_AGENTS_MAX_PARALLEL`, and empty keeps `mfr-agent-workers`' default of 4
([paced starts](workers.md#paced-starts)).

`MFR_VM_MIN_FREE_GIB` (optional, 2 to 1048576) is a site tunable: it replaces the free-space
floor of 20 GiB that `start` keeps for `MFR_VM_WORK`, `MFR_VM_SIDE` and Podman's image store
and that `mfr-agent-workers start` keeps for `/work` and the container's `/` ([retention and
disk](#retention-and-disk)). It may raise or lower it, never under the 2 GiB at which a running
worker is stopped; `start` refuses other values (`MFR_VM_MIN_FREE_GIB is not a whole number
of GiB from 2 to 1048576`). The container contracts set 2, so they do not depend on the
host's free disk.

`MFR_VM_DECISIONS` (default `/etc/mfr-agents/standing-decisions.md`) names the
[standing-decisions file](workers.md#standing-decisions). It must be an absolute path of letters,
digits and `._/-` (Podman's `--volume` syntax reads `:` and `,`) outside
`MFR_VM_WORK` and `MFR_VM_SIDE`, where the containers can write.

<a id="load-the-kit-image"></a>
## Load the kit image (as `agents`)

The image comes from the verified dev kit (`mfr-devkit-<key>/image/`, an OCI layout),
not from a registry: the fence allows no registry. After the kit is verified
([runbook](../runbooks/devkit-windows.md) step 1, or `install.sh`'s checks), copy its
`image/` directory to the VM and run:

```sh
podman pull oci:/path/to/mfr-devkit-<key>/image
podman tag <image id printed above> localhost/qdrant-pdf-rag-devkit:<key>
podman image inspect --format '{{.Digest}}' localhost/qdrant-pdf-rag-devkit:<key>
```

The digest must equal `scripts/tools/devkit-pin.txt` at the release commit; put both
in the site env file (`MFR_VM_KIT_IMAGE`, `MFR_VM_KIT_DIGEST`). `start` checks the digest
again (`proof` records it in its JSON); neither pulls (`--pull=never`).

<a id="egress-fence-as-the-admin"></a>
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
  `/etc/nftables/mfr-agents.nft`, a full table definition that replaces the table when
  loaded again. The drop-in persists by itself; the table does not. Keep it across a
  reboot with a oneshot unit that loads that file after firewalld
  ([runbook](../runbooks/agents-vm-windows.md#8-install-the-fence-and-keep-it-across-reboots-root)),
  not with `nftables.service`, which flushes the whole ruleset (firewalld's tables included)
  when it stops or reloads; firewalld's own reload flushes only its own table
  ([firewalld: nftables backend](https://firewalld.org/2018/07/nftables-backend)). Re-render after any address change. Running it again converges on the same table and files.
- `install-fence --remove` deletes both layers: the proof's negative control only. It
  refuses while any Podman container of `agents` runs (a `conmon` of that uid), since
  that container would run unfenced; stop every agents container first (`podman stop -i
  mfr-gitlab-broker mfr-advisor-llm mfr-advisor mfr-agents mfr-controller`). Removing again
  converges: no table and no files is the state it wants.

## Egress proof (as `agents`)

```sh
python3 scripts/devkit/agents_vm.py proof --output /path/to/private/proof-fenced.json
podman stop -i mfr-gitlab-broker mfr-advisor-llm mfr-advisor mfr-agents mfr-controller  # if they run
sudo python3 scripts/devkit/agents_vm.py install-fence --remove        # admin
python3 scripts/devkit/agents_vm.py proof --fence-off --output /path/to/private/proof-open.json
sudo python3 scripts/devkit/agents_vm.py install-fence                 # admin, at once
podman rm -f -i mfr-gitlab-broker mfr-advisor-llm mfr-advisor mfr-agents mfr-controller && python3 scripts/devkit/agents_vm.py start  # if they ran
```

Each run probes from the host shell and from inside a kit container (`podman run
--init --pull=never`), once as the workers' user and once as the controller's, with the
same probe code. Fenced, it passes only when GitLab,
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


<a id="windows-viewer"></a>
## Windows viewer

Windows stays a viewer: no agent runs there. Give the viewer an SSH key in
`~agents/.ssh/authorized_keys` that can only run the observe command:

```text
restrict,pty,command="/usr/bin/python3 -I /opt/mfr-agents/scripts/devkit/agents_vm.py observe" ssh-ed25519 AAAA... viewer
```

Keep that copy of the scripts (`/opt/mfr-agents`, from the release commit) owned by the
admin and read-only to `agents`, so no agent can change what the viewer's key runs.

From Windows (OpenSSH client): `ssh -t agents@<vm> w-1` attaches to terminal `w-1`
through `mfr-agent-workers observe`, which runs `hc attach --observe` filtered as below (it
never types or resizes; `Ctrl+\` detaches),
`ssh -t agents@<vm> controller/ctl` attaches the same way to the controller's terminal
`ctl` in its own core ([controller isolation](controller.md#controller-isolation)), and
`ssh agents@<vm>` with no name lists both cores' terminals, the workers' first.
The key runs `mfr-agent-workers observe` in the controller's container, which runs `hc attach
--observe` on a pty of its own and removes every OSC, DCS, APC, PM and SOS string (and their
C1 forms) from what it passes on, keeping CSI and SGR so the screen still renders; a string
left open past 4096 bytes is given up. Raw `hc attach --observe` does not filter: a worker's
OSC 52 reaches the viewer's terminal as written, and Windows Terminal and many others put it
on the clipboard, so a later paste would type it wherever the person pastes. Attach through
the wrapper; herdr-app's handling is unchecked (a site check), and `hc read` strips every
sequence. Watching the
controller is deliberate: its terminal holds no secret (the LiteLLM key is a Podman secret
file, never typed), and the viewer is the same person who drives it. Any other request is refused, so the
key opens no shell. Rootless Podman finds its containers through `HOME` and
`XDG_RUNTIME_DIR`, so `observe` keeps the account's own (`/run/user/<uid>` when unset).

The same applies to herdr's own remote-machine path on the VM: with the hc client's
`HOME` or runtime dir moved (to keep the 107-byte socket path short), `podman exec`
fails with "no container with name … found". Run it from the normal `agents` login, or
pass podman's environment explicitly:

```sh
hc machine add --name dev --via 'env HOME=/home/agents XDG_RUNTIME_DIR=/run/user/<uid> podman exec -i mfr-agents sh -c'
```

The workers and the controller are two cores in two containers, so herdr-app takes two
machine entries, one per core (the simpler of the two shapes: one core listing the other's
terminals would need a bridge between them, which is the route the isolation removes):

```sh
hc machine add --name ctl --via 'env HOME=/home/agents XDG_RUNTIME_DIR=/run/user/<uid> podman exec -i mfr-controller sh -c'
```

Inside `mfr-agents` the client reaches the workers' core (`HC_SOCKET`); inside
`mfr-controller` it reaches the controller's own. Never mount the controller's core socket
into another container ([controller isolation](controller.md#controller-isolation)).

**herdr-app on Windows: full control, one key per core.** Each of the two machine rows gets
an SSH key of its own whose forced command is `agents_vm.py connect` (one key per row,
because a forced command ignores what the client asks to run):

```text
restrict,command="/usr/bin/python3 -I /opt/mfr-agents/scripts/devkit/agents_vm.py connect workers" ssh-ed25519 AAAA... herdr-workers
restrict,command="/usr/bin/python3 -I /opt/mfr-agents/scripts/devkit/agents_vm.py connect ctl" ssh-ed25519 AAAA... herdr-ctl
```

No `pty`: hc's API runs over the session's stdin and stdout. `connect workers` runs exactly
`podman exec -i mfr-agents hc connect`, and `connect ctl` the same in `mfr-controller`, with
the login's `HOME`, `XDG_RUNTIME_DIR` and `PATH` (the same fallbacks as `observe`) and no
other variable, so nothing the client sends can point podman elsewhere. It ignores
`SSH_ORIGINAL_COMMAND` and any further argument (hc appends its own `sh -c '…connect'`
line, or a `cmd /d /c` one). Any other role is refused with `connect: name workers or ctl`
and exit 2 before podman runs; nothing is logged. The observe key above stays as it is. The
Windows core needs `--via` (0.1.20 or later) and equals the image's core: the dev kit carries
it and herdr-app, pinned and extracted (`herdr-core-windows/`, `herdr-app-windows/`;
`scripts/tools/herdr-core-windows-pin.txt`, `scripts/tools/herdr-app-windows-pin.txt`).
Each row reaches the VM through an SSH host alias (`HostName`, `User agents`, `IdentityFile`
the row's key, `IdentitiesOnly yes`, `BatchMode yes` in the Windows `~/.ssh/config`), so the
`--via` line holds no profile path that a space in the Windows user name would split
([runbook](../runbooks/agents-vm-windows.md) block 20):

```powershell
& $hc machine add --name agents-workers --via 'C:\Windows\System32\OpenSSH\ssh.exe -T mfr-agents-workers'
& $hc machine add --name agents-ctl --via 'C:\Windows\System32\OpenSSH\ssh.exe -T mfr-agents-ctl'
```

What a connect key gives, as run with herdr-core 0.1.22 through `connect` and real podman in
`tests/agents_vm_controller_contracts.py` (a relay stands in for sshd), and once on the
connected host from a Windows core 0.1.22 through Windows OpenSSH and a user-mode sshd with
this forced command (see [known gaps](#known-gaps) for what that run did not cover):

- **Full control as that container's user**, not only typing: hc's API lists, reads, types
  into and ends terminals, and also runs programs and reads and writes files there (`hc exec
  --on`, `hc file --on`): the workers' uid in `mfr-agents`, the controller's uid in
  `mfr-controller`. Both containers hold the dev LiteLLM key's secret file and reach the
  broker socket, so the key does too. Give these keys only to the person who drives the agents.
- **An unfiltered stream.** `connect` passes hc's own protocol: a worker's OSC 52 reached a
  raw `hc attach --observe` through the key. Whether herdr-app writes it to the Windows
  clipboard is unchecked (a site check); `observe` is the filtered view.
- **"Update" fails at its first step.** With hc 0.1.22, herdr-app's "Update" on a machine
  row (`hc machine update`) first asks the machine to run hc's own shell line (`uname -sm`);
  the key runs `hc connect` instead, and the update stops with `install_failed`, leaving the
  core's process as it was. That is hc's current update path, not a refusal the key enforces:
  the key cannot stop a change its holder makes through `hc exec` or `hc file`, within what
  the container's user may write.

**Worker text on the controller's screen.** `hc read` (and `mfr-agent-workers hc read`)
prints the rendered screen as plain text: a worker terminal that printed a title (OSC 0), a
clipboard write (OSC 52), colours, a DCS request and a cursor-position query (CSI 6n) read back
with no escape byte at all (checked with herdr-core 0.1.22, and in
`tests/agents_vm_controller_contracts.py`). `hc attach --observe` does not filter: a
worker's OSC 52 (clipboard write, payload intact), OSC 8 (hyperlink), OSC 7 (working
directory), OSC 1337, and OSC 0 and 2 (window title) reached the attaching terminal raw.
`mfr-agent-workers observe` removes them ([Windows viewer](#windows-viewer)); herdr-app is
unchecked.

## Kit identity and pinning

`images/devkit/` is a kit key input, so this change produces a new kit key. Pinning is
one step ([deploy](../deploy.md#ci-policy), `scripts/devkit_key.py`): the change merges with
`scripts/tools/devkit-pin.txt` untouched; on main, `.github/workflows/devkit.yml`
builds the image (which downloads and verifies the agent tools), pushes it by digest
and prints the key and digest in its job summary; one pin PR then records them in
`devkit-pin.txt` and in `.gitlab-ci.yml`'s default `CI_PYTHON_IMAGE`. An agent opens
that pin PR from the summary; the maintainer merges it. Kit packing refuses the stale
pin until then.

<a id="known-gaps"></a>
## Known gaps

- Controller profile: the TUI itself was not run with a model turn; its config resolution
  was, through `opencode run`. `default_agent` applies when a session has no agent, so
  `--session` on a worker's session may keep that session's `build` agent (not run), and the
  person can switch agents in the TUI. `sed -n` scripts can still write or run (`w`, `e`),
  as in the workers' profile.

- The site run: load, fence, both proofs, start, a worker round, and the Windows viewer
  (procedure: [runbook](../runbooks/agents-vm-windows.md)). Not run anywhere yet: the root
  session's `su - agents` shell with the exported `XDG_RUNTIME_DIR` and user bus; the
  fence's boot unit (`mfr-agents-fence.service`) and whether a `firewall-cmd --reload`
  leaves `inet mfr_agents` in place (the runbook checks it at the site); the broker check
  `mfr-gitlab mr-list` passing against a real broker and GitLab; and, on Windows, the
  kit's `herdr-core.exe` (its `--version`, ConPTY) and `herdr-app.exe`, whether herdr-app
  finds that core offline under `%LOCALAPPDATA%\Programs`, and whether endpoint policy
  lets either run from the profile.
- The connect keys over ssh ran once on the connected host only: a Windows core 0.1.22 and
  Windows OpenSSH to a user-mode sshd in WSL, one throwaway container, the workers' key. Not
  run: herdr-app's own window driving the rows, the controller's key, the VM's sshd and fence,
  and whether herdr-app writes a worker's OSC 52 to the Windows clipboard.
- The systemd layer (cgroup eBPF, `IPAddressAllow=localhost`) needs real privilege; it
  was reasoned from `systemd.resource-control(5)`, not executed.
- Mode (b), an OpenCode plugin that reports OSC 7501 status, was not run on v2; the
  follower plugin does not report status. hc 0.1.22 shows a headless worker as agent
  `mfr-opencode` with no status (run on a scratch core by
  `tests/opencode_follower_contracts.py`), so herdr-app lists workers without a working or
  idle state. Whether herdr-app turns on keep for the labelled workers, and what that does
  to `hc wait` and `collect`, was not run (labels alone leave keep off).
- The managed config's `doom_loop: ask` does nothing on v2.4.4: seven identical shell calls in a row all
  ran with the rule at `ask`, at `deny` and absent (executed in the sandbox), so no repeated call is
  stopped or asked about and nothing in the kit relies on it. The setting stays for a pin that honours it.
- Refusal kind not run on the pinned binary: an interactive decline without feedback
  (`Permission.DeclinedError`, not produced by `opencode run`) would land as `ask-rejected` or `other`.
- The follower's `end` record leaves `commits_ahead` and `dirty_files` `null`: without
  a git process they are not computable from the plugin; the advisor computes them. The warm-up turn writes a
  `ctl-<pid>` ledger.
- An interactive `hc attach` from a host TTY was not run in the trial.
- The no-user-namespace profile ran on the connected host's Podman default (rootless Podman
  5.7.0, crun, x86_64); the site VM's default profile, SELinux policy and an s390 host were
  not run.
- Standing decisions: a file saved by rename keeps its old text in the container until a
  restart; `mfr-agent-workers` reports it and the follower plugin sends the fixed
  unavailable line instead of that text. SELinux reading of the root-owned file without
  a relabel, on the site's policy, was not run.
- The OpenCode binary bundles JavaScript dependencies whose notices it does not list
  ([licensing](../licensing.md#dev-kit)).
- Kits built before setting 6 have `/etc/opencode` at mode 0644: their workers run
  without the managed config. `tests/devkit_image_contracts.py` fails on such a kit.
- Setting 6's edit denies are defence in depth: `mfr-test` runs any code the worker
  writes, and the shell can write those paths too. The plugin and MCP policies are the
  control. Code Mode is off for workers ([worker tools](kit-and-settings.md#worker-tools)). Where it is
  on, its `execute` goes through the same edit permission, executed on v2.4.4 with the `full_codemode`
  flag and Code Mode left on for the `build` agent: a script's `tools.write`, `tools.edit` and
  `Bun.write` to `.opencode/plugins/`, `opencode.json`, `sub/opencode.jsonc` and an absolute
  `.opencode/` path were each refused with "Blocked by configuration policy", and wrote them all with
  the `tool.use` statements removed. Whatever an allowed kit plugin does is not restricted.
- Automations outlive the worker rule in two ways (executed on v2.4.4). OpenCode's scheduler runs in
  every run: an automation that a worker of an earlier kit left in the workers' database still fires its
  command in a later worker run under the rule, and no ledger holds the command (the database file is the
  workers' own, so a row written with `python3` is the same case; not run). And the controller agent
  keeps `automation_create`: it created one whose command its profile allows, and its ledger holds the
  call without the command (firing it there was not run). A managed `"automations": false` kept the
  stored automation from firing and took the five automation tools from the controller's catalogue, so
  it is the maintainer's decision and is not set.
- A project config's `formatter` command runs after each write (executed on the pin),
  and a project or user config's provider `npm` (v1) or `package` (v2) naming a
  `file://` module imports that module (executed on the pin); no policy action covers
  either. In a worker they run as the worker uid, the same class as `mfr-test`: the
  container, the fence and the absence of credentials are the boundary. They also ran in
  the controller when `--session` opened a worker's session, as that session's project;
  `OPENCODE_DISABLE_PROJECT_CONFIG` closes that ([controller plugins](controller.md#controller-plugins)).
  A user config's provider module under the shared HOME did not run in the controller (v1
  form, with a live control); the v2 form had no live control, so it is unproven.
- Before the controller had its own uid and HOME these HOME routes were open to it:
  `~/.agents/skills` descriptions reached its prompt; `--continue` picked a session a worker
  created in `/etc/opencode/controller`, history included; a `core.fsmonitor` in
  `~/.gitconfig` (or `GIT_CONFIG_GLOBAL`) ran when it ran git in a repository; `~/.bashrc`
  set the operator's shell environment, `PATH` included; and OpenCode looked for executables
  in `~/.cache/opencode/bin`. Its HOME is now `/home/ctl`, which no worker mount reaches, so
  each of these reads the controller's own files
  ([controller isolation](controller.md#controller-isolation)); the first four are rows of
  `tests/agents_vm_controller_contracts.py`, the last is reasoned from the same HOME.
- The controller's isolation ([controller isolation](controller.md#controller-isolation)) was run under
  rootless Podman on the connected host, not on the VM, under SELinux or behind the fence:
  `tests/agents_vm_controller_contracts.py` with the pinned hc and an older kit image
  (OpenCode 2.2.5, without `/etc/opencode/controller`, and the base image's PATH) carrying
  this tree's tools. Its OpenCode rows are mechanism checks with no model turn: OpenCode's
  paths and `session list` in the controller (a worker-seeded session is absent; the worker
  sees it), the interactive shell's environment, the absent skills directory, and git status
  with the planted global config; the controller's TUI ran there only as the relay's
  target. Model turns through the controller's wrapper ran on the pinned OpenCode 2.4.4 in
  `tests/opencode_policy_contracts.py` and `tests/opencode_advisor_contracts.py` (bwrap
  sandboxes with a stub model), not in the controller's container. The `PATH` fix (no
  directory under `/opt/app-root/src`) is a recipe test and a row of
  `tests/devkit_image_contracts.py` that needs a kit built from this tree. The shared label
  `z` on `MFR_VM_WORK`, `MFR_VM_SIDE/hc` and `MFR_VM_SIDE/acks` (`:U,z`) is unproven
  under SELinux. The hc client and `mfr-gitlab` read replies from servers a worker can
  replace.
- Viewing: `mfr-agent-workers observe` (which the view-only key runs, in the controller's
  container) removes every OSC, DCS, APC, PM and SOS string from what it shows (OSC 52, 8, 7,
  1337, 0 and 2 checked in the controller contract); plain `hc attach --observe` passes them
  to the person's terminal raw (herdr-core 0.1.22), so attach through the wrapper.
  herdr-app's handling is unchecked: a site check before herdr-app watches untrusted workers.
- hc reads `notes = false` from that file (a malformed file there is refused, so it is
  parsed), but its effect, no note typed into a parent agent, was not observed. The file
  is under `/work`, so a worker can change it: `start` rewrites it each time, and a worker
  that leaves a file `start` refuses stops the next `start` until a person fixes it.
- Setting 4 resolves only the `cd` family's operands and the shell tool's `workdir` under
  `external_directory` (read in the v2.4.4 binary and executed): `cat`, `ls`, `find`, `rg`,
  `sed`, `rm`, `mkdir`, `touch`, Python and redirects read or write wherever the
  container lets them, including other workers' directories under the shared `/work`. Reads stay in
  the worktree only for the read tool, the `workdir` argument and `cd`.
- A shell rule's `*` spans words, so no allow has a `*` before a later word
  (`tests/test_devkit_agent_tools.py` checks it); a trailing `*` still lets an allowed command take
  any arguments, and `git -C`, wrapper and prefix forms ask. The test-runner directory denies
  read the command line only: an `addopts` in a config file the worker edits, or `PYTEST_ADDOPTS`,
  still reaches pytest. Combined `rm` flags such as `-vrf` are not denied, nor `fd`'s exec
  flag combined with others (`-Hx`). `sh -n` stays ask: a later `+n` runs the script.
- The policy proofs ran in bwrap, not rootless Podman, with the managed directory owned
  by the caller's uid; the root-owned directory and the runtime uid's reads are checked
  on the image by `tests/devkit_image_contracts.py`.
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
- Advisor, site-only: the two containers mounting `MFR_VM_WORK` (`z`) and the notes
  directory under SELinux with rootless Podman (the read-only second view ran in bwrap and
  the image run under Docker); the workers' hc core socket is `MFR_VM_SIDE/hc/hc.sock` (`HC_SOCKET`); without
  `MFR_ADVISOR_HC_SOCKET` the advisor falls back to the socket the pinned hc creates under
  `/work/home` with no runtime directory. The relay's spool shares the `z` label between two
  containers, which ran without SELinux only. The model stage was run against a stub only:
  the site model's answers and the six unhinted calibration diffs are unproven, so it stays
  off. C8 sees a read of `/run/secrets` only when the policy refuses it; an allowed read is
  invisible to the ledger. C2 and C4 cite committed lines: a worker with only uncommitted
  edits gets no note (dropped as having no evidence). Notes and acknowledgements are files a
  person or the controller reads; nothing blocks a push on them.
- GitLab broker, open limits: a worker that knows the 40-hex sha of a commit on another
  branch can name it as a parent, push it to `agents/<name>` and fetch it back (the broker
  offers no way to learn such a sha). Workers share `/run/mfr` with the broker: one can put
  an impostor socket or a directory at the socket path, hold all 16 connection slots or
  remove the spool, and a directory at the socket path stops the broker's next start; the
  uid separation of the controller-isolation track removes this. `issue-show`, `job-log`,
  `failures` and `pipeline --sha` take any id in the project, including a confidential
  issue the bot's role can read. A garbage bundle can answer GL011 instead of GL003, a
  no-op push spends push budget, and an absent sha prints as `None`.
- Whether GitLab runs quick actions from a description set by push option is not probed;
  the broker refuses either way every title or description in which a line, after that
  conversion, starts with `/`.
