"""The packaging job's registry logins: only the GHCR one remains.

No pinned image comes from registry.redhat.io since the console sidecar was
retired (ADR-0018), so the job neither needs nor reads Red Hat credentials.
"""

import re

from tests.helpers_airgap import REPO


def test_the_package_job_needs_no_red_hat_registry_login():
    workflow = (REPO / ".github/workflows/e2e.yml").read_text()
    job = workflow.split("\n  airgap-package:\n", 1)[1]
    job = re.split(r"\n  [a-z][\w-]*:\n", job, maxsplit=1)[0]
    assert "skopeo login ghcr.io" in job
    assert "registry.redhat.io" not in job and "REDHAT_REGISTRY" not in workflow
    pinned = [line.split()[0] for line in (REPO / "images.txt").read_text().splitlines()
              if line.strip() and not line.startswith("#")]
    assert pinned and not [ref for ref in pinned if ref.startswith("registry.redhat.io/")]
