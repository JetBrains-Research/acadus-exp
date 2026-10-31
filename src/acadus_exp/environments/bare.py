"""The `bare` environment: the configured interpreter, or `python3`, with nothing around it."""
from __future__ import annotations

import shutil
from collections.abc import Mapping
from typing import ClassVar

from ..interfaces import API_VERSION, Command, HostPath, WrappedCommand
from . import python_version


class BareEnvironment:
    kind: ClassVar[str] = "bare"
    api_version: ClassVar[int] = API_VERSION

    def __init__(self, spec, host):
        self.spec = spec
        self.host = host
        self.code_dir: str | None = None

    @property
    def interpreter(self) -> str:
        value = self.spec.options.get("interpreter") or "python3"
        return HostPath(value) if self.host.kind != "local" and value.startswith(("~", "$")) else value

    def project_python(self) -> str:
        return self.interpreter

    def wrap(self, command: Command, *, run_dir: str) -> WrappedCommand:
        return WrappedCommand(tuple(command.argv))

    def identity(self) -> Mapping[str, str | None]:
        version, problem = python_version(self.host, [self.interpreter], cwd=self.code_dir)
        out: dict[str, str | None] = {"interpreter_version": version, "lockfile_hash": None, "lock_source": None}
        if version is None:
            out["problem"] = f"interpreter '{self.interpreter}' does not run ({problem})"
        else:
            out["interpreter_path"] = self.interpreter if "/" in self.interpreter else (shutil.which(self.interpreter) if self.host.kind == "local" else self.interpreter)
        return out

    def check(self) -> list[dict]:
        version, problem = python_version(self.host, [self.interpreter], cwd=self.code_dir)
        if version is None:
            return [{"check": "interpreter", "status": "failed", "message": f"'{self.interpreter}' does not run: {problem}"}]
        return [{"check": "interpreter", "status": "ok", "message": f"'{self.interpreter}' is Python {version}"}]
