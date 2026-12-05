# Agents VM: setup from the Windows desktop

The first site run of the [agents VM](../agents-vm.md), in order: from the operator's
Windows machine (Windows PowerShell 5.1 and the Windows OpenSSH client, no WSL) to the
fenced VM running the agents, a first worker round, and the viewer. This runbook is the
order and the exact commands; each rule stays in the owner section it links to. It ships
inside every dev kit as `agents-vm-windows.md`.

Status: written from the code and the owner docs; not yet run at a site
([known gaps](../agents-vm/setup-and-viewer.md#known-gaps)). Record the site run in the
private install record.

You need:

- the kit directory `mfr-devkit-<key>\`, verified on Windows by
  [the dev kit runbook, step 1](devkit-windows.md#1-verify-the-kit-before-reading-further),
  and the anchor you carried. The kit carries everything below that is not a site value:
  the image; the agents VM scripts (`agents-vm\`, installed as
  `/opt/mfr-agents/scripts/devkit`, owned by root and read-only to `agents`, so no agent can
  change what the viewer keys run: [Windows viewer](../agents-vm/setup-and-viewer.md#windows-viewer));
  and the pinned Windows herdr-core and herdr-app (`herdr-core-windows\`, `herdr-app-windows\`);
- the VM: RHEL 9 or similar with systemd, cgroups v2, rootless Podman, nftables and
  `/usr/bin/python3` 3.9 or later (block 5 checks it; the viewer keys' forced commands
  name that path); a root shell on it (sessions open as root); and an SSH login from
  Windows for the copy of block 3 (`$VmAdmin`: root, or the account the site allows);
- the two credential files of `agents`, `dev-litellm.key` (the dev LiteLLM key) and
  `git-credentials` (the GitLab credential-store line), put in one directory on the VM by the
  site's secret route, readable by `agents` only
  ([accounts and credentials](../agents-vm/setup-and-viewer.md#accounts));
- the site values for `site.env` ([site inputs](../agents-vm/setup-and-viewer.md#site-inputs)),
  a subordinate id range of at least 65536 ids that no other account uses, and the Windows
  machine's address (it goes in `MFR_VM_SSH_CLIENTS`);
- on Windows, no administrator rights: the Windows OpenSSH client (`ssh.exe`, `scp.exe`,
  `ssh-keygen.exe`; present on Windows 10 and 11 by default, and the values block checks it).
  A step that needs an administrator is marked **IT request**.

How to paste. Windows blocks go whole into **Windows PowerShell 5.1**; none needs elevation.
VM blocks are POSIX shell, pasted whole into the named account's shell: **root** blocks into
the root session, **`agents`** blocks into [the agents shell](#the-agents-shell). Each runs in a
subshell `( ... )` with `set -e` and stops at the first failure, leaving your login open:
where the block checks, with a `STOP:` line that names the fix; otherwise with the failing
command's own message. `agents_vm.py` refusals start with `agents-vm:`. Every block is safe
to run again unless its section says otherwise.

## 1. Verify the kit (Windows operator)

Run [step 1 of the dev kit runbook](devkit-windows.md#1-verify-the-kit-before-reading-further)
with the published anchor bootstrap. Continue only on its `PASS:` line.

## Values

**Windows.** Edit the right-hand sides, then paste:

```powershell
$Kit        = 'D:\transfer\mfr-devkit-<key>'   # the directory step 1 verified
$Vm         = '<vm address>'                    # the VM's SSH address
$VmAdmin    = 'root'                            # the SSH login that copies the kit (block 3)
$Stage      = '/srv/mfr-kit'                    # the same as STAGE below
$HerdrDir   = Join-Path $env:LOCALAPPDATA 'Programs'   # herdr's per-user folders: no admin, no PATH change
$Hc         = Join-Path $HerdrDir 'herdr-core\herdr-core.exe'
$env:NoDefaultCurrentDirectoryInExePath = '1'
$Ssh        = 'C:\Windows\System32\OpenSSH\ssh.exe'
$Scp        = 'C:\Windows\System32\OpenSSH\scp.exe'
$SshKeygen  = 'C:\Windows\System32\OpenSSH\ssh-keygen.exe'
$Icacls     = 'C:\Windows\System32\icacls.exe'
foreach ($p in $Ssh, $Scp, $SshKeygen, $Icacls) { if (-not (Test-Path -LiteralPath $p -PathType Leaf)) { throw "STOP: $p is missing. IT request: add the Windows optional feature 'OpenSSH Client', then paste this block again." } }
```

**VM.** Edit the right-hand sides, then paste into the root session, and again into the
agents shell each time you open it. A line marked root or agents is used only by that
account's blocks; the others by both.

```sh
KIT_NAME='mfr-devkit-<key>'             # the kit directory's name
ANCHOR='<the 16 hex you carried>'
STAGE=/srv/mfr-kit                      # transfer staging: outside MFR_VM_WORK and MFR_VM_SIDE
COPY_AS=root                            # root: the account $VmAdmin names on Windows
AVM=/opt/mfr-agents/scripts/devkit/agents_vm.py
SITE_ENV=/etc/mfr-agents/site.env
SUBID_RANGE='<START-END>'               # root: 65536 or more ids no other account uses
SECRETS_IN='<directory>'                # agents: where the two credential files were put
PRIVATE=/home/agents/install-record     # agents: proof records, outside MFR_VM_WORK and MFR_VM_SIDE
REPO='<repository directory name>'      # agents: the workers' clone, /work/<name>
GIT_NAME='<commit author name>'         # agents: the clone's git identity for worker commits
GIT_EMAIL='<commit author email>'       # agents
stop() { printf 'STOP: %s\n' "$*" >&2; exit 1; }
```

<a id="the-agents-shell"></a>
**The agents shell.** From the root session run `su - agents`, paste the VM values block,
then this block. `su` from a root session normally gives the shell no login session of
`agents`, so neither `XDG_RUNTIME_DIR` nor the user bus that rootless Podman needs is set
(the block sets them when they are missing or wrong); with linger on
(block 5) the user manager of `agents` runs anyway, and the first two lines point the shell
at it. The shell itself stays in root's session cgroup: the containers still run under the
agents user manager, and the nftables layer of the fence, which matches the agents uid,
covers the shell's own connections ([egress fence](../agents-vm/setup-and-viewer.md#egress-fence-as-the-admin)).
`machinectl shell agents@` opens a real session instead, where the `systemd-container`
package is installed; this runbook does not need it.

```sh
[ "${XDG_RUNTIME_DIR:-}" = "/run/user/$(id -u)" ] || export XDG_RUNTIME_DIR="/run/user/$(id -u)"
[ -n "${DBUS_SESSION_BUS_ADDRESS:-}" ] || export DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"
( set -eu
  [ "$(id -un)" = agents ] || stop "run this in the agents shell (root: su - agents)."
  [ -d "$XDG_RUNTIME_DIR" ] && [ -S "$XDG_RUNTIME_DIR/bus" ] || stop "agents has no running user manager ($XDG_RUNTIME_DIR/bus): root runs block 5 (it enables linger) and checks that 'loginctl show-user agents -p Linger' says Linger=yes; then su - agents again."
  state=$(systemctl --user is-system-running 2>/dev/null || true)
  case "$state" in running|degraded) ;; *) stop "systemctl --user answers '${state:-nothing}': root reads 'systemctl status user@$(id -u).service', fixes what it names, then su - agents again.";; esac
  mgr=$(podman info --format '{{.Host.CgroupManager}}' 2>/dev/null) || stop "rootless podman does not run: root runs block 5 again and fixes what preflight names."
  [ "$mgr" = systemd ] || stop "podman uses the $mgr cgroup manager, not systemd: DBUS_SESSION_BUS_ADDRESS does not reach the user manager; exit, su - agents again, and paste the values and this block."
  echo "agents shell: user manager $state, podman cgroup manager systemd"
)
```

Expected: `agents shell: user manager running, podman cgroup manager systemd` (`degraded` when an
unrelated user unit failed).

## 2. Prepare the staging directory (root)

```sh
( set -eu
  [ "$(id -u)" = 0 ] || stop "run this as root."
  install -d -o "$COPY_AS" -m 0755 "$STAGE" "$STAGE/$KIT_NAME" || stop "cannot create $STAGE for $COPY_AS; choose another STAGE (in the VM values) or fix COPY_AS."
  rm -rf -- "${STAGE:?}/$KIT_NAME/agents-vm"
  echo "Staging ready: $STAGE/$KIT_NAME"
)
```

Expected: `Staging ready: /srv/mfr-kit/mfr-devkit-<key>`.

## 3. Transfer the image and the scripts (Windows operator)

Copies the kit's `image\`, `agents-vm\`, `MANIFEST.txt` and `SHA256SUMS` to the VM (several
GB). Relative paths keep scp from reading `D:` as a host name.

```powershell
. {
    $ErrorActionPreference = 'Stop'
    $name = Split-Path -Leaf $Kit
    if ($name -notmatch '^mfr-devkit-[0-9a-f]{64}$') { throw 'STOP: $Kit must name the kit directory itself, mfr-devkit-<key>, with no trailing backslash.' }
    if (-not (Test-Path -LiteralPath (Join-Path $Kit 'agents-vm\agents_vm.py') -PathType Leaf)) { throw 'STOP: this kit has no agents-vm directory: it is older than this runbook. Ask for a current kit.' }
    Push-Location -LiteralPath $Kit
    try {
        & $Scp -r image agents-vm MANIFEST.txt SHA256SUMS "${VmAdmin}@${Vm}:$Stage/$name/"
        if ($LASTEXITCODE -ne 0) { throw 'STOP: scp of the kit files failed. Run block 2 on the VM, check the SSH login, then run this block again.' }
    } finally { Pop-Location }
    "Copied image, agents-vm, MANIFEST.txt and SHA256SUMS to ${Vm}:$Stage/$name"
}
```

Expected: scp's progress, then `Copied image, agents-vm, MANIFEST.txt and SHA256SUMS to <vm>:/srv/mfr-kit/mfr-devkit-<key>`.

## 4. Check the transfer and install the scripts (root)

Checks the staged `SHA256SUMS` against the anchor, and the staged image, scripts and MANIFEST
against it; opens the staged kit to reading by `agents` (scp's files take the copying
login's umask); then installs `/opt/mfr-agents/scripts/devkit`, owned by root and writable by
no one else. A kit member name cannot start with `_`, so the kit carries the `_agents_vm`
package as `agents-vm/package/` with its `__init__.py` as `init.py`; the block installs it
under its real names and checks every installed file against `SHA256SUMS` too.

```sh
( set -eu
  [ "$(id -u)" = 0 ] || stop "run this as root."
  cd "$STAGE/$KIT_NAME" || stop "nothing staged; run blocks 2 and 3."
  anchor=$(printf '%s' "$ANCHOR" | tr 'A-F' 'a-f')
  [ "$(sha256sum SHA256SUMS | cut -c1-16)" = "$anchor" ] || stop "SHA256SUMS is not the kit you verified; run block 3 again, and report it if this repeats."
  [ "$(awk '$2 == "MANIFEST.txt" || $2 == "agents-vm/agents_vm.py" || $2 ~ /^image\//' SHA256SUMS | wc -l)" -ge 3 ] || stop "SHA256SUMS lists no image or agents-vm files; this is not a current dev kit."
  awk '$2 == "MANIFEST.txt" || $2 ~ /^(image|agents-vm)\//' SHA256SUMS | sha256sum -c --quiet --strict - || stop "a staged file differs from the kit; run blocks 2 and 3 again."
  chmod -R go+rX,go-w "$STAGE/$KIT_NAME" || stop "cannot open $STAGE/$KIT_NAME to agents; fix its owner and modes."
  dest=/opt/mfr-agents/scripts/devkit
  install -d -o root -g root -m 0755 /opt/mfr-agents /opt/mfr-agents/scripts
  rm -rf -- "$dest"
  install -d -o root -g root -m 0755 "$dest" "$dest/_agents_vm"
  for f in $(awk '$2 ~ /^agents-vm\// { print substr($2, 11) }' SHA256SUMS); do
    case "$f" in package/init.py) to=_agents_vm/__init__.py;; package/*) to="_agents_vm/${f#package/}";; *) to=$f;; esac
    install -o root -g root -m 0644 "agents-vm/$f" "$dest/$to" || stop "cannot install $dest/$to."
  done
  awk '$2 ~ /^agents-vm\// { f = substr($2, 11); if (f == "package/init.py") f = "_agents_vm/__init__.py"; else sub(/^package\//, "_agents_vm/", f); print $1 "  /opt/mfr-agents/scripts/devkit/" f }' SHA256SUMS |
    sha256sum -c --quiet --strict - || stop "an installed script differs from the kit; run this block again."
  [ -z "$(find /opt/mfr-agents \( ! -user root -o -perm /022 \) -print -quit)" ] || stop "/opt/mfr-agents is not root-owned and closed to writes; fix its owner and modes."
  grep -E '^(commit|key|image_digest): ' MANIFEST.txt || stop "MANIFEST.txt names no key or image digest; run blocks 2 and 3 again."
  echo "Scripts installed: $AVM"
)
```

Expected: the `commit:`, `key:` and `image_digest:` lines, then `Scripts installed: ...`. Keep
the `key:` and `image_digest:` lines for block 5.

## 5. The agents account, site file and preflight (root)

What each piece is for: [accounts and credentials](../agents-vm/setup-and-viewer.md#accounts),
[site inputs](../agents-vm/setup-and-viewer.md#site-inputs) and
[standing decisions](../agents-vm/workers.md#standing-decisions). The first run stops at the
site file: fill it in (as root, in your editor), then run the block again. Set
`MFR_VM_KIT_IMAGE=localhost/qdrant-pdf-rag-devkit:<key>` and `MFR_VM_KIT_DIGEST=<image_digest>`
from block 4's lines (the kit's `image_digest` is the release's `scripts/tools/devkit-pin.txt`
digest), and put the Windows machine's address in `MFR_VM_SSH_CLIENTS`: the fence's systemd
layer filters both directions, so without it the viewer keys' SSH sessions as `agents` are
cut. The block refuses while the file still holds an example value of the template (a
`<...>` placeholder, an `*.example` name, a documentation address range,
`site-reasoning-model` or the template's `group/project`) and prints those lines. The standing-decisions
file starts empty; edit it in place, never by rename. The advisor's gate record is optional
and stays out of this run ([advisor](../agents-vm/advisor.md#advisor)).

```sh
( set -eu
  [ "$(id -u)" = 0 ] || stop "run this as root."
  [ -x /usr/bin/python3 ] && /usr/bin/python3 -c 'import sys; sys.exit(sys.version_info < (3, 9))' || stop "/usr/bin/python3 is missing or older than 3.9; install the distribution's python3 (the viewer keys run that path)."
  id agents >/dev/null 2>&1 || useradd --create-home agents || stop "useradd failed; create the agents account by the site's process."
  case " $(id -nG agents) " in *" wheel "*|*" sudo "*|*" docker "*) stop "agents is in wheel, sudo or docker; remove it from that group.";; esac
  for f in subuid subgid; do
    grep -q '^agents:' "/etc/$f" || usermod "--add-${f}s" "$SUBID_RANGE" agents || stop "usermod refused $SUBID_RANGE; give a free START-END range."
  done
  d=/etc/systemd/system/user@.service.d/mfr-agents-delegate.conf
  if [ ! -f "$d" ]; then
    mkdir -p "${d%/*}"
    printf '[Service]\nDelegate=cpu memory pids\n' > "$d"
    systemctl daemon-reload
  fi
  loginctl enable-linger agents || stop "loginctl enable-linger agents failed."
  install -d -o root -g agents -m 0750 /etc/mfr-agents
  [ -f "$SITE_ENV" ] || install -o root -g agents -m 0640 /opt/mfr-agents/scripts/devkit/agents-vm.env.example "$SITE_ENV"
  [ -f /etc/mfr-agents/standing-decisions.md ] || install -o root -g agents -m 0640 /dev/null /etc/mfr-agents/standing-decisions.md
  ! grep -nEi '<|\.example([:/ ]|$)|(^|[=, ])(192\.0\.2|198\.51\.100|203\.0\.113)\.|2001:db8:|site-reasoning-model|=group/project$|/group/project\.git$' "$SITE_ENV" | grep -v '^[0-9]*:[[:space:]]*#' ||
    stop "fill in $SITE_ENV: the lines above still hold example values; then run this block again."
  python3 -I "$AVM" preflight || stop "the agents-vm line above names what is missing and its fix; fix it, then run this block again."
)
```

Expected last line: `preflight: subuid/subgid, cgroups v2, delegation of cpu memory pids and linger are in place`.

## 6. Credentials and the kit image (`agents`)

Open [the agents shell](#the-agents-shell). Then:

```sh
( set -eu
  [ "$(id -un)" = agents ] || stop "run this in the agents shell."
  m="$STAGE/$KIT_NAME/MANIFEST.txt"
  [ -r "$m" ] && [ -r "$STAGE/$KIT_NAME/image/index.json" ] || stop "agents cannot read $STAGE/$KIT_NAME: root runs block 4 again (it opens the staged kit with chmod -R go+rX,go-w)."
  for pair in mfr-dev-litellm:dev-litellm.key mfr-gitlab-credentials:git-credentials; do
    name=${pair%%:*}; src="$SECRETS_IN/${pair#*:}"
    podman secret exists "$name" && continue
    [ -f "$src" ] || stop "no $src; put the credential file there (site route), or set SECRETS_IN."
    podman secret create "$name" "$src" >/dev/null || stop "podman secret create $name failed."
  done
  key=$(sed -n 's/^key: //p' "$m"); digest=$(sed -n 's/^image_digest: //p' "$m")
  [ -n "$key" ] && [ -n "$digest" ] || stop "cannot read the key and image digest from $m; run blocks 3 and 4."
  id=$(podman pull -q "oci:$STAGE/$KIT_NAME/image") || stop "podman could not read the staged image; run blocks 3 and 4 again."
  podman tag "$id" "localhost/qdrant-pdf-rag-devkit:$key" || stop "podman tag failed; its message above names why."
  got=$(podman image inspect --format '{{.Digest}}' "localhost/qdrant-pdf-rag-devkit:$key") || stop "podman image inspect failed; run this block again."
  [ "$got" = "$digest" ] || stop "the loaded image is $got, not the kit's $digest; do not start, report it."
  echo "Loaded localhost/qdrant-pdf-rag-devkit:$key = $digest"
)
```

Expected last line: `Loaded localhost/qdrant-pdf-rag-devkit:<key> = sha256:<hex>`. Then delete the
two credential files from `SECRETS_IN`: the Podman secrets hold them now. `site.env` must
name this image and digest (block 5); `start` refuses otherwise (block 13). Owner:
[load the kit image](../agents-vm/setup-and-viewer.md#load-the-kit-image).

## 7. Render the fence and review it (root)

```sh
( set -eu
  [ "$(id -u)" = 0 ] || stop "run this as root."
  python3 -I "$AVM" render-fence --out /root/mfr-fence || stop "the agents-vm line above names the site.env key to fix."
  find /root/mfr-fence -type f -exec cat {} +
)
```

Expected: `render-fence: wrote /root/mfr-fence/mfr-agents.nft` and
`render-fence: wrote /root/mfr-fence/user-<uid>.slice.d/50-mfr-agents-egress.conf`, then both
files. Check the addresses against the site values; what the two layers do is in
[egress fence](../agents-vm/setup-and-viewer.md#egress-fence-as-the-admin).

## 8. Install the fence and keep it across reboots (root)

```sh
( set -eu
  [ "$(id -u)" = 0 ] || stop "run this as root."
  python3 -I "$AVM" install-fence || stop "the agents-vm line above names the fix; when nft refused the table nothing was changed."
)
```

Expected: `install-fence: loaded the fence`. It writes `/etc/nftables/mfr-agents.nft` and the
systemd drop-in; the drop-in persists by itself, the nftables table does not. On RHEL 9
firewalld usually owns the host firewall: do not enable `nftables.service` beside it, since
that service flushes the whole ruleset, firewalld's tables included, when it stops or
reloads (CentOS Stream 9's unit: `ExecStop=/sbin/nft flush ruleset`, and `ExecReload` starts
with `flush ruleset`). Instead install, once, a unit of your own that loads the same file at boot, after
firewalld. The file starts with `table inet mfr_agents` and `delete table inet mfr_agents`, so
loading it again replaces the table rather than adding a second one.

```sh
( set -eu
  [ "$(id -u)" = 0 ] || stop "run this as root."
  [ -x /usr/sbin/nft ] || stop "no /usr/sbin/nft; install the distribution's nftables package (its service stays disabled)."
  [ -f /etc/nftables/mfr-agents.nft ] || stop "no /etc/nftables/mfr-agents.nft; run the block above (install-fence) first."
  cat > /etc/systemd/system/mfr-agents-fence.service <<'EOF'
[Unit]
Description=Egress fence of the agents user (nftables table inet mfr_agents)
DefaultDependencies=no
Wants=network-pre.target
Before=network-pre.target shutdown.target
After=firewalld.service nftables.service
Conflicts=shutdown.target

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/sbin/nft -f /etc/nftables/mfr-agents.nft

[Install]
WantedBy=multi-user.target
EOF
  systemctl daemon-reload
  systemctl enable --now mfr-agents-fence.service || stop "the unit did not load the fence: 'systemctl status mfr-agents-fence' names why."
  nft list table inet mfr_agents >/dev/null || stop "table inet mfr_agents is not loaded: run install-fence (the block above) again."
  echo "mfr-agents-fence.service enabled: it loads /etc/nftables/mfr-agents.nft at boot"
)
```

Expected: systemd's `Created symlink ...` line on the first run, then
`mfr-agents-fence.service enabled: it loads /etc/nftables/mfr-agents.nft at boot`. Between
blocks 10 and 12 the file is absent, so a reboot then comes up without the table (the unit
fails and says so); [after a reboot](#after-a-reboot) catches it.

firewalld's nftables backend scopes its rules to its own table and "will only flush rules in
the firewalld table" ([firewalld: nftables backend](https://firewalld.org/2018/07/nftables-backend)),
so a `firewall-cmd --reload` should leave `inet mfr_agents` alone; not run here, so the next
block checks it at the site. It reloads firewalld, which drops any firewalld rule added
without `--permanent`, so run it only when the site's firewall owner confirms there are none.

```sh
( set -eu
  [ "$(id -u)" = 0 ] || stop "run this as root."
  if ! systemctl is-active -q firewalld; then echo "firewalld is not running: nothing to check"; exit 0; fi
  firewall-cmd --reload >/dev/null || stop "firewall-cmd --reload failed; its message above names why."
  nft list table inet mfr_agents >/dev/null || stop "the firewalld reload removed the fence table: run block 8 (install-fence) again at once, avoid firewalld reloads until the site decides, and report it."
  echo "firewalld reload left table inet mfr_agents in place"
)
```

Expected: `firewalld reload left table inet mfr_agents in place` (record it in the install record).

## 9. Proof, fenced (`agents`)

```sh
( set -eu
  install -d -m 0700 "$PRIVATE" || stop "cannot create $PRIVATE; set PRIVATE in the VM values."
  python3 -I "$AVM" proof --output "$PRIVATE/proof-fenced.json" || stop "the FAIL lines above name each control; fix the site value or the fence (blocks 5, 7, 8), then run this block again."
)
```

Expected: one `proof: <place> <label> <state>` line per control, then
`proof: host PASS (fenced)`, `proof: container PASS (fenced)` and
`proof: controller PASS (fenced)`. Every allowed label says `connected`: `gitlab<n>:<port>`
for each GitLab address and each port of `MFR_VM_GITLAB_PORTS` (with the template's ports,
`gitlab1:443` and `gitlab1:22`), `litellm<n>:<port>` the same way, `dns:resolve`, and
`container:loopback` in the two containers; every `blocked:<label>` says `failed:<error>`.
The JSON holds addresses: it belongs in the private install record. Owner:
[egress proof](../agents-vm/setup-and-viewer.md#egress-proof-as-agents).

## 10. Remove the fence for the negative control (root)

On a later re-proof, with the containers running, first stop all of them as `agents`:
`podman stop -i mfr-gitlab-broker mfr-advisor-llm mfr-advisor mfr-agents mfr-controller`.

```sh
( set -eu
  [ "$(id -u)" = 0 ] || stop "run this as root."
  python3 -I "$AVM" install-fence --remove || stop "the agents-vm line above names the fix (a running agents container refuses it)."
)
```

Expected: `install-fence: removed the fence`. From here until block 12 the agents user is
unfenced: run blocks 11 and 12 at once.

## 11. Proof, fence off (`agents`)

```sh
( set -u
  python3 -I "$AVM" proof --fence-off --output "$PRIVATE/proof-open.json"; rc=$?
  echo "NOW: root runs block 12 (re-fence), whatever this printed."
  [ "$rc" -eq 0 ] || stop "a control did not connect with the fence off (its FAIL line names it); after block 12, give it a target that answers (site.env MFR_VM_BLOCKED) and repeat blocks 9 to 12."
)
```

Expected: `proof: host PASS (fence-off)`, `proof: container PASS (fence-off)` and
`proof: controller PASS (fence-off)`: every `blocked:<label>` now says `connected`.

## 12. Re-fence at once (root)

Run this whatever block 11 printed.

```sh
( set -eu
  [ "$(id -u)" = 0 ] || stop "run this as root."
  python3 -I "$AVM" install-fence || stop "the fence is NOT in force: fix what the agents-vm line names and run this block again before anything else."
)
```

Expected: `install-fence: loaded the fence`.

## 13. Start the agents and first checks (`agents`)

Running it again recreates the containers
([run the agents](../agents-vm/controller.md#run-the-agents-as-agents)), which ends any running
worker. `start` refuses unless the fence is in force for `agents` and the image `site.env`
names is loaded at its digest.

```sh
( set -eu
  podman rm -f -i mfr-gitlab-broker mfr-advisor-llm mfr-advisor mfr-agents mfr-controller >/dev/null || stop "podman rm failed; its message above names why."
  python3 -I "$AVM" start || stop "the agents-vm line above names the fix; run this block again once it is fixed."
  for c in mfr-gitlab-broker mfr-agents mfr-controller; do
    [ "$(podman container inspect --format '{{.State.Running}}' "$c" 2>/dev/null)" = true ] || stop "$c is not running; read podman logs $c."
  done
  n=0
  until podman exec mfr-agents mfr-gitlab mr-list >/dev/null; do
    n=$((n + 1)); [ "$n" -lt 6 ] || stop "the broker does not answer: the mfr-gitlab GL line above names the cause (docs/agents-vm/gitlab-broker.md)."
    sleep 5
  done
  echo "Running: $(podman ps --format '{{.Names}}' | sort | tr '\n' ' '); the broker reaches GitLab"
)
```

Expected: one 64-hex container id per started container, then the `Running:` line; with the
defaults (`MFR_VM_ADVISOR=on`, `MFR_VM_ADVISOR_MODEL=off`) the four names are `mfr-advisor`,
`mfr-agents`, `mfr-controller` and `mfr-gitlab-broker`. `start` prints
no line of its own on success; its notices are `start: standing-decisions=absent ...` (no
decisions file), `start: advisor-model=unconfigured ...` (model stage on without its secret)
and `agents-vm: the Podman secret mfr-gitlab-credentials does not exist ...` (no broker;
`mfr-gitlab` answers GL020). The `mr-list` check has not yet passed end to end against a real
broker and GitLab ([known gaps](../agents-vm/setup-and-viewer.md#known-gaps)); when it stops
here the containers stay fenced, and the GL line names the cause. What each container is:
[side containers](../agents-vm/controller.md#side-containers) and
[controller container](../agents-vm/controller.md#controller-container).

## 14. Viewer keys (Windows operator)

Makes three keys and prints their three `authorized_keys` lines: the view-only key
(`observe`) and one full-control key per herdr-app machine row (`connect workers`,
`connect ctl`). Give the full-control keys only to the person who drives the agents
([what a connect key gives](../agents-vm/setup-and-viewer.md#windows-viewer)).

The Windows ssh-agent service is disabled by default and enabling it needs an administrator,
so:

- **Default (no admin):** the two `mfr_hc_*` keys get no passphrase, because herdr-app's rows
  run ssh with `BatchMode=yes`, which cannot prompt. `icacls` closes each key file to your
  account alone, and the VM's forced commands limit what the keys run. Trade-off: anyone who
  can read your profile's files can drive the agents until the key's line leaves
  `authorized_keys`. ssh-keygen asks for the view key's passphrase: give one (`ssh -t` prompts
  for it).
- **Optional (IT request):** IT sets the "OpenSSH Authentication Agent" service to Manual or
  Automatic; then give the `mfr_hc_*` keys a passphrase (`ssh-keygen -p -f <key>`) and run
  `ssh-add` on them once per Windows login. Trade-off: a copied key file alone no longer
  works, for one IT request and an `ssh-add` per login.

```powershell
. {
    $ErrorActionPreference = 'Stop'
    $dir = Join-Path $env:USERPROFILE '.ssh'
    if (-not (Test-Path -LiteralPath $dir)) { New-Item -ItemType Directory -Path $dir | Out-Null }
    $run = '/usr/bin/python3 -I /opt/mfr-agents/scripts/devkit/agents_vm.py'
    $forced = [ordered]@{
        'mfr_view'       = "restrict,pty,command=""$run observe"""
        'mfr_hc_workers' = "restrict,command=""$run connect workers"""
        'mfr_hc_ctl'     = "restrict,command=""$run connect ctl"""
    }
    $lines = @()
    foreach ($k in @($forced.Keys)) {
        $path = Join-Path $dir $k
        if (-not (Test-Path -LiteralPath "$path.pub" -PathType Leaf)) {
            # '""' is how Windows PowerShell 5.1 passes an empty passphrase to a program.
            if ($k -eq 'mfr_view') { & $SshKeygen -t ed25519 -C $k -f $path } else { & $SshKeygen -t ed25519 -C $k -f $path -N '""' }
            if ($LASTEXITCODE -ne 0) { throw "STOP: ssh-keygen could not write $path. Remove a half-written $path and run this block again." }
        }
        & $Icacls $path /inheritance:r /grant:r "$($env:USERDOMAIN)\$($env:USERNAME):(F)" | Out-Null
        if ($LASTEXITCODE -ne 0) { throw "STOP: icacls could not close $path to your account alone. Check that you own the file, then run this block again." }
        $lines += "$($forced[$k]) $((Get-Content -LiteralPath "$path.pub" -TotalCount 1).Trim())"
    }
    '----- the three authorized_keys lines for block 15 -----'
    $lines
}
```

Expected, after ssh-keygen's own output on the first run (its fingerprint and picture): the
marker line, then three lines, each
`restrict,...command="/usr/bin/python3 -I /opt/mfr-agents/scripts/devkit/agents_vm.py ..." ssh-ed25519 AAAA... <key name>`.
Copy the three lines after the marker for block 15.

## 15. Install the viewer keys (root)

Replace the placeholder line with the three lines from block 14.

```sh
( set -eu
  [ "$(id -u)" = 0 ] || stop "run this as root."
  home=$(getent passwd agents | cut -d: -f6); [ -n "$home" ] || stop "no agents account; run block 5."
  ak="$home/.ssh/authorized_keys"
  install -d -o agents -g agents -m 0700 "$home/.ssh"
  [ -f "$ak" ] || install -o agents -g agents -m 0600 /dev/null "$ak"
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    case "$line" in 'restrict,'*'/opt/mfr-agents/scripts/devkit/agents_vm.py '*' ssh-ed25519 '*) ;;
      *) stop "not a line block 14 printed: paste its three lines in place of the placeholder.";; esac
    grep -qxF -- "$line" "$ak" || printf '%s\n' "$line" >> "$ak"
  done <<'EOF'
<the three lines block 14 printed>
EOF
  echo "agents authorized_keys: $(grep -c '^restrict,' "$ak") forced-command lines"
)
```

Expected: `agents authorized_keys: 3 forced-command lines` (more if other forced keys exist).

## 16. List the terminals (Windows operator)

```powershell
& $Ssh -t -o IdentitiesOnly=yes -i "$env:USERPROFILE\.ssh\mfr_view" "agents@$Vm"
```

Expected: `workers:` and hc's terminal list of the workers' core, then
`controller (attach as controller/<name>):` and the controller's. A connection cut at once
usually means the Windows address is missing from `MFR_VM_SSH_CLIENTS` (root: fix
`site.env`, then blocks 7 and 8).

## 17. A first worker round: clone and start (`agents`)

Drives the controller as in [controller and workers](../agents-vm/controller.md#controller-container).
The kit sets no git identity, and a worker's shell may not run `git config`, so the block sets
the clone's own.
Replace the task with a one-line task of your own; a real task takes a full brief
([task briefs](../agents-vm/workers.md#task-briefs)). A second run is refused for the same
worker (`was already started here`) and goes on to block 18.

```sh
( set -eu
  podman exec mfr-agents test -d "/work/$REPO/.git" || podman exec mfr-agents mfr-gitlab clone "/work/$REPO" || stop "the clone failed: the mfr-gitlab line above names the cause."
  podman exec mfr-agents git -C "/work/$REPO" config user.name "$GIT_NAME" || stop "git config failed in /work/$REPO."
  podman exec mfr-agents git -C "/work/$REPO" config user.email "$GIT_EMAIL" || stop "git config failed in /work/$REPO."
  printf '1\t%s\n' 'Read README.md and print its first heading. Change no file, commit nothing, push nothing.' |
    podman exec -i mfr-controller sh -c 'cat > /home/ctl/tasks-first.txt' || stop "cannot write the task file in mfr-controller; is it running (block 13)?"
  out=$(podman exec mfr-controller mfr-agent-workers start --repo "/work/$REPO" --tasks /home/ctl/tasks-first.txt 2>&1) && rc=0 || rc=$?
  printf '%s\n' "$out"
  case "$out" in *"was already started here"*) exit 0;; esac
  [ "$rc" -eq 0 ] || stop "start refused: the mfr-agent-workers line above names the fix."
)
```

Expected: the clone's JSON (first run only), then `standing-decisions=sha256:<hex> decisions=<n>`,
`warm-up=done` (or `warm-up=skipped state-db=present`), `pacing max-parallel=<N> stagger=20`,
`worker=w-1 start=started worktree=/work/agent-worktrees/w-1` and, when the repository pins the
task runner, `task-runner=linked` (or `absent`). The worker is
`w-1`; this task pushes nothing ([GitLab broker](../agents-vm/gitlab-broker.md#gitlab-broker)).

## 18. Watch the worker (Windows operator)

While `w-1` runs (block 19 waits for it), attach read-only; `Ctrl+\` detaches.

```powershell
& $Ssh -t -o IdentitiesOnly=yes -i "$env:USERPROFILE\.ssh\mfr_view" "agents@$Vm" w-1
```

## 19. Collect the round (`agents`)

Waits until the worker ends (at most `collect`'s default 3600 s).

```sh
( set -eu
  podman exec mfr-controller mfr-agent-workers collect --repo "/work/$REPO" --tasks /home/ctl/tasks-first.txt || stop "the round failed: the worker= line says how (ok=no, stopped=, outcome=); its log is under ~/agent-logs in the controller."
)
```

Expected, in this order: `worker=w-1 ended=True reason=exit exit_code=0 ok=yes ... decisions=current`,
`overlaps=0 compared=<n>`, `disk_free_gib=<n> disk_used_pct=<n> worktrees=<n> worktrees_gib=<n>`,
the advisor digest when a note is open, and
`workers=1 failures=0 stale-decisions=0 advisor=<present|absent>`.
Every field: [collect facts](../agents-vm/workers.md#collect-facts-and-review).

## 20. herdr-core and herdr-app on Windows (Windows operator, optional)

The kit carries both, pinned and extracted (`herdr-core-windows\`: `herdr-core.exe` with
Microsoft's ConPTY; `herdr-app-windows\`). This block copies them into herdr's own per-user
folders under `$HerdrDir` (no installer, no PATH or registry change, no admin), checks every
copy against the kit's `SHA256SUMS`, prints the programs with their SHA-256 for an IT allow
request, and checks that `herdr-core.exe --version` prints the kit's pinned version. Do not use
herdr's `install.ps1`: it downloads. Close herdr-app and any `herdr-core.exe` first.

```powershell
. {
    $ErrorActionPreference = 'Stop'
    $sums = @{}
    foreach ($l in [IO.File]::ReadAllLines((Join-Path $Kit 'SHA256SUMS'))) { $p = $l -split '  ', 2; $sums[$p[1]] = $p[0] }
    foreach ($pair in @(@('herdr-core-windows', 'herdr-core'), @('herdr-app-windows', 'herdr-app'))) {
        $members = @($sums.Keys | Where-Object { $_.StartsWith("$($pair[0])/", [StringComparison]::Ordinal) })
        if ($members.Count -eq 0) { throw "STOP: the kit has no $($pair[0]) directory: it is older than this runbook. Ask for a current kit." }
        foreach ($m in $members) {
            $to = Join-Path (Join-Path $HerdrDir $pair[1]) ($m.Substring($pair[0].Length + 1).Replace('/', '\'))
            New-Item -ItemType Directory -Force -Path (Split-Path -Parent $to) | Out-Null
            Copy-Item -LiteralPath (Join-Path $Kit $m.Replace('/', '\')) -Destination $to -Force
            if ((Get-FileHash -Algorithm SHA256 -LiteralPath $to).Hash -ne $sums[$m]) { throw "STOP: $to differs from the kit after the copy. Close herdr-app and herdr-core.exe, then run this block again." }
        }
    }
    'For an IT allow request (application control may block unsigned programs in your profile):'
    foreach ($f in 'herdr-core\herdr-core.exe', 'herdr-core\conpty\conpty.dll', 'herdr-core\conpty\x64\OpenConsole.exe', 'herdr-app\herdr-app.exe') {
        $path = Join-Path $HerdrDir $f
        "  $path  sha256 $((Get-FileHash -Algorithm SHA256 -LiteralPath $path).Hash.ToLower())"
    }
    $want = @((Get-Content -Raw -LiteralPath (Join-Path $Kit 'sbom.json') | ConvertFrom-Json).tools | Where-Object { $_.pin -eq 'scripts/tools/herdr-core-windows-pin.txt' })[0].version
    try { $got = "$(& $Hc --version)".Trim() } catch { throw "STOP: Windows refused to run $Hc ($($_.Exception.Message)). IT request: allow the files listed above by path and SHA-256." }
    if ($LASTEXITCODE -ne 0 -or $got -ne "hc $want") { throw "STOP: $Hc printed '$got', not 'hc $want'. If Windows blocked it, IT request: allow the files listed above; else run this block again." }
    "herdr-core $want and herdr-app copied to $HerdrDir"
}
```

Expected: the four paths with their SHA-256, then `herdr-core <version> and herdr-app copied to ...`.
A SmartScreen, AppLocker or WDAC refusal is an **IT request** with those paths and hashes.

The machine rows reach the VM through an SSH host alias each, so the `--via` line holds no
path from your profile (a Windows user name with a space would split it). The block appends
the two aliases to your `.ssh\config` once, then adds the rows. It needs the two `mfr_hc_*`
keys of block 14; the rows are those of [Windows viewer](../agents-vm/setup-and-viewer.md#windows-viewer).

```powershell
. {
    $ErrorActionPreference = 'Stop'
    if (-not (Test-Path -LiteralPath $Hc -PathType Leaf)) { throw 'STOP: no herdr-core.exe under $HerdrDir; run the block above first.' }
    $cfg = Join-Path $env:USERPROFILE '.ssh\config'
    $text = if (Test-Path -LiteralPath $cfg) { [IO.File]::ReadAllText($cfg) } else { '' }
    foreach ($row in 'workers', 'ctl') {
        $alias = "mfr-agents-$row"
        if ($text -match "(?m)^Host $alias\s*$") {
            if ($text -notmatch "(?m)^Host $alias\s*\r?\n\s+HostName $([regex]::Escape($Vm))\s*$") { throw "STOP: $cfg has a Host $alias entry for another address. Set its HostName to $Vm, then run this block again." }
            continue
        }
        $entry = (@('', "Host $alias", "    HostName $Vm", '    User agents', "    IdentityFile ~/.ssh/mfr_hc_$row", '    IdentitiesOnly yes', '    BatchMode yes', '') -join [Environment]::NewLine)
        [IO.File]::AppendAllText($cfg, $entry)
        $text += $entry
    }
    & $Hc machine add --name agents-workers --via 'C:\Windows\System32\OpenSSH\ssh.exe -T mfr-agents-workers'
    if ($LASTEXITCODE -ne 0) { throw 'STOP: hc refused the agents-workers row; its message names why (a row of that name may exist already).' }
    & $Hc machine add --name agents-ctl --via 'C:\Windows\System32\OpenSSH\ssh.exe -T mfr-agents-ctl'
    if ($LASTEXITCODE -ne 0) { throw 'STOP: hc refused the agents-ctl row; its message names why (a row of that name may exist already).' }
    'Rows added: agents-workers, agents-ctl'
}
```

Expected: `Rows added: agents-workers, agents-ctl`. Then start herdr-app from
`$HerdrDir\herdr-app\herdr-app.exe`. Never click "Update" on these rows: with hc 0.1.22 it
fails at its first step ([Windows viewer](../agents-vm/setup-and-viewer.md#windows-viewer)),
and the gap has no release server for herdr-app to update itself or its core from. Not yet
run with herdr-app at a site, including whether the app finds this core offline
([known gaps](../agents-vm/setup-and-viewer.md#known-gaps)).

<a id="after-a-reboot"></a>
## After a reboot

The containers do not start by themselves. As root:

```sh
( set -eu
  [ "$(id -u)" = 0 ] || stop "run this as root."
  systemctl is-active -q mfr-agents-fence.service || stop "mfr-agents-fence.service did not load the fence at boot ('systemctl status mfr-agents-fence' names why); run block 8, then this block again."
  nft list table inet mfr_agents >/dev/null || stop "table inet mfr_agents is not loaded: run block 8 again."
  uid=$(id -u agents)
  [ -f "/etc/systemd/system/user-$uid.slice.d/50-mfr-agents-egress.conf" ] || stop "the fence's systemd drop-in is missing: run block 8 again."
  echo "After the reboot: both fence layers are in place"
)
```

Expected: `After the reboot: both fence layers are in place`. Then, in the agents shell,
blocks 9 (the fenced proof) and 13 (start).

## Afterwards

- Recreate or restart the containers (a new kit image, a rotated secret, a changed
  `site.env`): [run the agents](../agents-vm/controller.md#run-the-agents-as-agents).
- Rotate a credential: [accounts and credentials](../agents-vm/setup-and-viewer.md#accounts).
- A changed address: blocks 7 and 8, then blocks 9 to 13.
- A new kit: blocks 1 to 6 and 13; block 20 again for its herdr files.
- Finished workers and disk: [retention and disk](../agents-vm/workers.md#retention-and-disk).
- The advisor's model stage and its gate record: [advisor](../agents-vm/advisor.md#advisor).
