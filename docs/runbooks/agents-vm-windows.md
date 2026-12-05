# Agents VM: setup from the Windows desktop

The first site run of the [agents VM](../agents-vm.md), in order: from the operator's
Windows machine (Windows PowerShell 5.1 and the Windows OpenSSH client, no WSL) to the
fenced VM running the agents, a first worker round, and the viewer. This runbook is the
order and the exact commands; each rule stays in the owner section it links to.

Status: written from the code and the owner docs; not yet run at a site
([known gaps](../agents-vm/setup-and-viewer.md#known-gaps)). Record the site run in the
private install record.

You need:

- the kit directory `mfr-devkit-<key>\`, verified on Windows by
  [the dev kit runbook, step 1](devkit-windows.md#1-verify-the-kit-before-reading-further),
  and the anchor you carried;
- a copy of `scripts/devkit/` from the release commit, on the Windows machine as a directory
  named `devkit`. The kit does not carry it; the release commit is the release bundle's
  `repo.bundle` HEAD and the gap GitLab fork's import of that release
  ([ADR-0009](../adr/0009-gap-fork.md)). Block 4 prints the kit's `commit:` line (the commit
  the kit was packed from) as a cross-check. It becomes
  `/opt/mfr-agents/scripts/devkit`, owned by root and read-only to `agents`, so no agent can
  change what the viewer keys run ([Windows viewer](../agents-vm/setup-and-viewer.md#windows-viewer));
- the VM: systemd, cgroups v2, rootless Podman, nftables and `python3`; an admin account with
  sudo that you reach by SSH from Windows; and a way to open a login session as `agents` once
  that account exists (the site's choice: rootless Podman needs the session's
  `XDG_RUNTIME_DIR`, which `su` and `sudo -u` do not set);
- the two credential files of `agents`, `dev-litellm.key` (the dev LiteLLM key) and
  `git-credentials` (the GitLab credential-store line), put in one directory on the VM by the
  site's secret route, readable by `agents` only
  ([accounts and credentials](../agents-vm/setup-and-viewer.md#accounts));
- the site values for `site.env` ([site inputs](../agents-vm/setup-and-viewer.md#site-inputs)),
  a subordinate id range of at least 65536 ids that no other account uses, and the Windows
  machine's address (it goes in `MFR_VM_SSH_CLIENTS`);
- optional, for herdr-app's machine rows: a Windows `hc.exe` (herdr-core 0.1.20 or later,
  equal to the kit's pinned hc). The kit does not carry it.

How to paste. Windows blocks go whole into **Windows PowerShell 5.1**; each stops at the
first failure with a `STOP:` line that names the fix. VM blocks are POSIX shell, pasted whole
into the named account's shell; each runs in a subshell `( ... )` and stops with a `STOP:`
line, leaving your login open. Before you paste an admin block, run `sudo -v` on its own
line: a password prompt would swallow the pasted lines after it. Every block is safe to run
again unless its section says otherwise. A failed command's own message comes before the
`STOP:` line; `agents_vm.py` refusals start with `agents-vm:`.

## 1. Verify the kit (Windows operator)

Run [step 1 of the dev kit runbook](devkit-windows.md#1-verify-the-kit-before-reading-further)
with the published anchor bootstrap. Continue only on its `PASS:` line.

## Values

**Windows.** Edit the right-hand sides, then paste:

```powershell
$Kit        = 'D:\transfer\mfr-devkit-<key>'   # the directory step 1 verified
$Vm         = '<vm address>'                    # the VM's SSH address
$VmAdmin    = '<admin account on the VM>'
$Stage      = '/srv/mfr-kit'                    # the same as STAGE below
$ScriptsDir = 'D:\transfer\mfr-agents\devkit'   # scripts/devkit from the release commit
$Hc         = ''                                # optional: your Windows hc.exe
$env:NoDefaultCurrentDirectoryInExePath = '1'
$Ssh        = 'C:\Windows\System32\OpenSSH\ssh.exe'
$Scp        = 'C:\Windows\System32\OpenSSH\scp.exe'
$SshKeygen  = 'C:\Windows\System32\OpenSSH\ssh-keygen.exe'
foreach ($p in $Ssh, $Scp, $SshKeygen) { if (-not (Test-Path -LiteralPath $p -PathType Leaf)) { throw "STOP: $p is missing. Add the Windows OpenSSH client (Settings, Optional features), then paste this block again." } }
```

**VM.** Paste into the admin's shell, and again into the `agents` session when you open it:

```sh
KIT_NAME=mfr-devkit-<key>             # the kit directory's name
ANCHOR=<the 16 hex you carried>
STAGE=/srv/mfr-kit                    # transfer staging: outside MFR_VM_WORK and MFR_VM_SIDE
AVM=/opt/mfr-agents/scripts/devkit/agents_vm.py
SITE_ENV=/etc/mfr-agents/site.env
SUBID_RANGE=<START-END>               # admin: 65536 or more ids no other account uses
SECRETS_IN=<directory>                # agents: where the two credential files were put
PRIVATE=/home/agents/install-record   # agents: proof records, outside MFR_VM_WORK and MFR_VM_SIDE
REPO=<repository directory name>      # the workers' clone, /work/<name>
GIT_NAME='<commit author name>'       # agents: the clone's git identity for worker commits
GIT_EMAIL=<commit author email>
stop() { printf 'STOP: %s\n' "$*" >&2; exit 1; }
```

## 2. Prepare the staging directory (VM admin)

```sh
( set -eu
  sudo install -d -o "$(id -un)" -m 0755 "$STAGE" "$STAGE/$KIT_NAME" || stop "cannot create $STAGE; choose another STAGE (in both values blocks)."
  sudo rm -rf -- "${STAGE:?}/devkit"
  echo "Staging ready: $STAGE/$KIT_NAME"
)
```

Expected: `Staging ready: /srv/mfr-kit/mfr-devkit-<key>`.

## 3. Transfer the image and the scripts (Windows operator)

Copies the kit's `image\`, `MANIFEST.txt` and `SHA256SUMS` and your `devkit` copy to the VM
(several GB). Relative paths keep scp from reading `D:` as a host name.

```powershell
. {
    $ErrorActionPreference = 'Stop'
    $name = Split-Path -Leaf $Kit
    if ($name -notmatch '^mfr-devkit-[0-9a-f]{64}$') { throw 'STOP: $Kit must name the kit directory itself, mfr-devkit-<key>, with no trailing backslash.' }
    if ((Split-Path -Leaf $ScriptsDir) -ne 'devkit' -or -not (Test-Path -LiteralPath (Join-Path $ScriptsDir 'agents_vm.py') -PathType Leaf)) { throw 'STOP: $ScriptsDir must be the devkit directory of scripts\ from the release commit, holding agents_vm.py.' }
    Push-Location -LiteralPath $Kit
    try {
        & $Scp -r image MANIFEST.txt SHA256SUMS "${VmAdmin}@${Vm}:$Stage/$name/"
        if ($LASTEXITCODE -ne 0) { throw 'STOP: scp of the kit files failed. Run block 2 on the VM, check the SSH login, then run this block again.' }
    } finally { Pop-Location }
    Push-Location -LiteralPath (Split-Path -Parent $ScriptsDir)
    try {
        & $Scp -r devkit "${VmAdmin}@${Vm}:$Stage/"
        if ($LASTEXITCODE -ne 0) { throw 'STOP: scp of the scripts failed. Run block 2 on the VM again, then this block.' }
    } finally { Pop-Location }
    "Copied image, MANIFEST.txt, SHA256SUMS and devkit to ${Vm}:$Stage"
}
```

Expected: scp's progress, then `Copied image, MANIFEST.txt, SHA256SUMS and devkit to <vm>:/srv/mfr-kit`.

## 4. Check the transfer and install the scripts (VM admin)

Checks the staged `SHA256SUMS` against the anchor, and the staged image files and MANIFEST
against it; then installs `/opt/mfr-agents/scripts/devkit` owned by root and writable by no
one else.

```sh
( set -eu
  cd "$STAGE/$KIT_NAME" || stop "nothing staged; run blocks 2 and 3."
  anchor=$(printf '%s' "$ANCHOR" | tr 'A-F' 'a-f')
  [ "$(sha256sum SHA256SUMS | cut -c1-16)" = "$anchor" ] || stop "SHA256SUMS is not the kit you verified; run block 3 again, and report it if this repeats."
  [ "$(awk '$2 == "MANIFEST.txt" || $2 ~ /^image\//' SHA256SUMS | wc -l)" -ge 2 ] || stop "SHA256SUMS lists no image files; this is not a dev kit."
  awk '$2 == "MANIFEST.txt" || $2 ~ /^image\//' SHA256SUMS | sha256sum -c --quiet --strict - || stop "a staged file differs from the kit; run block 3 again."
  for f in agents_vm.py _agents_vm/fence.py agents-vm.env.example; do
    [ -f "$STAGE/devkit/$f" ] || stop "$STAGE/devkit lacks $f; copy scripts/devkit whole from the release commit and run block 3 again."
  done
  sudo install -d -o root -g root -m 0755 /opt/mfr-agents /opt/mfr-agents/scripts
  sudo rm -rf -- /opt/mfr-agents/scripts/devkit
  sudo cp -R "$STAGE/devkit" /opt/mfr-agents/scripts/devkit
  sudo chown -R root:root /opt/mfr-agents
  sudo chmod -R u+rwX,go+rX,go-w /opt/mfr-agents
  [ -z "$(sudo find /opt/mfr-agents \( ! -user root -o -perm /022 \) -print -quit)" ] || stop "/opt/mfr-agents is not root-owned and closed to writes; fix its owner and modes."
  grep -E '^(commit|key|image_digest): ' MANIFEST.txt
  echo "Scripts installed: $AVM (the copy must be from the commit above)"
)
```

Expected: the `commit:`, `key:` and `image_digest:` lines, then `Scripts installed: ...`. Keep
the `key:` and `image_digest:` lines for block 5.

## 5. The agents account, site file and preflight (VM admin)

What each piece is for: [accounts and credentials](../agents-vm/setup-and-viewer.md#accounts),
[site inputs](../agents-vm/setup-and-viewer.md#site-inputs) and
[standing decisions](../agents-vm/workers.md#standing-decisions). The first run stops at the
site file: fill it in with `sudoedit /etc/mfr-agents/site.env`, then run the block again. Set
`MFR_VM_KIT_IMAGE=localhost/qdrant-pdf-rag-devkit:<key>` and `MFR_VM_KIT_DIGEST=<image_digest>`
from block 4's lines (the kit's `image_digest` is the release's
`scripts/tools/devkit-pin.txt` digest), and put the Windows machine's address in
`MFR_VM_SSH_CLIENTS`: the fence's systemd layer filters both directions, so without it your
SSH sessions as `agents` are cut. The standing-decisions file starts empty; edit it in place,
never by rename. The advisor's gate record is optional and stays out of this run
([advisor](../agents-vm/advisor.md#advisor)).

```sh
( set -eu
  id agents >/dev/null 2>&1 || sudo useradd --create-home agents || stop "useradd failed; create the agents account by the site's process."
  case " $(id -nG agents) " in *" wheel "*|*" sudo "*|*" docker "*) stop "agents is in wheel, sudo or docker; remove it from that group.";; esac
  for f in subuid subgid; do
    grep -q '^agents:' "/etc/$f" || sudo usermod "--add-${f}s" "$SUBID_RANGE" agents || stop "usermod refused $SUBID_RANGE; give a free START-END range."
  done
  d=/etc/systemd/system/user@.service.d/mfr-agents-delegate.conf
  if [ ! -f "$d" ]; then
    sudo mkdir -p "${d%/*}"
    printf '[Service]\nDelegate=cpu memory pids\n' | sudo tee "$d" >/dev/null
    sudo systemctl daemon-reload
  fi
  sudo loginctl enable-linger agents || stop "loginctl enable-linger agents failed."
  sudo install -d -o root -g agents -m 0750 /etc/mfr-agents
  sudo test -f "$SITE_ENV" || sudo install -o root -g agents -m 0640 /opt/mfr-agents/scripts/devkit/agents-vm.env.example "$SITE_ENV"
  sudo test -f /etc/mfr-agents/standing-decisions.md || sudo install -o root -g agents -m 0640 /dev/null /etc/mfr-agents/standing-decisions.md
  ! sudo grep -v '^[[:space:]]*#' "$SITE_ENV" | grep -q '<' || stop "fill in $SITE_ENV (sudoedit), every key, then run this block again."
  sudo python3 -I "$AVM" preflight || stop "the agents-vm line above names what is missing and its fix; fix it, then run this block again."
)
```

Expected last line: `preflight: subuid/subgid, cgroups v2, delegation of cpu memory pids and linger are in place`.

## 6. Credentials and the kit image (`agents`)

Open the login session as `agents` and paste the VM values block. Then:

```sh
( set -eu
  [ "$(id -un)" = agents ] || stop "run this as agents."
  [ "${XDG_RUNTIME_DIR:-}" = "/run/user/$(id -u)" ] && [ -d "$XDG_RUNTIME_DIR" ] || stop "this shell has no user session (XDG_RUNTIME_DIR); log in as agents the site's way, not with su or sudo -u."
  podman info >/dev/null 2>&1 || stop "rootless podman does not run; run block 5 again and fix what preflight names."
  for pair in mfr-dev-litellm:dev-litellm.key mfr-gitlab-credentials:git-credentials; do
    name=${pair%%:*}; src="$SECRETS_IN/${pair#*:}"
    podman secret exists "$name" && continue
    [ -f "$src" ] || stop "no $src; put the credential file there (site route), or set SECRETS_IN."
    podman secret create "$name" "$src" >/dev/null || stop "podman secret create $name failed."
  done
  m="$STAGE/$KIT_NAME/MANIFEST.txt"
  key=$(sed -n 's/^key: //p' "$m"); digest=$(sed -n 's/^image_digest: //p' "$m")
  [ -n "$key" ] && [ -n "$digest" ] || stop "cannot read $m; run blocks 3 and 4."
  id=$(podman pull -q "oci:$STAGE/$KIT_NAME/image") || stop "podman could not read the staged image; run blocks 3 and 4 again."
  podman tag "$id" "localhost/qdrant-pdf-rag-devkit:$key"
  got=$(podman image inspect --format '{{.Digest}}' "localhost/qdrant-pdf-rag-devkit:$key")
  [ "$got" = "$digest" ] || stop "the loaded image is $got, not the kit's $digest; do not start, report it."
  grep -qx "MFR_VM_KIT_IMAGE=localhost/qdrant-pdf-rag-devkit:$key" "$SITE_ENV" && grep -qx "MFR_VM_KIT_DIGEST=$digest" "$SITE_ENV" || stop "site.env must name this image and digest (admin: block 5)."
  echo "Loaded localhost/qdrant-pdf-rag-devkit:$key = $digest"
)
```

Expected last line: `Loaded localhost/qdrant-pdf-rag-devkit:<key> = sha256:<hex>`. Then delete the
two credential files from `SECRETS_IN`: the Podman secrets hold them now. Owner:
[load the kit image](../agents-vm/setup-and-viewer.md#load-the-kit-image).

## 7. Render the fence and review it (VM admin)

```sh
( set -eu
  sudo python3 -I "$AVM" render-fence --out /root/mfr-fence || stop "the agents-vm line above names the site.env key to fix."
  sudo find /root/mfr-fence -type f -exec cat {} +
)
```

Expected: `render-fence: wrote /root/mfr-fence/mfr-agents.nft` and
`render-fence: wrote /root/mfr-fence/user-<uid>.slice.d/50-mfr-agents-egress.conf`, then both
files. Check the addresses against the site values; what the two layers do is in
[egress fence](../agents-vm/setup-and-viewer.md#egress-fence-as-the-admin).

## 8. Install the fence (VM admin)

```sh
( set -eu
  sudo python3 -I "$AVM" install-fence || stop "the agents-vm line above names the fix; when nft refused the table nothing was changed."
)
```

Expected: `install-fence: loaded the fence`. It writes `/etc/nftables/mfr-agents.nft`; to keep
the table across a reboot, include that file from the distribution's nftables service
configuration. That is a site admin decision; `agents_vm.py` does not do it.

## 9. Proof, fenced (`agents`)

```sh
( set -eu
  install -d -m 0700 "$PRIVATE"
  python3 -I "$AVM" proof --output "$PRIVATE/proof-fenced.json" || stop "the FAIL lines above name each control; fix the site value or the fence (blocks 5, 7, 8), then run this block again."
)
```

Expected: one `proof: <place> <label> <state>` line per control, then
`proof: host PASS (fenced)`, `proof: container PASS (fenced)` and
`proof: controller PASS (fenced)`. The allowed labels (`gitlab1:443`, `litellm1:443`,
`dns:resolve`, and `container:loopback` in the two containers) say `connected`; every
`blocked:<label>` says `failed:<error>`. The JSON holds addresses: it belongs in the private
install record. Owner: [egress proof](../agents-vm/setup-and-viewer.md#egress-proof-as-agents).

## 10. Remove the fence for the negative control (VM admin)

On a later re-proof, with the containers running, first stop all of them as `agents`:
`podman stop -i mfr-gitlab-broker mfr-advisor-llm mfr-advisor mfr-agents mfr-controller`.

```sh
( set -eu
  sudo python3 -I "$AVM" install-fence --remove || stop "the agents-vm line above names the fix (a running agents container refuses it)."
)
```

Expected: `install-fence: removed the fence`. From here until block 12 the agents user is
unfenced: run blocks 11 and 12 at once.

## 11. Proof, fence off (`agents`)

```sh
( set -u
  python3 -I "$AVM" proof --fence-off --output "$PRIVATE/proof-open.json"; rc=$?
  echo "NOW: the admin runs block 12 (re-fence), whatever this printed."
  [ "$rc" -eq 0 ] || stop "a control did not connect with the fence off (its FAIL line names it); after block 12, give it a target that answers (site.env MFR_VM_BLOCKED) and repeat blocks 10 to 12."
)
```

Expected: `proof: host PASS (fence-off)`, `proof: container PASS (fence-off)` and
`proof: controller PASS (fence-off)`: every `blocked:<label>` now says `connected`.

## 12. Re-fence at once (VM admin)

Run this whatever block 11 printed.

```sh
( set -eu
  sudo python3 -I "$AVM" install-fence || stop "the fence is NOT in force: fix what the agents-vm line names and run this block again before anything else."
)
```

Expected: `install-fence: loaded the fence`.

## 13. Start the agents and first checks (`agents`)

Running it again recreates the containers
([run the agents](../agents-vm/controller.md#run-the-agents-as-agents)), which ends any running
worker. `start` refuses unless the fence is in force for `agents`.

```sh
( set -eu
  podman rm -f -i mfr-gitlab-broker mfr-advisor-llm mfr-advisor mfr-agents mfr-controller >/dev/null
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
`mfr-gitlab` answers GL020). What each container is:
[side containers](../agents-vm/controller.md#side-containers) and
[controller container](../agents-vm/controller.md#controller-container).

## 14. Viewer keys (Windows operator)

Makes three keys and prints their three `authorized_keys` lines: the view-only key
(`observe`) and one full-control key per herdr-app machine row (`connect workers`,
`connect ctl`). ssh-keygen asks for a passphrase. herdr-app's rows run ssh with
`BatchMode=yes`, so the two `mfr_hc_*` keys need an empty passphrase or the Windows ssh-agent;
that choice is the site's. Give the full-control keys only to the person who drives the agents
([what a connect key gives](../agents-vm/setup-and-viewer.md#windows-viewer)).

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
    foreach ($k in @($forced.Keys)) {
        $path = Join-Path $dir $k
        if (-not (Test-Path -LiteralPath "$path.pub" -PathType Leaf)) {
            & $SshKeygen -t ed25519 -C $k -f $path
            if ($LASTEXITCODE -ne 0) { throw "STOP: ssh-keygen could not write $path. Remove a half-written $path and run this block again." }
        }
        "$($forced[$k]) $((Get-Content -LiteralPath "$path.pub" -TotalCount 1).Trim())"
    }
}
```

Expected: three lines, each
`restrict,...command="/usr/bin/python3 -I /opt/mfr-agents/scripts/devkit/agents_vm.py ..." ssh-ed25519 AAAA... <key name>`.
Copy them for block 15.

## 15. Install the viewer keys (VM admin)

Replace the placeholder line with the three lines from block 14.

```sh
( set -eu
  home=$(getent passwd agents | cut -d: -f6); [ -n "$home" ] || stop "no agents account; run block 5."
  ak="$home/.ssh/authorized_keys"
  sudo install -d -o agents -g agents -m 0700 "$home/.ssh"
  sudo test -f "$ak" || sudo install -o agents -g agents -m 0600 /dev/null "$ak"
  while IFS= read -r line; do
    [ -n "$line" ] || continue
    case "$line" in 'restrict,'*'/opt/mfr-agents/scripts/devkit/agents_vm.py '*' ssh-ed25519 '*) ;;
      *) stop "not a line block 14 printed: paste its three lines in place of the placeholder.";; esac
    sudo grep -qxF -- "$line" "$ak" || printf '%s\n' "$line" | sudo tee -a "$ak" >/dev/null
  done <<'EOF'
<the three lines block 14 printed>
EOF
  echo "agents authorized_keys: $(sudo grep -c '^restrict,' "$ak") forced-command lines"
)
```

Expected: `agents authorized_keys: 3 forced-command lines` (more if other forced keys exist).

## 16. List the terminals (Windows operator)

```powershell
& $Ssh -t -o IdentitiesOnly=yes -i "$env:USERPROFILE\.ssh\mfr_view" "agents@$Vm"
```

Expected: `workers:` and hc's terminal list of the workers' core, then
`controller (attach as controller/<name>):` and the controller's. A connection cut at once
usually means the Windows address is missing from `MFR_VM_SSH_CLIENTS` (admin: fix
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
  podman exec mfr-agents git -C "/work/$REPO" config user.name "$GIT_NAME"
  podman exec mfr-agents git -C "/work/$REPO" config user.email "$GIT_EMAIL"
  printf '1\t%s\n' 'Read README.md and print its first heading. Change no file, commit nothing, push nothing.' |
    podman exec -i mfr-controller sh -c 'cat > /home/ctl/tasks-first.txt'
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

## 20. herdr-app machine rows (Windows operator, optional)

Needs `$Hc` and the two `mfr_hc_*` keys of block 14; the rows are those of
[Windows viewer](../agents-vm/setup-and-viewer.md#windows-viewer).

```powershell
. {
    $ErrorActionPreference = 'Stop'
    if (-not $Hc -or -not (Test-Path -LiteralPath $Hc -PathType Leaf)) { throw 'STOP: set $Hc in the Windows values to your hc.exe (herdr-core 0.1.20 or later).' }
    & $Hc machine add --name agents-workers --via "C:\Windows\System32\OpenSSH\ssh.exe -T -o BatchMode=yes -i $env:USERPROFILE\.ssh\mfr_hc_workers agents@$Vm"
    if ($LASTEXITCODE -ne 0) { throw 'STOP: hc refused the agents-workers row; its message names why (a row of that name may exist already).' }
    & $Hc machine add --name agents-ctl --via "C:\Windows\System32\OpenSSH\ssh.exe -T -o BatchMode=yes -i $env:USERPROFILE\.ssh\mfr_hc_ctl agents@$Vm"
    if ($LASTEXITCODE -ne 0) { throw 'STOP: hc refused the agents-ctl row; its message names why (a row of that name may exist already).' }
    'Rows added: agents-workers, agents-ctl'
}
```

Expected: `Rows added: agents-workers, agents-ctl`. Not run with herdr-app at a site
([known gaps](../agents-vm/setup-and-viewer.md#known-gaps)).

## Afterwards

- Recreate or restart the containers (a new kit image, a rotated secret, a changed
  `site.env`): [run the agents](../agents-vm/controller.md#run-the-agents-as-agents).
- Rotate a credential: [accounts and credentials](../agents-vm/setup-and-viewer.md#accounts).
- A changed address: blocks 7 and 8, then blocks 9 to 13.
- Finished workers and disk: [retention and disk](../agents-vm/workers.md#retention-and-disk).
- The advisor's model stage and its gate record: [advisor](../agents-vm/advisor.md#advisor).
