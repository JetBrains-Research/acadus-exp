"""The `modules` environment: `module purge`, `module load ...`, then an inner environment.

Settings: `load` (required list of module names), `purge` (run `module purge` first), `inner` (the
environment the modules provide: `bare`, the default, `venv`, `uv`, or `conda`), and `init` (the shell
file that defines `module`, for a site where detection fails).

`module` is a shell function of the login shell, so a non-login shell, an `ssh` command, and an
`sbatch` script do not have it. `wrap` therefore returns prelude lines that define it first, and the
scheduler runs them in the shell that starts the command (`bash -c`, in `direct` and in `sbatch`
alike). The prelude is:

```
[ "$(type -t module)" = function ] || . <init file>      (omitted when `module` exists in a login shell)
module purge                                               (with purge: true)
module load NAME ...
<the inner environment's own prelude>
```

Detection. The init file is `init` when set, else the first readable one of the usual files (Lmod:
`/etc/profile.d/lmod.sh`, `/usr/share/lmod/lmod/init/bash`; Environment Modules: `/etc/profile.d/modules.sh`,
`/usr/share/Modules/init/bash`, `/usr/share/modules/init/bash`), then `$MODULESHOME/init/bash` and
`$LMOD_PKG/init/bash`, then `/etc/profile` when only a login shell has `module`. After sourcing it,
`module --version` tells the two systems apart: "Modules based on Lua" or "Lmod" is Lmod, "Modules
Release" is Environment Modules.

Identity. `identity()` runs on the host with the modules loaded: `module -t list` gives the modules
that are loaded (a module can pull in others), which enter the identity sorted as `modules=a/1,b/2`;
the inner environment's identity gives `python` and `lock`. The load order, the module system, and
the inner kind are details.
"""
from __future__ import annotations

import re
import shlex
from collections.abc import Mapping, Sequence
from typing import ClassVar

from ..hosts.ssh import quote_path
from ..interfaces import API_VERSION, AcadusExpPluginError, Command, HostError, HostPath, WrappedCommand

INIT_FILES = ("/etc/profile.d/lmod.sh", "/usr/share/lmod/lmod/init/bash", "/opt/lmod/lmod/init/bash",
              "/etc/profile.d/modules.sh", "/usr/share/Modules/init/bash", "/usr/share/modules/init/bash",
              "/opt/modules/init/bash", "/usr/local/Modules/init/bash")

DETECT = r'''
init="$1"
if [ -z "$init" ]; then
  for f in ''' + " ".join(INIT_FILES) + r'''; do
    if [ -r "$f" ]; then init="$f"; break; fi
  done
fi
if [ -z "$init" ] && [ -n "$MODULESHOME" ] && [ -r "$MODULESHOME/init/bash" ]; then init="$MODULESHOME/init/bash"; fi
if [ -z "$init" ] && [ -n "$LMOD_PKG" ] && [ -r "$LMOD_PKG/init/bash" ]; then init="$LMOD_PKG/init/bash"; fi
if [ -z "$init" ] && bash -lc 'type -t module' >/dev/null 2>&1; then init=/etc/profile; fi
if [ -n "$init" ]; then . "$init" >/dev/null 2>&1; fi
if [ "$(type -t module)" != function ]; then echo "NONE"; exit 0; fi
echo "INIT=$init"
module --version 2>&1 | head -n 3 | sed 's/^/V=/'
'''


def parse_module_list(text: str) -> list[str]:
    """The module names of `module -t list`: one per line, headers and the 'no modules' notice dropped."""
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.endswith(":") or line.lower().startswith(("currently loaded", "no modul", "no modulefiles")):
            continue
        line = re.sub(r"<[^>]*>$|\([^)]*\)$", "", line).strip()
        if line and " " not in line:
            out.append(line)
    return out


def identity_modules(listing: Sequence[str]) -> str:
    """The sorted, comma-joined module list for the identity string (`;` and `=` cannot appear in it)."""
    return ",".join(sorted(m.replace(";", "_").replace("=", "_") for m in listing)) or "none"


