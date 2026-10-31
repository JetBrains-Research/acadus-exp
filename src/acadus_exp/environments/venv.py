"""The `venv` environment: the interpreter of an existing virtual environment.

`path` is the environment's folder (relative paths resolve against the code directory). The
producer runs with `<path>/bin/python`; `VIRTUAL_ENV` is set and `<path>/bin` leads `PATH`, so a
`command` producer finds the environment's tools. A missing environment is an error.

Identity: `python=<version>` and `lock=<hash>`. The hash is of `pip freeze` (or `uv pip freeze`
for a virtual environment without pip). When neither runs, the hash of the `requirements` file
stands in, and without one there is no `lock=` part.
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from typing import ClassVar

from ..interfaces import API_VERSION, AcadusExpPluginError, Command, HostError, HostPath, WrappedCommand
from . import code_path, file_hash_on_host, freeze_hash, python_version


class VenvEnvironment:
    kind: ClassVar[str] = "venv"
    api_version: ClassVar[int] = API_VERSION

    def __init__(self, spec, host):
        self.spec = spec
        self.host = host
        self.code_dir: str | None = None

    @property
    def path(self) -> str:
        return code_path(self.code_dir, self.spec.options["path"], self.host)

    def project_python(self) -> str:
        py = f"{self.path}/bin/python"
        return HostPath(py) if isinstance(self.path, HostPath) else py

    def _require(self) -> str:
        py = self.project_python()
        if not self.host.exists(py):
            raise AcadusExpPluginError(f"the virtual environment {self.path} does not exist (no {py}); create it with `python3 -m venv {self.spec.options['path']}` or `uv venv {self.spec.options['path']}`")
        return py

    def wrap(self, command: Command, *, run_dir: str) -> WrappedCommand:
        self._require()
        if self.host.kind != "local":
            # The remote PATH is not known here, so the shell that starts the command extends it.
            from ..hosts.ssh import quote_path
            q = quote_path(self.path)
            return WrappedCommand(tuple(command.argv), prelude=(f"export VIRTUAL_ENV={q}", f'export PATH={q}"/bin:$PATH"'))
        base = os.environ.get("PATH", "")
        env = {"VIRTUAL_ENV": self.path, "PATH": f"{self.path}/bin{os.pathsep}{base}" if base else f"{self.path}/bin"}
        return WrappedCommand(tuple(command.argv), env=env)

    def identity(self) -> Mapping[str, str | None]:
        py = self._require()
        version, problem = python_version(self.host, [py], cwd=self.code_dir)
        out: dict[str, str | None] = {"interpreter_version": version, "lockfile_hash": None, "lock_source": None, "interpreter_path": py}
        if version is None:
            out["problem"] = f"the interpreter of {self.path} does not run ({problem})"
            return out
        for source, argv in (("pip freeze", [py, "-m", "pip", "freeze", "--disable-pip-version-check"]),
                             ("uv pip freeze", ["uv", "pip", "freeze", "--python", py])):
            try:
                res = self.host.run(argv, cwd=self.code_dir, timeout=120)
            except HostError:
                continue
            if res.returncode == 0:
                out["lockfile_hash"], out["lock_source"] = freeze_hash(res.stdout), source
                return out
        req = self.spec.options.get("requirements")
        if req:
            h = file_hash_on_host(self.host, code_path(self.code_dir, req, self.host))
            if h:
                out["lockfile_hash"], out["lock_source"] = h, f"requirements file {req}"
        return out

    def check(self) -> list[dict]:
        py = self.project_python()
        if not self.host.exists(py):
            return [{"check": "environment", "status": "failed", "message": f"the virtual environment {self.path} does not exist (no {py})"}]
        version, problem = python_version(self.host, [py], cwd=self.code_dir)
        if version is None:
            return [{"check": "environment", "status": "failed", "message": f"{py} does not run: {problem}"}]
        out = [{"check": "environment", "status": "ok", "message": f"{self.path} is a virtual environment with Python {version}"}]
        req = self.spec.options.get("requirements")
        if req and not self.host.exists(code_path(self.code_dir, req, self.host)):
            out.append({"check": "requirements", "status": "warning", "message": f"the requirements file {req} does not exist"})
        return out
