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
such namespaces, so run it after a fence change; a skip is not a pass). The managed
policies and the shell permission profile run on the pinned OpenCode binary with
`tests/opencode_policy_contracts.py` and `tests/opencode_shell_permission_contracts.py`
(host-run the same way: a user+net namespace and bwrap, a stub model, egress sinks;
`tests/helpers_opencode_sandbox.py` is the reusable sandbox). The systemd
layer needs real privilege and was not run. The standing-decisions mount runs under
real rootless Podman in `tests/agents_vm_decisions_contracts.py` (host-run, like the
fence check). The GitLab broker runs across two kit containers in
`tests/devkit_gitlab_broker_contracts.py` (host-run, Docker; a skip is not a pass), and under
8 to 64 concurrent clients and injected GitLab faults in `tests/devkit_broker_load_contracts.py` (host-run).
The follower plugin, the launch line and hc's view of a worker run on the
pinned binaries in the same sandbox with `tests/opencode_follower_contracts.py`. The advisor runs
on a real worker's ledger and under the pinned hc in `tests/opencode_advisor_contracts.py`, and
against the 2026-12-03 calibration set in `tests/advisor_calibration_replay.py` (both host-run).
Source of authority: this file and the dev kit of [ADR-0009 §8](adr/0009-gap-fork.md#8-dev-workspace-image-and-dev-kit-d3).
Decision owners: `images/devkit/agents/` (pins, licences, config, plugins, build verifier),
`images/devkit/bin/mfr-opencode`, `mfr-agent-workers`, `mfr-gitlab` and
`mfr-gitlab-broker`, `mfr-advisor`, `mfr-advisor-llm` and `mfr-notes`, `scripts/devkit/agents_vm.py` (fence, proof, containers, viewer), and
this file and `docs/agents-vm/`.


## Components

| Component | Covers |
|---|---|
| [Kit image and required settings](agents-vm/kit-and-settings.md) | Image contents, search tools, worker habits, offline OpenCode required settings, the tools a worker is offered |
| [Site setup, egress fence, proof, and viewer](agents-vm/setup-and-viewer.md) | Accounts and credentials, site inputs, image loading, nftables egress fence, proof, Windows viewer, kit identity, known gaps |
| [Running the agents and controller isolation](agents-vm/controller.md) | Container boundary, side containers, controller container, controller plugins, profile, and isolation |
| [Workers](agents-vm/workers.md) | Worker time limit, paced starts, overlaps, retention and disk, task briefs, red-before, standing decisions, follower plugin, test runs |
| [Advisor](agents-vm/advisor.md) | Mechanical checks, model review stage and relay, `mfr-notes`, controller relay |
| [GitLab broker](agents-vm/gitlab-broker.md) | Token-holding sidecar container, push/MR/API allow-list, concurrency |
| [Site run from the Windows desktop](runbooks/agents-vm-windows.md) | The ordered first site run: transfer, account, fence, both proofs, start, a worker round, viewer |

## Section index

Existing client error messages and tool comments cite `docs/agents-vm.md#<anchor>`; each anchor below resolves here and links to its component section.

- <a id="search-tools"></a>[Search tools](agents-vm/kit-and-settings.md#search-tools)
- <a id="worker-habits"></a>[Worker habits](agents-vm/kit-and-settings.md#worker-habits)
- <a id="required-settings"></a>[Required settings](agents-vm/kit-and-settings.md#required-settings)
- <a id="worker-tools"></a>[Worker tools](agents-vm/kit-and-settings.md#worker-tools)
- <a id="accounts"></a>[Accounts and credentials](agents-vm/setup-and-viewer.md#accounts)
- <a id="site-inputs"></a>[Site inputs](agents-vm/setup-and-viewer.md#site-inputs)
- <a id="load-the-kit-image"></a>[Load the kit image](agents-vm/setup-and-viewer.md#load-the-kit-image)
- <a id="egress-fence-as-the-admin"></a>[Egress fence (as the admin)](agents-vm/setup-and-viewer.md#egress-fence-as-the-admin)
- <a id="run-the-agents-as-agents"></a>[Run the agents (as `agents`)](agents-vm/controller.md#run-the-agents-as-agents)
- <a id="container-boundary"></a>[Container boundary](agents-vm/controller.md#container-boundary)
- <a id="side-containers"></a>[Side containers](agents-vm/controller.md#side-containers)
- <a id="controller-container"></a>[Controller container](agents-vm/controller.md#controller-container)
- <a id="controller-plugins"></a>[Controller plugins](agents-vm/controller.md#controller-plugins)
- <a id="controller-profile"></a>[Controller profile](agents-vm/controller.md#controller-profile)
- <a id="controller-isolation"></a>[Controller isolation](agents-vm/controller.md#controller-isolation)
- <a id="worker-time-limit"></a>[Worker time limit](agents-vm/workers.md#worker-time-limit)
- <a id="paced-starts"></a>[Paced starts](agents-vm/workers.md#paced-starts)
- <a id="overlaps"></a>[Overlaps](agents-vm/workers.md#overlaps)
- <a id="retention-and-disk"></a>[Retention and disk](agents-vm/workers.md#retention-and-disk)
- <a id="task-briefs"></a>[Task briefs](agents-vm/workers.md#task-briefs)
- <a id="red-before"></a>[Red-before](agents-vm/workers.md#red-before)
- <a id="standing-decisions"></a>[Standing decisions](agents-vm/workers.md#standing-decisions)
- <a id="follower-plugin"></a>[Follower plugin](agents-vm/workers.md#follower-plugin)
- <a id="test-runs"></a>[Test runs](agents-vm/workers.md#test-runs)
- <a id="advisor"></a>[Advisor](agents-vm/advisor.md#advisor)
- <a id="gitlab-broker"></a>[GitLab broker](agents-vm/gitlab-broker.md#gitlab-broker)
- <a id="windows-viewer"></a>[Windows viewer](agents-vm/setup-and-viewer.md#windows-viewer)
- <a id="known-gaps"></a>[Known gaps](agents-vm/setup-and-viewer.md#known-gaps)
- <a id="site-run-runbook"></a>[Site run from the Windows desktop (runbook)](runbooks/agents-vm-windows.md)
