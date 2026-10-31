"""The `docker` environment: `docker run --rm`, see `container.py` for what the line holds.

Settings: `image` (required), `mounts`, `gpus`, `extra_args`, `pull` (`missing`, `always`, `never`),
`user` (`true` maps the invoking user, the default; `false` adds no mapping; `"UID:GID"` sets one).
GPUs use `--gpus` and need the NVIDIA Container Toolkit.
"""
from __future__ import annotations

from typing import ClassVar

from ..interfaces import HostError
from .container import ContainerEnvironment


class DockerEnvironment(ContainerEnvironment):
    kind: ClassVar[str] = "docker"
    tool: ClassVar[str] = "docker"

    def _daemon_check(self) -> list[dict]:
        try:
            res = self._run("info", "--format", "{{.ServerVersion}}", timeout=60)
        except HostError as e:
            return [{"check": "daemon", "status": "failed", "message": f"cannot ask docker: {e}"}]
        if res.returncode != 0 or not res.stdout.strip():
            tail = (res.stderr or res.stdout).strip().splitlines()
            return [{"check": "daemon", "status": "failed", "message": f"the docker daemon is not reachable: {tail[-1] if tail else 'exit ' + str(res.returncode)}"}]
        return [{"check": "daemon", "status": "ok", "message": f"docker daemon {res.stdout.strip()} is reachable"}]
