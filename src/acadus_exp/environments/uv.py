"""The `uv` environment: `uv run`, in the project that holds `pyproject.toml` and `uv.lock`.

Settings: `project` (a folder relative to the code directory, default the code directory), `python`
(a version for `--python`), and `frozen`.

With a `uv.lock`, the command runs as `uv run --frozen ...`: uv installs exactly what the lock says
and does not re-resolve, so the lock file's hash identifies the dependencies. `frozen: true` makes a
missing lock an error. Without a `uv.lock`, `identity()` prepares the environment with plain
`uv run`, which resolves the dependencies and writes a `uv.lock` into the project when there is a
`pyproject.toml`; the run that follows is then frozen to that new lock, and the identity holds its
hash. Without a `pyproject.toml` uv writes no lock and the identity has no `lock=` part. The new lock
is not reproducible (it reflects the day it was resolved), so `targets check` warns: commit a lock.

`exe` names the `uv` program on the host. Without it, `uv` on `PATH` is used; on a remote host, where a
non-login shell has a short `PATH`, `~/.local/bin/uv` and `~/.cargo/bin/uv` are tried next.

Identity: `python=<version that uv run uses>` and `lock=<hash of uv.lock>` when there is one after
that step. The version is read by running Python through the `uv run` line, which also installs the
environment.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import ClassVar

from ..interfaces import API_VERSION, AcadusExpPluginError, Command, HostError, HostPath, WrappedCommand
from . import code_path, file_hash_on_host, python_version


class UvEnvironment:
    kind: ClassVar[str] = "uv"
    api_version: ClassVar[int] = API_VERSION

    def __init__(self, spec, host):
        self.spec = spec
        self.host = host
        self.code_dir: str | None = None

    @property
    def project_dir(self) -> str:
        return code_path(self.code_dir, self.spec.options.get("project") or ".", self.host)

    @property
    def lock_path(self) -> str:
        return f"{self.project_dir}/uv.lock"

    def project_python(self) -> str:
        return "python"

    def uv_exe(self) -> str:
        """The `uv` program on the host: the `exe` setting, else `uv`, else (remote hosts) a usual install location."""
        cached = getattr(self, "_exe", None)
        if cached:
            return cached
        remote = self.host.kind != "local"
        exe = self.spec.options.get("exe")
        if exe:
            found = HostPath(exe) if remote else exe
        else:
            found = "uv"
            if remote:
                for candidate in ("uv", HostPath("~/.local/bin/uv"), HostPath("~/.cargo/bin/uv")):
                    try:
                        if self.host.run([candidate, "--version"], timeout=30).returncode == 0:
                            found = candidate
                            break
                    except HostError as e:
                        if e.code:  # the connection failed: the next candidate would fail the same way
                            raise
                        continue
        self._exe = found
        return found

    def _uv_run(self) -> list[str]:
        argv = [self.uv_exe(), "run"]
        if self.host.exists(self.lock_path):
            argv.append("--frozen")
        elif self.spec.options.get("frozen"):
            raise AcadusExpPluginError(f"the uv environment has frozen: true but {self.lock_path} does not exist; run `uv lock` in {self.project_dir} and commit the lock")
        if self.spec.options.get("project"):
            argv += ["--project", self.project_dir]
        if self.spec.options.get("python"):
            argv += ["--python", str(self.spec.options["python"])]
        return argv

    def wrap(self, command: Command, *, run_dir: str) -> WrappedCommand:
        return WrappedCommand((*self._uv_run(), *command.argv))

    def identity(self) -> Mapping[str, str | None]:
        prefix = self._uv_run()
        out: dict[str, str | None] = {"interpreter_version": None, "lockfile_hash": None, "lock_source": None}
        try:
            v = self.host.run([self.uv_exe(), "--version"], timeout=30)
        except HostError as e:
            raise AcadusExpPluginError(f"uv is not available: {e}. Install it from https://docs.astral.sh/uv/, set `exe` in the uv environment to its path, or choose another environment") from e
        if v.returncode != 0:
            tail = (v.stderr or v.stdout).strip().splitlines()
            raise AcadusExpPluginError(f"`{self.uv_exe()} --version` failed on the host ({tail[-1] if tail else 'exit ' + str(v.returncode)}); install uv from https://docs.astral.sh/uv/ or set `exe` in the uv environment to a uv that runs")
        out["tool_version"] = v.stdout.strip()
        version, problem = python_version(self.host, [*prefix, "python"], cwd=self.code_dir)
        if version is None:
            raise AcadusExpPluginError(f"uv could not prepare the environment: {problem}")
        out["interpreter_version"] = version
        h = file_hash_on_host(self.host, self.lock_path)  # after the probe: `uv run` may have just written the lock
        if h:
            out["lockfile_hash"], out["lock_source"] = h, "uv.lock"
        return out

    def check(self) -> list[dict]:
        out: list[dict] = []
        try:
            v = self.host.run([self.uv_exe(), "--version"], timeout=30)
            ok = v.returncode == 0
        except HostError:
            ok, v = False, None
        if not ok:
            return [{"check": "uv", "status": "failed", "message": "uv is not on PATH of the host (install it from https://docs.astral.sh/uv/, or set `exe` in the uv environment)"}]
        out.append({"check": "uv", "status": "ok", "message": v.stdout.strip()})
        if not self.host.exists(self.project_dir):
            out.append({"check": "project", "status": "failed", "message": f"the uv project folder {self.project_dir} does not exist"})
            return out
        has_lock = self.host.exists(self.lock_path)
        if not self.host.exists(f"{self.project_dir}/pyproject.toml"):
            out.append({"check": "project", "status": "warning", "message": f"{self.project_dir} has no pyproject.toml; uv run uses a bare interpreter there"})
        if has_lock:
            out.append({"check": "lock", "status": "ok", "message": "uv.lock found; runs use `uv run --frozen`"})
        elif self.spec.options.get("frozen"):
            out.append({"check": "lock", "status": "failed", "message": f"frozen: true but {self.lock_path} does not exist (run `uv lock`)"})
        else:
            out.append({"check": "lock", "status": "warning", "message": f"no uv.lock in {self.project_dir}: the first run resolves the dependencies and writes one that reflects today's versions (run `uv lock` and commit it)"})
        return out
