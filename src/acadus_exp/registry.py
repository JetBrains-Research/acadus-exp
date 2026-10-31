"""Discovery of runners, hosts, schedulers, environments, and trackers.

Built-in implementations come from `BUILTINS` and third-party ones from Python entry points in
five groups. An implementation is checked before use: it has to import, declare an `api_version`
equal to `interfaces.API_VERSION`, and offer the interface's operations. One that fails is recorded
with its reason and left out; discovery itself never raises, so a broken plugin cannot break the
command line. `doctor` reports the records.
"""
from __future__ import annotations

import importlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from importlib import metadata
from typing import Any

from .interfaces import API_VERSION, REQUIRED_OPERATIONS
from .problems import Problem

GROUPS: dict[str, str] = {
    "runner": "acadus_exp.runners",
    "host": "acadus_exp.hosts",
    "scheduler": "acadus_exp.schedulers",
    "environment": "acadus_exp.environments",
    "tracker": "acadus_exp.trackers",
}

# Built in to this package: interface to kind to "module:attribute". The `ssh` host, the `slurm`
# scheduler, and the other environments arrive with the pieces that need them.
BUILTINS: dict[str, dict[str, str]] = {
    "runner": {
        "python": "acadus_exp.runners:PythonRunner",
        "command": "acadus_exp.runners:CommandRunner",
    },
    "host": {
        "local": "acadus_exp.hosts.local:LocalHost",
        "ssh": "acadus_exp.hosts.ssh:SshHost",
    },
    "scheduler": {
        "direct": "acadus_exp.schedulers.direct:DirectScheduler",
        "slurm": "acadus_exp.schedulers.slurm:SlurmScheduler",
    },
    "environment": {
        "bare": "acadus_exp.environments.bare:BareEnvironment",
        "venv": "acadus_exp.environments.venv:VenvEnvironment",
        "uv": "acadus_exp.environments.uv:UvEnvironment",
        "conda": "acadus_exp.environments.conda:CondaEnvironment",
        "docker": "acadus_exp.environments.docker:DockerEnvironment",
        "podman": "acadus_exp.environments.podman:PodmanEnvironment",
        "apptainer": "acadus_exp.environments.apptainer:ApptainerEnvironment",
        "modules": "acadus_exp.environments.modules:ModulesEnvironment",
    },
    "tracker": {
        "mlflow": "acadus_exp.trackers.mlflow:MlflowTracker",
    },
}

OK = "ok"
INCOMPATIBLE = "incompatible"
BROKEN = "broken"
SHADOWED = "shadowed"


@dataclass
class Plugin:
    interface: str
    name: str
    value: str  # "module:attribute"
    source: str  # "builtin" or the distribution that registered the entry point
    status: str = OK
    reason: str | None = None
    obj: Any = None
    api_version: Any = None

    def to_dict(self) -> dict:
        out: dict = {"name": self.name, "value": self.value, "source": self.source, "status": self.status}
        if self.api_version is not None:
            out["api_version"] = self.api_version
        if self.reason:
            out["reason"] = self.reason
        return out


def _load_value(value: str) -> Any:
    module_name, _, attr = value.partition(":")
    obj: Any = importlib.import_module(module_name)
    for part in filter(None, attr.split(".")):
        obj = getattr(obj, part)
    return obj


def _check(plugin: Plugin, interface: str) -> None:
    obj = plugin.obj
    version = getattr(obj, "api_version", None)
    plugin.api_version = version
    if not isinstance(version, int) or isinstance(version, bool):
        plugin.status, plugin.reason = BROKEN, "declares no integer api_version"
        return
    if version != API_VERSION:
        plugin.status = INCOMPATIBLE
        plugin.reason = f"written for api_version {version}; this acadus-exp implements {API_VERSION}"
        return
    kind = getattr(obj, "kind", None)
    if kind is not None and kind != plugin.name:
        plugin.status, plugin.reason = BROKEN, f"its kind '{kind}' differs from the entry point name '{plugin.name}'"
        return
    missing = [op for op in REQUIRED_OPERATIONS[interface] if not callable(getattr(obj, op, None))]
    if missing:
        plugin.status, plugin.reason = BROKEN, f"lacks the operations: {', '.join(missing)}"