def module_system(version_text: str) -> str:
    low = version_text.lower()
    if "lmod" in low or "based on lua" in low:
        return "lmod"
    if "modules release" in low or "environment modules" in low:
        return "environment-modules"
    return "unknown"


class ModuleHost:
    """A host whose `run` first sets up the modules: every command runs as `bash -c 'set -e; PRELUDE; exec "$@"'`.
    The inner environment probes the host through it, so it sees the programs the modules provide."""

    def __init__(self, host, prelude: Sequence[str]):
        self._host = host
        self._script = "set -e\n" + "\n".join(prelude) + '\nexec "$@"'

    def __getattr__(self, name):
        return getattr(self._host, name)

    def run(self, argv, *, cwd=None, env=None, timeout=None, stdin=None):
        return self._host.run(["bash", "-c", self._script, "acadus", *argv], cwd=cwd, env=env, timeout=timeout, stdin=stdin)


class ModulesEnvironment:
    kind: ClassVar[str] = "modules"
    api_version: ClassVar[int] = API_VERSION

    def __init__(self, spec, host):
        self.spec = spec
        self.host = host
        self._code_dir: str | None = None
        self._detected: dict | None = None
        self._inner_env = None

    # Settings -------------------------------------------------------------------------------

    @property
    def load(self) -> tuple[str, ...]:
        return tuple(self.spec.options.get("load") or ())

    @property
    def code_dir(self) -> str | None:
        return self._code_dir

    @code_dir.setter
    def code_dir(self, value: str | None) -> None:
        self._code_dir = value
        if self._inner_env is not None:
            self._inner_env.code_dir = value

    def _remote(self) -> bool:
        return self.host.kind != "local"

    # Detection ------------------------------------------------------------------------------

    def detect(self) -> dict:
        """`{"init": path or None, "system": "lmod" | "environment-modules" | "unknown", "version": text}`; raises when the host has none."""
        if self._detected is not None:
            return self._detected
        init = self.spec.options.get("init")
        arg = (HostPath(init) if self._remote() and init.startswith(("~", "$")) else init) if init else ""
        try:
            res = self.host.run(["bash", "-c", DETECT, "acadus", arg], timeout=120)
        except HostError as e:
            raise AcadusExpPluginError(f"cannot look for the module system on the host: {e}") from e
        lines = res.stdout.splitlines()
        if res.returncode != 0 or not lines or lines[0].strip() == "NONE":
            raise AcadusExpPluginError("no module system was found on the host: `module` is not defined after sourcing the usual init files "
                                       "(set `init` in the modules environment to the file that defines it)")
        found = next((ln[5:].strip() for ln in lines if ln.startswith("INIT=")), "")
        version = " ".join(ln[2:].strip() for ln in lines if ln.startswith("V="))
        self._detected = {"init": found or None, "system": module_system(version), "version": version}
        return self._detected

    def prelude(self) -> tuple[str, ...]:
        """The shell lines that make `module` available and load the modules."""
        det = self.detect()
        lines: list[str] = []
        if det["init"]:
            lines.append(f'[ "$(type -t module)" = function ] || . {quote_path(det["init"])} >/dev/null 2>&1 || true')
        if self.spec.options.get("purge"):
            lines.append("module purge")
        if self.load:
            lines.append("module load " + " ".join(shlex.quote(m) for m in self.load))
        return tuple(lines)

    # The inner environment ------------------------------------------------------------------

    def _inner(self):
        if self._inner_env is None:
            from .bare import BareEnvironment
            from .conda import CondaEnvironment
            from .uv import UvEnvironment
            from .venv import VenvEnvironment
            from ..compute import EnvSpec
            inner_spec = self.spec.inner or EnvSpec("bare")
            classes = {"bare": BareEnvironment, "venv": VenvEnvironment, "uv": UvEnvironment, "conda": CondaEnvironment}
            cls = classes.get(inner_spec.kind)
            if cls is None:
                raise AcadusExpPluginError(f"'{inner_spec.kind}' cannot run inside modules; use bare, venv, uv, or conda")
            self._inner_env = cls(inner_spec, ModuleHost(self.host, self.prelude()))
            self._inner_env.code_dir = self._code_dir
        return self._inner_env

    def project_python(self) -> str:
        return self._inner().project_python()

    # wrap -----------------------------------------------------------------------------------

    def wrap(self, command: Command, *, run_dir: str) -> WrappedCommand:
        inner = self._inner().wrap(command, run_dir=run_dir)
        return WrappedCommand(inner.argv, (*self.prelude(), *inner.prelude), dict(inner.env), inner.mounts)

    # identity -------------------------------------------------------------------------------

    def listing(self) -> list[str]:
        """The modules that are loaded after the prelude, in load order, as `module -t list` prints them."""
        script = "set -e\n" + "\n".join(self.prelude()) + "\nmodule -t list 2>&1"
        try:
            res = self.host.run(["bash", "-c", script], timeout=300)
        except HostError as e:
            raise AcadusExpPluginError(f"cannot list the loaded modules on the host: {e}") from e
        if res.returncode != 0:
            tail = (res.stderr or res.stdout).strip().splitlines()
            raise AcadusExpPluginError(f"the modules did not load on the host ({tail[-1] if tail else 'exit ' + str(res.returncode)}); "
                                       f"`targets check` tests each module")
        return parse_module_list(res.stdout)

    def identity(self) -> Mapping[str, str | None]:
        det = self.detect()
        listing = self.listing()
        missing = [m for m in self.load if not any(x == m or x.startswith(m + "/") or m.startswith(x + "/") for x in listing)]
        if missing:
            raise AcadusExpPluginError(f"the module(s) {', '.join(missing)} are not in `module list` after loading (loaded: {', '.join(listing) or 'none'})")
        inner = dict(self._inner().identity())
        out: dict[str, str | None] = {"interpreter_version": inner.get("interpreter_version"), "lockfile_hash": inner.get("lockfile_hash"),
                                      "modules": identity_modules(listing), "module_order": ",".join(listing),
                                      "module_system": f"{det['system']}", "inner_kind": self._inner().kind}
        for key in ("problem", "lock_source"):
            if inner.get(key):
                out[key] = inner[key]
        return out

    # check ----------------------------------------------------------------------------------

    def check(self) -> list[dict]:
        out: list[dict] = []
        try:
            det = self.detect()
        except AcadusExpPluginError as e:
            return [{"check": "module-system", "status": "failed", "message": str(e)}]
        version = det["version"].split("  ")[0] if det["version"] else "version unknown"
        out.append({"check": "module-system", "status": "ok", "message": f"{det['system']} ({version}); init: {det['init'] or 'the login shell'}"})
        head = [f'[ "$(type -t module)" = function ] || . {quote_path(det["init"])} >/dev/null 2>&1 || true'] if det["init"] else []
        if self.spec.options.get("purge"):
            head.append("module purge")
        for name in self.load:
            script = "set -e\n" + "\n".join([*head, "module load " + shlex.quote(name)])
            try:
                res = self.host.run(["bash", "-c", script], timeout=300)
            except HostError as e:
                out.append({"check": f"module:{name}", "status": "failed", "message": str(e)})
                continue
            if res.returncode == 0:
                out.append({"check": f"module:{name}", "status": "ok", "message": f"{name} loads"})
            else:
                tail = (res.stderr or res.stdout).strip().splitlines()
                out.append({"check": f"module:{name}", "status": "failed", "message": f"{name} does not load: {tail[0] if tail else 'exit ' + str(res.returncode)}"})
        if any(c["status"] == "failed" for c in out):
            return out
        checker = getattr(self._inner(), "check", None)
        if checker is not None:
            out.extend(checker())
        return out
