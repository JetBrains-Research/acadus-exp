"""Compute configuration: the layers, the merge, and the target model.

A target is a host, a scheduler, an environment, and settings. Three layers define targets,
and later layers override earlier ones key by key:

1. `~/.config/acadus/compute.yaml` (`$XDG_CONFIG_HOME/acadus/compute.yaml` when set)
2. `<project>/.acadus/compute.yaml` (in git)
3. `<project>/.acadus/compute.local.yaml` (git-ignored)

Merge rules: mappings merge recursively, a later value replaces an earlier one, a list is
replaced as a whole, and `null` removes the key (and with it anything an earlier layer set).

Resolution expands `$USER`, `${USER}`, and other variables in string settings for the machine
that uses them (see `Expander`), then checks every combination statically. Nothing here touches
the network or a host; `targets check` does that later.
"""
from __future__ import annotations

import copy
import difflib
import getpass
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from .problems import Problem, errors

LAYER_NAMES = ("user", "project", "local")
CODE_MODES = ("sync", "clone", "shared")

BUILTIN_KINDS: dict[str, tuple[str, ...]] = {
    "host": ("local", "ssh"),
    "scheduler": ("direct", "slurm"),
    "environment": ("bare", "venv", "uv", "conda", "modules", "docker", "podman", "apptainer"),
}

_TARGET_KEYS = ("host", "scheduler", "env", "workdir", "code", "setup", "env_vars", "data", "shared_path", "shared_acknowledged", "sync", "helper_python")
_TOP_KEYS = ("targets", "default", "trackers")
# Options of a tracker block per built-in kind. A tracker from a package accepts any key.
TRACKER_KEYS: dict[str, tuple[str, ...]] = {
    "mlflow": ("enabled", "tracking_uri", "experiment_name", "artifacts", "timeout", "retries"),
}
_SECRET_KEYS = ("token", "password", "username", "secret", "api_key", "key")
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_SSH_USER = re.compile(r"[A-Za-z0-9._][A-Za-z0-9._-]*")
_VAR = re.compile(r"\$(?:([A-Za-z_][A-Za-z0-9_]*)|\{([A-Za-z_][A-Za-z0-9_]*)\})")
_SLURM_TIME = re.compile(r"\d+(?::\d{1,2}(?::\d{1,2})?)?|\d+-\d+(?::\d{1,2}(?::\d{1,2})?)?")
_SLURM_GPUS = re.compile(r"(?:[A-Za-z0-9_.-]+:)?\d+")
_SLURM_MEM = re.compile(r"\d+[KMGT]?")
_TOKEN = re.compile(r"[^\s]+")


# ---------------------------------------------------------------------------------------------
# The resolved target


@dataclass(frozen=True)
class HostSpec:
    kind: str  # "local", "ssh", or a host plugin's kind
    ssh: str | None = None  # the ~/.ssh/config alias
    user: str | None = None
    port: int | None = None
    options: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        out: dict = {"kind": self.kind}
        for key in ("ssh", "user", "port"):
            if getattr(self, key) is not None:
                out[key] = getattr(self, key)
        out.update(self.options)
        return out

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> HostSpec:
        rest = {k: v for k, v in d.items() if k not in ("kind", "ssh", "user", "port")}
        return cls(d["kind"], d.get("ssh"), d.get("user"), d.get("port"), rest)


@dataclass(frozen=True)
class SchedulerSpec:
    kind: str
    options: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"kind": self.kind, **_plain(self.options)}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> SchedulerSpec:
        return cls(d["kind"], {k: v for k, v in d.items() if k != "kind"})


@dataclass(frozen=True)
class EnvSpec:
    kind: str
    options: Mapping[str, Any] = field(default_factory=dict)
    inner: EnvSpec | None = None  # for `modules`: the environment the loaded modules provide

    def to_dict(self) -> dict:
        out = {"kind": self.kind, **_plain(self.options)}
        if self.inner is not None:
            out["inner"] = self.inner.to_dict()
        return out

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> EnvSpec:
        inner = d.get("inner")
        return cls(d["kind"], {k: v for k, v in d.items() if k not in ("kind", "inner")}, cls.from_dict(inner) if inner else None)


@dataclass(frozen=True)
class Target:
    """A validated, serializable target. It holds names of environment variables, never values."""

    name: str
    host: HostSpec
    scheduler: SchedulerSpec
    env: EnvSpec
    workdir: str | None
    code: str
    setup: tuple[str, ...] = ()
    env_vars: tuple[str, ...] = ()
    data: Mapping[str, str] = field(default_factory=dict)
    shared_path: str | None = None
    shared_acknowledged: bool = False
    sync_exclude: tuple[str, ...] = ()
    helper_python: str | None = None

    def to_dict(self) -> dict:
        out: dict = {
            "name": self.name,
            "host": self.host.to_dict(),
            "scheduler": self.scheduler.to_dict(),
            "env": self.env.to_dict(),
            "workdir": self.workdir,
            "code": self.code,
            "setup": list(self.setup),
            "env_vars": list(self.env_vars),
            "data": dict(self.data),
        }
        if self.shared_path is not None:
            out["shared_path"] = self.shared_path
        if self.shared_acknowledged:
            out["shared_acknowledged"] = True
        if self.sync_exclude:
            out["sync"] = {"exclude": list(self.sync_exclude)}
        if self.helper_python:
            out["helper_python"] = self.helper_python
        return out

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> Target:
        """The target `to_dict` wrote (a job file keeps it, so a later `status` does not need the configuration)."""
        return cls(d["name"], HostSpec.from_dict(d["host"]), SchedulerSpec.from_dict(d["scheduler"]), EnvSpec.from_dict(d["env"]),
                   d.get("workdir"), d.get("code", "shared"), tuple(d.get("setup", ())), tuple(d.get("env_vars", ())),
                   dict(d.get("data", {})), d.get("shared_path"), bool(d.get("shared_acknowledged", False)),
                   tuple((d.get("sync") or {}).get("exclude", ())), d.get("helper_python"))