class Registry:
    def __init__(self) -> None:
        self.plugins: dict[str, list[Plugin]] = {name: [] for name in GROUPS}

    def _add(self, plugin: Plugin) -> None:
        self.plugins[plugin.interface].append(plugin)

    def available(self, interface: str) -> dict[str, Any]:
        """Kind to implementation, for the usable ones."""
        return {p.name: p.obj for p in self.plugins[interface] if p.status == OK}

    def kinds(self, interface: str) -> tuple[str, ...]:
        return tuple(self.available(interface))

    def get(self, interface: str, kind: str) -> Any:
        """The implementation of `kind`. Raises KeyError with a reason when it is missing or unusable."""
        for p in self.plugins[interface]:
            if p.name == kind:
                if p.status == OK:
                    return p.obj
                raise KeyError(f"{interface} '{kind}' is {p.status}: {p.reason}")
        raise KeyError(f"no {interface} named '{kind}' (available: {', '.join(self.kinds(interface)) or 'none'})")

    def problems(self) -> list[Problem]:
        out = []
        for interface, plugins in self.plugins.items():
            for p in plugins:
                if p.status != OK:
                    severity = "error" if p.source == "builtin" else "warning"
                    out.append(Problem(f"{interface} '{p.name}' ({p.source}) is {p.status}: {p.reason}", severity, None, p.name, GROUPS[interface]))
        return out

    def to_dict(self) -> dict:
        return {f"{interface}s": [p.to_dict() for p in plugins] for interface, plugins in self.plugins.items()}


def discover(entry_points: Callable[..., Iterable[Any]] | None = None, builtins: dict[str, dict[str, str]] | None = None) -> Registry:
    """Build the registry. `entry_points` has the signature of `importlib.metadata.entry_points`
    (called with `group=`); tests pass a fake."""
    entry_points = entry_points or metadata.entry_points
    builtins = BUILTINS if builtins is None else builtins
    registry = Registry()
    for interface, group in GROUPS.items():
        for name, value in builtins.get(interface, {}).items():
            plugin = Plugin(interface, name, value, "builtin")
            try:
                plugin.obj = _load_value(value)
            except Exception as e:  # a broken built-in is a bug, but it must not stop the command line
                plugin.status, plugin.reason = BROKEN, f"{type(e).__name__}: {e}"
            else:
                _check(plugin, interface)
            registry._add(plugin)
        try:
            eps = list(entry_points(group=group))
        except Exception as e:
            registry._add(Plugin(interface, "<entry points>", group, "importlib.metadata", BROKEN, f"cannot read entry points: {e}"))
            continue
        taken = {p.name: p for p in registry.plugins[interface]}
        for ep in sorted(eps, key=lambda e: (e.name, getattr(e, "value", ""))):
            dist = getattr(getattr(ep, "dist", None), "name", None) or "unknown"
            existing = taken.get(ep.name)
            if existing is not None:
                if existing.value == ep.value:
                    continue  # this package's own entry point for a built-in
                registry._add(Plugin(interface, ep.name, ep.value, dist, SHADOWED,
                                     f"the name is already taken by {existing.source}; the first registration is used"))
                continue
            plugin = Plugin(interface, ep.name, ep.value, dist)
            try:
                plugin.obj = ep.load()
            except BaseException as e:  # noqa: BLE001 - a plugin may even raise SystemExit on import
                if isinstance(e, KeyboardInterrupt):
                    raise
                plugin.status, plugin.reason = BROKEN, f"import failed: {type(e).__name__}: {e}"
            else:
                _check(plugin, interface)
            registry._add(plugin)
            taken[ep.name] = plugin
    return registry
