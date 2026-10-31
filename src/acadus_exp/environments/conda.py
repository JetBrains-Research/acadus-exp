"""The `conda` environment: `conda run -p PREFIX` or `-n NAME` around the command.

Settings: exactly one of `name` and `prefix` (a relative prefix resolves against the code directory),
`tool` (`conda`, `mamba`, or `micromamba`, default `conda`), and `exe` (the program to run, for an
installation that is not on `PATH`). Without `exe` the tool is found on `PATH`, then through the
`CONDA_EXE` and `MAMBA_EXE` variables, then in the usual install folders of the invoking user
(`~/miniconda3`, `~/anaconda3`, `~/miniforge3`, `~/mambaforge`, `/opt/conda`). On a remote host the
tool name is used as is.

The line is `<exe> run --no-capture-output -p PREFIX <argv>` (`-n NAME` for a name). `micromamba` and
`mamba` stream the output without the flag, so it is left out for them.

Identity: `python=<version of the environment's python>` and `lock=<hash>`. The hash is a SHA-256 of
the normalised `conda list --explicit` (the exact package URLs with their builds, comment lines
dropped, sorted) followed by `name==version` lines for the packages that pip installed (conda's
`list --json` shows them with the channel `pypi`, and `--explicit` leaves them out). The explicit
list is the one conda format that pins builds and channels; `conda env export --no-builds` drops the
builds and carries the environment's own name and prefix, which would need stripping. Nothing in the
hash is a machine path.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
from collections.abc import Mapping
from typing import ClassVar

from ..interfaces import API_VERSION, AcadusExpPluginError, Command, HostError, HostPath, WrappedCommand
from . import code_path, python_version

INSTALL_DIRS = ("~/miniconda3", "~/anaconda3", "~/miniforge3", "~/mambaforge", "~/micromamba", "/opt/conda", "/opt/miniconda3")
ENV_VARS = {"conda": ("CONDA_EXE",), "mamba": ("MAMBA_EXE", "CONDA_EXE"), "micromamba": ("MAMBA_EXE",)}


def _packages(text: str) -> list[dict]:
    """The package entries of `list --json`: a list for conda, and possibly a mapping that holds one for other tools."""
    data = json.loads(text)
    if isinstance(data, dict):
        data = next((v for v in data.values() if isinstance(v, list)), [])
    return [p for p in data if isinstance(p, dict)]


class CondaEnvironment:
    kind: ClassVar[str] = "conda"
    api_version: ClassVar[int] = API_VERSION

    def __init__(self, spec, host):
        self.spec = spec
        self.host = host
        self.code_dir: str | None = None

    @property
    def tool(self) -> str:
        return self.spec.options.get("tool", "conda")

    @property
    def prefix(self) -> str | None:
        p = self.spec.options.get("prefix")
        return code_path(self.code_dir, p, self.host) if p else None

    @property
    def label(self) -> str:
        return f"prefix {self.prefix}" if self.prefix else f"environment '{self.spec.options['name']}'"

    def project_python(self) -> str:
        return "python"

    def find_exe(self) -> str | None:
        """The program to run, or None when a local host has none."""
        explicit = self.spec.options.get("exe")
        if self.host.kind != "local":
            return self._remote_exe(explicit)
        if explicit:
            return os.path.expanduser(explicit)
        found = shutil.which(self.tool)
        if found:
            return found
        for var in ENV_VARS[self.tool]:
            path = os.environ.get(var)
            if path and os.path.exists(path):
                return path
        for base in INSTALL_DIRS:
            for sub in ("bin", "condabin"):
                path = os.path.join(os.path.expanduser(base), sub, self.tool)
                if os.path.exists(path):
                    return path
        return None

    def _remote_exe(self, explicit: str | None) -> str:
        """On a remote host a non-login shell has a short `PATH`: `exe`, else the tool on `PATH`, else the usual install folders of the account."""
        cached = getattr(self, "_found", None)
        if cached:
            return cached
        if explicit:
            found = HostPath(explicit)
        else:
            found = self.tool
            candidates = [self.tool] + [HostPath(f"{base}/{sub}/{self.tool}") for base in INSTALL_DIRS for sub in ("bin", "condabin")]
            candidates += [HostPath(f"~/.local/bin/{self.tool}")]
            for candidate in candidates:
                try:
                    if self.host.run([candidate, "--version"], timeout=30).returncode == 0:
                        found = candidate
                        break
                except HostError as e:
                    if e.code:  # the connection failed: the next candidate would fail the same way
                        raise
                    continue
        self._found = found
        return found

    def _exe(self) -> str:
        exe = self.find_exe()
        if exe is None:
            raise AcadusExpPluginError(f"{self.tool} was not found (not on PATH, not in the usual install folders); install it, set `exe` in the environment settings, or choose another environment")
        return exe

    def _selector(self) -> list[str]:
        return ["-p", self.prefix] if self.prefix else ["-n", self.spec.options["name"]]

    def _run_prefix(self) -> list[str]:
        flags = ["--no-capture-output"] if self.tool == "conda" else []
        return [self._exe(), "run", *flags, *self._selector()]

    def wrap(self, command: Command, *, run_dir: str) -> WrappedCommand:
        return WrappedCommand((*self._run_prefix(), *command.argv))

    def _tool_run(self, *args: str, timeout: float = 300):
        return self.host.run([self._exe(), *args], cwd=self.code_dir, timeout=timeout)

    def identity(self) -> Mapping[str, str | None]:
        version, problem = python_version(self.host, self._run_prefix() + ["python"], cwd=self.code_dir)
        if version is None:
            raise AcadusExpPluginError(f"the conda {self.label} does not run Python ({problem}); create it first, for example `{self.tool} create -n NAME python`")
        out: dict[str, str | None] = {"interpreter_version": version, "lockfile_hash": None, "lock_source": None}
        try:
            res = self._tool_run("list", *self._selector(), "--explicit")
            if res.returncode != 0:
                out["problem"] = f"`{self.tool} list --explicit` failed, so the environment has no lock hash"
                return out
            lines = sorted(l.strip() for l in res.stdout.splitlines() if l.strip() and not l.startswith("#"))
            pip: list[str] = []
            js = self._tool_run("list", *self._selector(), "--json")
            if js.returncode == 0:
                try:
                    pip = sorted(f"{p['name']}=={p['version']}" for p in _packages(js.stdout) if p.get("channel") == "pypi")
                except (ValueError, KeyError, TypeError):
                    pass
        except HostError as e:
            out["problem"] = f"cannot list the packages: {e}"
            return out
        text = "\n".join([*lines, "--pip--", *pip])
        out["lockfile_hash"] = "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()
        out["lock_source"] = f"{self.tool} list --explicit" + (" plus pip packages" if pip else "")
        return out

    def check(self) -> list[dict]:
        exe = self.find_exe()
        if exe is None:
            return [{"check": self.tool, "status": "failed", "message": f"{self.tool} was not found (not on PATH, CONDA_EXE, or the usual install folders); install it or set `exe`"}]
        try:
            v = self.host.run([exe, "--version"], timeout=60)
        except HostError as e:
            return [{"check": self.tool, "status": "failed", "message": f"{exe} does not run: {e}"}]
        if v.returncode != 0:
            return [{"check": self.tool, "status": "failed", "message": f"`{exe} --version` failed"}]
        out = [{"check": self.tool, "status": "ok", "message": f"{(v.stdout or v.stderr).strip()} at {exe}"}]
        if self.prefix:
            ok = self.host.exists(f"{self.prefix}/conda-meta")
            out.append({"check": "environment", "status": "ok" if ok else "failed",
                        "message": f"{self.prefix} is a conda environment" if ok else f"{self.prefix} is not a conda environment (no conda-meta folder)"})
        else:
            name = self.spec.options["name"]
            try:
                res = self.host.run([exe, "env", "list", "--json"], timeout=120)
                envs = json.loads(res.stdout).get("envs", []) if res.returncode == 0 else []
            except (HostError, ValueError):
                envs = []
            found = any(os.path.basename(str(e)) == name for e in envs) or (name == "base" and bool(envs))
            out.append({"check": "environment", "status": "ok" if found else "failed",
                        "message": f"the environment '{name}' exists" if found else f"no conda environment named '{name}' (`{self.tool} env list` shows what exists)"})
        if out[-1]["status"] == "ok":
            version, problem = python_version(self.host, self._run_prefix() + ["python"], cwd=self.code_dir)
            out.append({"check": "python", "status": "ok" if version else "failed",
                        "message": f"Python {version} in {self.label}" if version else f"Python does not run in {self.label}: {problem}"})
        return out