def _plain(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


# ---------------------------------------------------------------------------------------------
# Layers and merging


@dataclass
class Layer:
    name: str
    path: Path
    exists: bool
    data: dict | None = None


def user_config_path(environ: Mapping[str, str] | None = None) -> Path:
    environ = os.environ if environ is None else environ
    xdg = environ.get("XDG_CONFIG_HOME", "")
    base = Path(xdg) if xdg and os.path.isabs(xdg) else Path(os.path.expanduser("~")) / ".config"
    return base / "acadus" / "compute.yaml"


def layer_paths(root: str | os.PathLike | None, environ: Mapping[str, str] | None = None) -> list[tuple[str, Path]]:
    paths = [("user", user_config_path(environ))]
    if root is not None:
        acadus = Path(root) / ".acadus"
        paths += [("project", acadus / "compute.yaml"), ("local", acadus / "compute.local.yaml")]
    return paths


def load_layers(root: str | os.PathLike | None, environ: Mapping[str, str] | None = None) -> tuple[list[Layer], list[Problem]]:
    """Read each layer that exists. An unreadable layer is reported and left out."""
    layers: list[Layer] = []
    problems: list[Problem] = []
    for name, path in layer_paths(root, environ):
        layer = Layer(name, path, path.is_file())
        if layer.exists:
            try:
                data = yaml.safe_load(path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, yaml.YAMLError) as e:
                problems.append(Problem(f"Failed to read the {name} layer: {e}", "error", str(path)))
                layer.exists = False
            else:
                if data is None:
                    data = {}
                if isinstance(data, dict):
                    layer.data = data
                else:
                    problems.append(Problem(f"The {name} layer must be a mapping at the top level", "error", str(path)))
                    layer.exists = False
        layers.append(layer)
    return layers, problems


def _drop(origins: dict, prefix: tuple) -> None:
    for key in [k for k in origins if k[: len(prefix)] == prefix]:
        del origins[key]


def _merge_into(base: dict, over: Mapping, path: tuple, origins: dict, layer: str) -> None:
    for key, value in over.items():
        key = key if isinstance(key, str) else str(key)
        here = path + (key,)
        if value is None:
            base.pop(key, None)
            _drop(origins, here)
        elif isinstance(value, Mapping):
            if not isinstance(base.get(key), dict):
                base[key] = {}
                _drop(origins, here)
            origins[here] = layer
            _merge_into(base[key], value, here, origins, layer)
        else:
            _drop(origins, here)
            base[key] = copy.deepcopy(value)
            origins[here] = layer


def merge_layers(layers: list[Layer]) -> tuple[dict, dict[tuple, str]]:
    """Merge layer data in order. Returns the merged mapping and, for each key path, the layer
    that set it last."""
    merged: dict = {}
    origins: dict[tuple, str] = {}
    for layer in layers:
        if layer.data:
            _merge_into(merged, layer.data, (), origins, layer.name)
    return merged, origins


# ---------------------------------------------------------------------------------------------
# Variable expansion


class Expander:
    """Expands `$VAR` and `${VAR}` in a string setting for the machine that will use it.

    - Local host: every variable that is set in the local environment is replaced, and `$USER`
      is the local user. A variable that is not set stays as written and is reported as a warning.
    - ssh host: `$USER` and `${USER}` become the SSH user when it is known (`host.user`, or
      the `ssh_user` lookup). When it is not known they stay as written, so the remote shell
      expands them to the remote account. Every other variable stays as written for the remote
      shell, because the local environment says nothing about the remote one.

    Shell fields (`setup`, scheduler `extra`, container `extra_args`) are never expanded: the
    shell that runs them does it. `host` is not expanded.
    """

    def __init__(self, remote: bool, ssh_user: str | None, environ: Mapping[str, str], local_user: str):
        self.remote = remote
        self.ssh_user = ssh_user
        self.environ = environ
        self.local_user = local_user
        self.unset: set[str] = set()

    def __call__(self, text: str) -> str:
        def sub(m: re.Match) -> str:
            name = m.group(1) or m.group(2)
            if name == "USER":
                if self.remote:
                    return self.ssh_user if self.ssh_user else m.group(0)
                return self.local_user
            if self.remote:
                return m.group(0)
            if name in self.environ:
                return self.environ[name]
            self.unset.add(name)
            return m.group(0)

        return _VAR.sub(sub, text)


# ---------------------------------------------------------------------------------------------
# Parsing one target


class _Issues:
    def __init__(self, source: str | None, name: str):
        self.source = source
        self.name = name
        self.problems: list[Problem] = []

    def err(self, field_: str, message: str) -> None:
        self.problems.append(Problem(self._text(field_, message), "error", self.source, self.name, field_ or None))

    def warn(self, field_: str, message: str) -> None:
        self.problems.append(Problem(self._text(field_, message), "warning", self.source, self.name, field_ or None))

    def _text(self, field_: str, message: str) -> str:
        return f"Target '{self.name}' {field_}: {message}" if field_ else f"Target '{self.name}': {message}"

    @property
    def failed(self) -> bool:
        return any(p.is_error for p in self.problems)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _hint(name: str, known: tuple[str, ...], aliases: Mapping[str, str] | None = None) -> str:
    if aliases and name in aliases:
        return f" (did you mean '{aliases[name]}'?)"
    close = difflib.get_close_matches(name, known, n=1)
    return f" (did you mean '{close[0]}'?)" if close else ""


def _check_keys(raw: Mapping, known: tuple[str, ...], where: str, iss: _Issues, aliases: Mapping[str, str] | None = None) -> None:
    for key in raw:
        if key not in known:
            iss.err(f"{where}.{key}" if where else str(key), f"unknown setting '{key}'{_hint(str(key), known, aliases)}; known: {', '.join(known)}")


def _str(raw: Mapping, key: str, where: str, iss: _Issues, ex: Callable[[str], str] | None = None, *, required: bool = False) -> str | None:
    field_ = f"{where}.{key}" if where else key
    value = raw.get(key)
    if value is None:
        if required:
            iss.err(field_, "is required")
        return None
    if not isinstance(value, str) or not value.strip():
        iss.err(field_, "must be a non-empty string")
        return None
    return ex(value) if ex else value


def _bool(raw: Mapping, key: str, where: str, iss: _Issues, default: bool = False) -> bool:
    value = raw.get(key, default)
    if not isinstance(value, bool):
        iss.err(f"{where}.{key}" if where else key, "must be true or false")
        return default
    return value


def _str_list(raw: Mapping, key: str, where: str, iss: _Issues, ex: Callable[[str], str] | None = None, *, allow_scalar: bool = False) -> list[str] | None:
    field_ = f"{where}.{key}" if where else key
    value = raw.get(key)
    if value is None:
        return None
    if isinstance(value, str) and allow_scalar:
        value = [value]
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        iss.err(field_, "must be a list of non-empty strings")
        return None
    return [ex(x) if ex else x for x in value]


def _host_path_ok(path: str) -> bool:
    return path.startswith(("/", "~", "$"))


def _remote_path(path: str, field_: str, iss: _Issues, remote: bool, what: str = "path") -> None:
    if remote and not _host_path_ok(path):
        iss.err(field_, f"relative {what} '{path}' is not allowed on an ssh host; start with /, ~/, or a variable such as $HOME")


def _project_relative(path: str) -> bool:
    if not path or path.startswith(("/", "~", "$")) or "\\" in path:
        return False
    return ".." not in PurePosixPath(path).parts


def _parse_host(raw: Any, iss: _Issues, kinds: Mapping[str, tuple[str, ...]]) -> HostSpec | None:
    known = tuple(kinds.get("host", BUILTIN_KINDS["host"]))
    if raw is None:
        return HostSpec("local")
    if isinstance(raw, str):
        if raw == "local":
            return HostSpec("local")
        if raw == "ssh":
            iss.err("host", "ssh needs an alias: write host: {ssh: ALIAS}")
        else:
            iss.err("host", f"unknown host '{raw}'; write local, or {{ssh: ALIAS}} for a host alias from ~/.ssh/config")
        return None
    if not isinstance(raw, dict):
        iss.err("host", "must be 'local' or a mapping such as {ssh: ALIAS}")
        return None
    kind = raw.get("kind")
    if kind is None:
        kind = "ssh" if "ssh" in raw else None
    if kind is None:
        iss.err("host", "needs 'ssh: ALIAS' (or 'kind' for a host plugin)")
        return None
    if not isinstance(kind, str) or kind not in known:
        iss.err("host.kind", f"unknown host kind {kind!r} (known: {', '.join(known)})")
        return None
    if kind == "local":
        _check_keys(raw, ("kind",), "host", iss)
        return HostSpec("local")
    if kind != "ssh":
        return HostSpec(kind, options={str(k): v for k, v in raw.items() if k != "kind"})
    _check_keys(raw, ("kind", "ssh", "user", "port"), "host", iss)
    alias = raw.get("ssh")
    ok = True
    if not isinstance(alias, str) or not alias.strip():
        iss.err("host.ssh", "is required: the host alias from ~/.ssh/config")
        ok = False
    elif alias.startswith("-") or re.search(r"\s", alias) or "@" in alias:
        iss.err("host.ssh", f"'{alias}' is not a plain host alias (no spaces, no leading '-', and no user@; use 'user' for the account)")
        ok = False
    user = raw.get("user")
    if user is not None and (not isinstance(user, str) or not _SSH_USER.fullmatch(user)):
        iss.err("host.user", "must be a plain account name")
        ok = False
    port = raw.get("port")
    if port is not None and (not _is_int(port) or not 1 <= port <= 65535):
        iss.err("host.port", "must be an integer from 1 to 65535")
        ok = False
    return HostSpec("ssh", alias if ok else None, user, port) if ok else None


def _parse_scheduler(raw: Any, iss: _Issues, kinds: Mapping[str, tuple[str, ...]], ex: Callable[[str], str]) -> SchedulerSpec | None:
    known = tuple(kinds.get("scheduler", BUILTIN_KINDS["scheduler"]))
    if raw is None:
        return SchedulerSpec("direct")
    if isinstance(raw, str):
        raw = {"kind": raw}
    if not isinstance(raw, dict):
        iss.err("scheduler", "must be a kind name or a mapping with 'kind'")
        return None
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in known:
        iss.err("scheduler.kind", f"unknown scheduler kind {kind!r} (known: {', '.join(known)})" if kind is not None else f"is required (known: {', '.join(known)})")
        return None
    rest = {str(k): v for k, v in raw.items() if k != "kind"}
    if kind == "direct":
        if rest:
            iss.err("scheduler", f"'direct' takes no settings (got: {', '.join(rest)})")
            return None
        return SchedulerSpec("direct")
    if kind != "slurm":
        return SchedulerSpec(kind, rest)
    allowed = ("partition", "account", "qos", "time", "nodes", "gpus", "cpus", "mem", "extra", "gpu_flag", "bin_dir", "ntasks", "mem_per_cpu")
    _check_keys(raw, ("kind", *allowed), "scheduler", iss)
    options: dict[str, Any] = {}
    for key in ("partition", "account", "qos"):
        v = _str(rest, key, "scheduler", iss, ex)
        if v is not None:
            if re.search(r"\s", v):
                iss.err(f"scheduler.{key}", "must not contain spaces")
            options[key] = v
    if "time" in rest:
        t = rest["time"]
        if _is_int(t) or isinstance(t, float):
            iss.err("scheduler.time", f"{t} was read as a number; quote it, for example \"04:00:00\" (YAML reads 4:00:00 as seconds)")
        elif not isinstance(t, str) or not _SLURM_TIME.fullmatch(t):
            iss.err("scheduler.time", f"{t!r} is not a Slurm time (use M, M:S, H:M:S, D-H, D-H:M, or D-H:M:S)")
        else:
            options["time"] = t
    for key in ("nodes", "cpus", "ntasks"):
        if key in rest:
            v = rest[key]
            if not _is_int(v) or v < 1:
                iss.err(f"scheduler.{key}", "must be a positive integer")
            else:
                options[key] = v
    if "gpus" in rest:
        v = rest["gpus"]
        if _is_int(v) and v >= 0:
            options["gpus"] = v
        elif isinstance(v, str) and _SLURM_GPUS.fullmatch(v):
            options["gpus"] = v
        else:
            iss.err("scheduler.gpus", f"{v!r} must be a count or TYPE:COUNT such as a100:2")
    if "mem" in rest:
        v = rest["mem"]
        if _is_int(v) and v > 0:
            options["mem"] = str(v)
        elif isinstance(v, str) and _SLURM_MEM.fullmatch(v):
            options["mem"] = v
        else:
            iss.err("scheduler.mem", f"{v!r} must be a size such as 32G (a bare number is megabytes)")
    if "mem_per_cpu" in rest:
        v = rest["mem_per_cpu"]
        if _is_int(v) and v > 0:
            options["mem_per_cpu"] = str(v)
        elif isinstance(v, str) and _SLURM_MEM.fullmatch(v):
            options["mem_per_cpu"] = v
        else:
            iss.err("scheduler.mem_per_cpu", f"{v!r} must be a size such as 4G (a bare number is megabytes)")
        if "mem" in rest:
            iss.err("scheduler", "'mem' and 'mem_per_cpu' cannot both be set (Slurm takes one of them)")
    extra = _str_list(rest, "extra", "scheduler", iss)
    if extra is not None:
        for i, item in enumerate(extra):
            if "\n" in item or "\r" in item:
                iss.err(f"scheduler.extra[{i}]", "must be one directive without a line break")
        options["extra"] = tuple(extra)
    if "gpu_flag" in rest:
        if rest["gpu_flag"] in ("gres", "gpus"):
            options["gpu_flag"] = rest["gpu_flag"]
        else:
            iss.err("scheduler.gpu_flag", "must be gres (--gres=gpu:N, the default) or gpus (--gpus=N)")
    bin_dir = _str(rest, "bin_dir", "scheduler", iss, ex)
    if bin_dir:
        options["bin_dir"] = bin_dir
    return SchedulerSpec("slurm", options)


def _parse_mounts(raw: Mapping, where: str, iss: _Issues, ex: Callable[[str], str]) -> tuple[str, ...] | None:
    mounts = _str_list(raw, "mounts", where, iss, ex)
    if mounts is None:
        return None
    for i, m in enumerate(mounts):
        parts = m.split(":")
        if len(parts) not in (2, 3) or not parts[0] or not parts[1].startswith("/"):
            iss.err(f"{where}.mounts[{i}]", f"'{m}' must be SOURCE:/TARGET or SOURCE:/TARGET:MODE")
        elif len(parts) == 3 and not set(parts[2].split(",")) <= {"ro", "rw", "z", "Z"}:
            iss.err(f"{where}.mounts[{i}]", f"'{m}' has an unknown mode '{parts[2]}' (use ro or rw)")
    return tuple(mounts)


def _parse_gpus(raw: Mapping, where: str, iss: _Issues) -> str | None:
    if "gpus" not in raw:
        return None
    v = raw["gpus"]
    if v is True:
        return "all"
    if v is False or v is None:
        return None
    if _is_int(v) and v >= 1:
        return str(v)
    if isinstance(v, str) and v.strip():
        return v
    iss.err(f"{where}.gpus", "must be all, a count, a device list, or false")
    return None


def _parse_env(raw: Any, iss: _Issues, kinds: Mapping[str, tuple[str, ...]], ex: Callable[[str], str], remote: bool, where: str = "env", *, inner: bool = False) -> EnvSpec | None:
    known = tuple(kinds.get("environment", BUILTIN_KINDS["environment"]))
    if raw is None:
        return EnvSpec("bare")
    if isinstance(raw, str):
        raw = {"kind": raw}
    if not isinstance(raw, dict):
        iss.err(where, "must be a kind name or a mapping with 'kind'")
        return None
    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in known:
        iss.err(f"{where}.kind", f"unknown environment kind {kind!r} (known: {', '.join(known)})" if kind is not None else f"is required (known: {', '.join(known)})")
        return None
    rest = {str(k): v for k, v in raw.items() if k != "kind"}
    o: dict[str, Any] = {}
    n_before = len(iss.problems)

    def done(inner_spec: EnvSpec | None = None) -> EnvSpec | None:
        failed = any(p.is_error for p in iss.problems[n_before:])
        return None if failed else EnvSpec(kind, o, inner_spec)

    if kind == "bare":
        _check_keys(raw, ("kind", "interpreter"), where, iss)
        v = _str(rest, "interpreter", where, iss, ex)
        if v:
            o["interpreter"] = v
        return done()
    if kind == "venv":
        _check_keys(raw, ("kind", "path", "requirements"), where, iss)
        v = _str(rest, "path", where, iss, ex, required=True)
        if v:
            o["path"] = v
        v = _str(rest, "requirements", where, iss, ex)
        if v:
            if not _project_relative(v):
                iss.err(f"{where}.requirements", "must be a project-relative path")
            o["requirements"] = v
        return done()
    if kind == "uv":
        _check_keys(raw, ("kind", "python", "project", "frozen", "exe"), where, iss)
        v = _str(rest, "exe", where, iss, ex)
        if v:
            o["exe"] = v
        v = _str(rest, "python", where, iss, ex)
        if v:
            o["python"] = v
        v = _str(rest, "project", where, iss, ex)
        if v:
            if not _project_relative(v):
                iss.err(f"{where}.project", "must be a project-relative folder (it holds pyproject.toml and uv.lock)")
            o["project"] = v
        o["frozen"] = _bool(rest, "frozen", where, iss)
        return done()
    if kind == "conda":
        _check_keys(raw, ("kind", "name", "prefix", "tool", "exe"), where, iss)
        name = _str(rest, "name", where, iss, ex)
        prefix = _str(rest, "prefix", where, iss, ex)
        if (name is None) == (prefix is None):
            iss.err(where, "needs exactly one of 'name' and 'prefix'")
        if name:
            o["name"] = name
        if prefix:
            _remote_path(prefix, f"{where}.prefix", iss, remote)
            o["prefix"] = prefix
        tool = rest.get("tool", "conda")
        if tool not in ("conda", "mamba", "micromamba"):
            iss.err(f"{where}.tool", "must be conda, mamba, or micromamba")
        o["tool"] = tool
        exe = _str(rest, "exe", where, iss, ex)
        if exe:
            o["exe"] = exe
        return done()
    if kind == "modules":
        _check_keys(raw, ("kind", "load", "purge", "inner", "init"), where, iss)
        init = _str(rest, "init", where, iss, ex)
        if init:
            o["init"] = init
        load = _str_list(rest, "load", where, iss)
        if not load:
            iss.err(f"{where}.load", "is required: a non-empty list of module names")
        else:
            o["load"] = tuple(load)
        o["purge"] = _bool(rest, "purge", where, iss)
        inner_spec = None
        if inner:
            iss.err(where, "'modules' cannot nest inside 'modules'")
        elif "inner" in rest:
            inner_spec = _parse_env(rest["inner"], iss, kinds, ex, remote, f"{where}.inner", inner=True)
            if inner_spec is not None and inner_spec.kind not in ("bare", "venv", "uv", "conda"):
                iss.err(f"{where}.inner.kind", f"'{inner_spec.kind}' cannot run inside modules; use bare, venv, uv, or conda (load a container tool through 'setup')")
        else:
            inner_spec = EnvSpec("bare")
        return done(inner_spec)
    if kind in ("docker", "podman"):
        if inner:
            iss.err(where, f"'{kind}' cannot nest inside modules")
        _check_keys(raw, ("kind", "image", "mounts", "gpus", "extra_args", "pull", "user"), where, iss)
        image = _str(rest, "image", where, iss, ex, required=True)
        if image:
            if re.search(r"\s", image):
                iss.err(f"{where}.image", "must not contain spaces")
            o["image"] = image
        mounts = _parse_mounts(rest, where, iss, ex)
        o["mounts"] = mounts or ()
        o["gpus"] = _parse_gpus(rest, where, iss)
        pull = rest.get("pull", "missing")
        if pull not in ("missing", "always", "never"):
            iss.err(f"{where}.pull", "must be missing, always, or never")
            pull = "missing"
        if pull != "missing":
            o["pull"] = pull
        user = rest.get("user", "auto")
        if isinstance(user, bool):
            user = "auto" if user else "off"
        if not (user in ("auto", "off") or (isinstance(user, str) and re.fullmatch(r"\d+(:\d+)?", user))):
            iss.err(f"{where}.user", "must be true, false, or UID or UID:GID")
            user = "auto"
        if user != "auto":
            o["user"] = user
        o["extra_args"] = tuple(_str_list(rest, "extra_args", where, iss) or ())
        return done()
    if kind == "apptainer":
        if inner:
            iss.err(where, "'apptainer' cannot nest inside modules")
        _check_keys(raw, ("kind", "image", "mounts", "nv", "gpus", "cache", "extra_args", "exe"), where, iss)
        exe = _str(rest, "exe", where, iss, ex)
        if exe:
            o["exe"] = exe
        image = _str(rest, "image", where, iss, ex, required=True)
        if image:
            if re.search(r"\s", image):
                iss.err(f"{where}.image", "must not contain spaces")
            o["image"] = image
        o["mounts"] = _parse_mounts(rest, where, iss, ex) or ()
        nv = _bool(rest, "nv", where, iss)
        gpus = _parse_gpus(rest, where, iss)
        if "nv" in rest and "gpus" in rest and nv != (gpus is not None):
            iss.err(where, "'nv' and 'gpus' disagree; give one of them")
        o["nv"] = nv or gpus is not None
        cache = _str(rest, "cache", where, iss, ex)
        if cache:
            _remote_path(cache, f"{where}.cache", iss, remote, "cache folder")
            o["cache"] = cache
        o["extra_args"] = tuple(_str_list(rest, "extra_args", where, iss) or ())
        return done()
    return EnvSpec(kind, rest)  # an environment plugin's kind


def _parse_target(name: str, raw: Any, source: str | None, kinds: Mapping[str, tuple[str, ...]], environ: Mapping[str, str], local_user: str,
                  ssh_user: Callable[[str], str | None] | None, origins: Mapping[tuple, str]) -> tuple[Target | None, list[Problem]]:
    iss = _Issues(source, name)
    if not _NAME.fullmatch(name):
        iss.err("name", "target names use letters, digits, '.', '_' and '-', and start with a letter or digit")
    if not isinstance(raw, dict):
        iss.err("", "must be a mapping")
        return None, iss.problems
    _check_keys(raw, _TARGET_KEYS, "", iss, {"environment": "env", "scheduler_kind": "scheduler", "envvars": "env_vars", "dir": "workdir", "path": "workdir"})

    host = _parse_host(raw.get("host"), iss, kinds)
    remote = host is not None and host.kind != "local"
    user = None
    if host is not None and host.kind == "ssh":
        user = host.user or (ssh_user(host.ssh) if ssh_user and host.ssh else None)
        for key in ("user", "port"):
            if origins.get(("targets", name, "host", key)) == "project":
                iss.warn(f"host.{key}", "is set in the shared project file; put the account and port in ~/.ssh/config or compute.local.yaml")
    ex = Expander(remote, user, environ, local_user)

    scheduler = _parse_scheduler(raw.get("scheduler"), iss, kinds, ex)
    env = _parse_env(raw.get("env"), iss, kinds, ex, remote)

    workdir = _str(raw, "workdir", "", iss, ex)
    if workdir is not None:
        _remote_path(workdir, "workdir", iss, remote, "workdir")
    elif remote and not any(p.field == "workdir" for p in iss.problems):
        iss.err("workdir", "is required for an ssh host: runs live in <workdir>/<project>/<run id>/ on the host; set `workdir:` to a folder you can write there, for example /scratch/$USER/acadus")

    code = raw.get("code", "sync" if remote else "shared")
    if code not in CODE_MODES:
        iss.err("code", f"{code!r} is not one of {', '.join(CODE_MODES)}")
        code = None
    if code in ("sync", "clone") and workdir is None and not remote:
        iss.err("workdir", f"is required with code: {code} (the copy needs somewhere to live)")

    shared_path = _str(raw, "shared_path", "", iss, ex)
    ack = _bool(raw, "shared_acknowledged", "", iss)
    if shared_path is not None and not _host_path_ok(shared_path):
        iss.err("shared_path", "must be an absolute path on the host")
    if code == "shared" and remote and shared_path is None and not ack:
        iss.err("code", "'shared' on an ssh host needs 'shared_path' (where the project folder appears on the host) or 'shared_acknowledged: true' (the host sees the same path as this machine)")
    if code != "shared" and (shared_path is not None or ack) and code is not None:
        iss.err("shared_path" if shared_path is not None else "shared_acknowledged", "only applies with code: shared")
    if code == "shared" and not remote and (shared_path is not None or ack):
        iss.warn("shared_path" if shared_path is not None else "shared_acknowledged", "has no effect on a local host")

    sync_exclude: list[str] = []
    sync_raw = raw.get("sync")
    if sync_raw is not None:
        if not isinstance(sync_raw, dict):
            iss.err("sync", "must be a mapping with 'exclude'")
        else:
            _check_keys(sync_raw, ("exclude",), "sync", iss)
            patterns = _str_list(sync_raw, "exclude", "sync", iss)
            for pat in patterns or []:
                if "\n" in pat or "\0" in pat:
                    iss.err("sync.exclude", f"pattern {pat!r} must be one line")
                else:
                    sync_exclude.append(pat)
        if code == "shared":
            iss.warn("sync", "has no effect with code: shared")
    helper_python = _str(raw, "helper_python", "", iss)
    if helper_python is not None and re.search(r"\s", helper_python):
        iss.err("helper_python", "must be a program name or path without spaces")

    setup = _str_list(raw, "setup", "", iss, allow_scalar=True) or []
    env_vars_raw = raw.get("env_vars")
    env_vars: list[str] = []
    if env_vars_raw is not None:
        if isinstance(env_vars_raw, dict):
            iss.err("env_vars", "lists variable names only; values are never stored in configuration (use the OS keychain, the local environment, or the host's environment)")
        elif not isinstance(env_vars_raw, list) or not all(isinstance(x, str) and _ENV_NAME.fullmatch(x) for x in env_vars_raw):
            iss.err("env_vars", "must be a list of variable names (letters, digits, and underscores)")
        else:
            env_vars = list(dict.fromkeys(env_vars_raw))

    data: dict[str, str] = {}
    data_raw = raw.get("data")
    if data_raw is not None:
        if not isinstance(data_raw, dict):
            iss.err("data", "must map project-relative paths to paths on the host")
        else:
            for k, v in data_raw.items():
                if not isinstance(k, str) or not _project_relative(k):
                    iss.err(f"data.{k}", "keys must be project-relative paths (no leading /, ~, or $, and no '..')")
                elif not isinstance(v, str) or not v.strip():
                    iss.err(f"data.{k}", "must be a non-empty path on the host")
                else:
                    host_path = ex(v)
                    if not _host_path_ok(host_path):
                        iss.err(f"data.{k}", f"host path '{host_path}' must be absolute (start with /, ~/, or a variable)")
                    data[os.path.normpath(k)] = host_path

    # Combinations that are allowed but worth a note at check time.
    if scheduler is not None and env is not None and host is not None:
        if scheduler.kind == "slurm" and not remote:
            iss.warn("scheduler", "slurm on a local host needs sbatch on this machine; `targets check` verifies it")
        if scheduler.kind == "slurm" and env.kind in ("docker", "podman"):
            iss.warn("env", f"{env.kind} under slurm needs container access on the compute nodes; apptainer is the usual choice on a cluster")
        if env.kind == "modules" and not remote:
            iss.warn("env", "modules on a local host needs the `module` command on this machine; `targets check` verifies it")
    for var in sorted(ex.unset):
        iss.warn("", f"variable ${var} is not set on this machine and was left as written")

    if iss.failed or host is None or scheduler is None or env is None or code is None:
        return None, iss.problems
    target = Target(name, host, scheduler, env, workdir, code, tuple(setup), tuple(env_vars), data, shared_path, ack, tuple(sync_exclude), helper_python)
    return target, iss.problems


# ---------------------------------------------------------------------------------------------
# The configuration


@dataclass
class TargetEntry:
    name: str
    target: Target | None
    problems: list[Problem]
    raw: dict

    @property
    def valid(self) -> bool:
        return self.target is not None


IMPLICIT_TARGET = Target("local", HostSpec("local"), SchedulerSpec("direct"), EnvSpec("bare"), None, "shared")
"""The target named `local` that exists without configuration: host local, scheduler direct, environment bare with
`python3`, and the project folder as the code directory. A configuration that defines its own `local` replaces it."""


@dataclass
class ComputeConfig:
    layers: list[Layer]
    merged: dict
    origins: dict[tuple, str]
    targets: dict[str, TargetEntry]
    default: str | None
    problems: list[Problem]  # layer, top-level, and `default` problems
    trackers: dict[str, dict] = field(default_factory=dict)  # tracker kind to its validated options, `enabled` included

    def entry(self, name: str) -> TargetEntry | None:
        """The configured target `name`, else the implicit `local` target for the name `local`, else None."""
        found = self.targets.get(name)
        if found is None and name == IMPLICIT_TARGET.name:
            return TargetEntry(name, IMPLICIT_TARGET, [], {})
        return found

    def is_implicit(self, name: str) -> bool:
        return name == IMPLICIT_TARGET.name and name not in self.targets

    def defined(self) -> str:
        """The target names for an error message, the implicit `local` included."""
        names = list(self.targets)
        if IMPLICIT_TARGET.name not in self.targets:
            names.append(f"{IMPLICIT_TARGET.name} (implicit)")
        return ", ".join(names)

    def all_problems(self) -> list[Problem]:
        out = list(self.problems)
        for entry in self.targets.values():
            out.extend(entry.problems)
        return out

    def origin_of_target(self, name: str) -> dict[str, str]:
        """For each leaf key of the target, the layer that set it last."""
        prefix = ("targets", name)
        out: dict[str, str] = {}
        for path, layer in self.origins.items():
            if path[:2] != prefix or len(path) == 2:
                continue
            value: Any = self.merged
            for part in path:
                value = value.get(part) if isinstance(value, dict) else None
            if isinstance(value, dict) and value:
                continue  # a container: its leaves carry the origin
            out[".".join(path[2:])] = layer
        return dict(sorted(out.items()))

    def resolve(self, name: str) -> Target:
        """The validated target `name`. Raises KeyError for an unknown name and ValueError
        with the error messages for an invalid one."""
        entry = self.targets.get(name)
        if entry is None:
            raise KeyError(name)
        if entry.target is None:
            raise ValueError("; ".join(p.message for p in errors(entry.problems)))
        return entry.target


def parse_config(layers: list[Layer], layer_problems: list[Problem] | None = None, *,
                 kinds: Mapping[str, tuple[str, ...]] | None = None,
                 environ: Mapping[str, str] | None = None,
                 local_user: str | None = None,
                 ssh_user: Callable[[str], str | None] | None = None) -> ComputeConfig:
    """Merge `layers` and resolve every target.

    `kinds` extends the built-in kinds per axis (`host`, `scheduler`, `environment`) with the
    ones the registry found. `ssh_user(alias)` may return the account an alias connects as; without
    it `$USER` stays unexpanded for an ssh host that sets no `user`.
    """
    environ = os.environ if environ is None else environ
    kinds = {axis: tuple(dict.fromkeys(BUILTIN_KINDS[axis] + tuple((kinds or {}).get(axis, ())))) for axis in BUILTIN_KINDS}
    if local_user is None:
        local_user = environ.get("USER") or _safe_user()
    merged, origins = merge_layers(layers)
    problems = list(layer_problems or [])
    for key in merged:
        if key not in _TOP_KEYS:
            problems.append(Problem(f"Unknown top-level key '{key}'{_hint(key, _TOP_KEYS)}; known: targets, default, trackers", "error", None, None, key))
    sources = {layer.name: str(layer.path) for layer in layers}
    entries: dict[str, TargetEntry] = {}
    targets_raw = merged.get("targets", {})
    if not isinstance(targets_raw, dict):
        problems.append(Problem("'targets' must be a mapping of target names", "error", None, None, "targets"))
        targets_raw = {}
    for name, raw in targets_raw.items():
        name = str(name)
        layer_name = origins.get(("targets", name))
        target, tprobs = _parse_target(name, raw, sources.get(layer_name) if layer_name else None, kinds, environ, local_user, ssh_user, origins)
        entries[name] = TargetEntry(name, target, tprobs, raw if isinstance(raw, dict) else {})
    default = merged.get("default")
    if default is not None:
        if not isinstance(default, str):
            problems.append(Problem("'default' must be a target name", "error", None, None, "default"))
            default = None
        elif default not in entries:
            known = ", ".join(entries) or "none defined"
            problems.append(Problem(f"'default' names the target '{default}', which is not defined (defined: {known})", "error", None, None, "default"))
    trackers = _parse_trackers(merged.get("trackers"), problems)
    return ComputeConfig(layers, merged, origins, entries, default, problems, trackers)


def _parse_trackers(raw: Any, problems: list[Problem]) -> dict[str, dict]:
    """The `trackers:` block: a mapping of tracker kind to its options. A block with an error is left out."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        problems.append(Problem("'trackers' must be a mapping of tracker names (for example `mlflow`) to their options", "error", None, None, "trackers"))
        return {}
    out: dict[str, dict] = {}
    for name, options in raw.items():
        name, where = str(name), f"trackers.{name}"
        if not isinstance(options, dict):
            problems.append(Problem(f"'{where}' must be a mapping of options", "error", None, name, where))
            continue
        bad = False

        def err(field_: str, message: str) -> None:
            nonlocal bad
            bad = True
            problems.append(Problem(f"'{where}.{field_}': {message}" if field_ else f"'{where}': {message}", "error", None, name, f"{where}.{field_}" if field_ else where))

        known = TRACKER_KEYS.get(name)
        for key, value in options.items():
            key = str(key)
            if key.lower() in _SECRET_KEYS or any(s in key.lower() for s in ("password", "token", "secret")):
                err(key, "credentials never go in the configuration; set them as environment variables (for MLflow: MLFLOW_TRACKING_USERNAME and MLFLOW_TRACKING_PASSWORD, or MLFLOW_TRACKING_TOKEN)")
            elif known is not None and key not in known:
                err(key, f"unknown option{_hint(key, known)}; known: {', '.join(known)}")
        if "enabled" in options and not isinstance(options["enabled"], bool):
            err("enabled", "must be true or false")
        for key in ("tracking_uri", "experiment_name"):
            if key in options and (not isinstance(options[key], str) or not options[key].strip()):
                err(key, "must be a non-empty string")
        if "artifacts" in options and not isinstance(options["artifacts"], bool):
            err("artifacts", "must be true or false")
        for key in ("timeout", "retries"):
            if key in options and (not isinstance(options[key], (int, float)) or isinstance(options[key], bool) or options[key] < 0):
                err(key, "must be a non-negative number")
        uri = options.get("tracking_uri")
        if isinstance(uri, str) and re.match(r"^[a-z][a-z0-9+.-]*://[^/@\s]*:[^/@\s]+@", uri):
            err("tracking_uri", "must not contain a password; set MLFLOW_TRACKING_USERNAME and MLFLOW_TRACKING_PASSWORD (or MLFLOW_TRACKING_TOKEN) in the environment")
        if not bad:
            out[name] = {str(k): v for k, v in options.items()}
    return out


def _safe_user() -> str:
    try:
        return getpass.getuser()
    except Exception:
        return "user"


def load_config(root: str | os.PathLike | None, *, kinds: Mapping[str, tuple[str, ...]] | None = None,
                environ: Mapping[str, str] | None = None, local_user: str | None = None,
                ssh_user: Callable[[str], str | None] | None = None) -> ComputeConfig:
    """Read the three layers for the project at `root` (None: the user layer only) and resolve."""
    layers, problems = load_layers(root, environ)
    return parse_config(layers, problems, kinds=kinds, environ=environ, local_user=local_user, ssh_user=ssh_user)
