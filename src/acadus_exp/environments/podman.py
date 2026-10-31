"""The `podman` environment: `podman run --rm`, see `container.py` for what the line holds.

Settings are those of `docker`. A rootless podman maps the invoking user to the container's root, so
files written to the mounted folders belong to that user and no `--user` is added by default. GPUs
use CDI: `--device nvidia.com/gpu=all`, which needs the CDI specification generated with
`nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml`.
"""
from __future__ import annotations

from typing import ClassVar

from ..interfaces import HostError
from .container import ContainerEnvironment


class PodmanEnvironment(ContainerEnvironment):
    kind: ClassVar[str] = "podman"
    tool: ClassVar[str] = "podman"

    def _daemon_check(self) -> list[dict]:
        try:
            res = self._run("info", "--format", "{{.Host.Security.Rootless}}", timeout=60)
        except HostError as e:
            return [{"check": "daemon", "status": "failed", "message": f"cannot ask podman: {e}"}]
        if res.returncode != 0:
            tail = (res.stderr or res.stdout).strip().splitlines()
            return [{"check": "daemon", "status": "failed", "message": f"podman does not work for this user: {tail[-1] if tail else 'exit ' + str(res.returncode)}"}]
        mode = "rootless" if res.stdout.strip() == "true" else "rootful"
        return [{"check": "daemon", "status": "ok", "message": f"podman works ({mode}, no daemon needed)"}]
