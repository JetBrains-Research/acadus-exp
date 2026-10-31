"""The built-in runners: `python` and `command`.

A runner turns a producer and its resolved parameters into a `Command`. Parameters reach the
command as `--name value` arguments after the producer's own arguments, as environment variables
`ACADUS_PARAM_<NAME>` (the name upper-cased), or both, by the producer's `params_style`
(`both` by default). A value prints as `true` or `false` for a bool and as Python's `repr` for a float.

`both` is the default because the environment variables cost nothing: a script that does not
read them is unaffected, and the artifact helper can record them. The arguments, however, break a script that
does not parse them. A producer whose script reads only the environment sets `params_style: env`; one that
parses arguments and wants a clean environment sets `params_style: args`.
"""
from __future__ import annotations

from collections.abc import Mapping
from typing import Any, ClassVar

from .interfaces import API_VERSION, AcadusExpPluginError, Command
from .manifest import format_param

PARAM_ENV_PREFIX = "ACADUS_PARAM_"


def param_env(params: Mapping[str, Any]) -> dict[str, str]:
    return {f"{PARAM_ENV_PREFIX}{name.upper()}": format_param(value) for name, value in params.items()}


def param_args(params: Mapping[str, Any]) -> list[str]:
    out: list[str] = []
    for name, value in params.items():
        out += [f"--{name}", format_param(value)]
    return out


def _env_and_args(producer: Any, params: Mapping[str, Any]) -> tuple[dict[str, str], list[str]]:
    style = getattr(producer, "params_style", "both")
    env = dict(producer.env)
    extra: list[str] = []
    if style in ("env", "both"):
        env.update(param_env(params))
    if style in ("args", "both"):
        extra = param_args(params)
    return env, extra


class PythonRunner:
    """Runs `<interpreter> <script> <args...> <params...>`; `project` means `project_python`."""

    kind: ClassVar[str] = "python"
    api_version: ClassVar[int] = API_VERSION

    def command(self, producer: Any, params: Mapping[str, Any], *, project_python: str = "python3") -> Command:
        opts = producer.run.options
        script = opts.get("script")
        if not script:
            raise AcadusExpPluginError(f"Producer '{producer.id}' has no script")
        interpreter = opts.get("interpreter", "project")
        python = project_python if interpreter == "project" else interpreter
        env, extra = _env_and_args(producer, params)
        argv = (python, script, *opts.get("args", ()), *extra)
        return Command(argv, env, producer.cwd, (script,))


class CommandRunner:
    """Runs `argv` as given, or a `shell` string through `bash -c`.

    With `shell`, parameter arguments become positional parameters of the shell string
    (`"$@"`), after a fixed `$0` of `acadus`.
    """

    kind: ClassVar[str] = "command"
    api_version: ClassVar[int] = API_VERSION

    def command(self, producer: Any, params: Mapping[str, Any], *, project_python: str = "python3") -> Command:
        opts = producer.run.options
        env, extra = _env_and_args(producer, params)
        if "argv" in opts:
            argv = (*opts["argv"], *extra)
        elif "shell" in opts:
            argv = ("bash", "-c", opts["shell"], "acadus", *extra)
        else:
            raise AcadusExpPluginError(f"Producer '{producer.id}' has neither argv nor shell")
        return Command(argv, env, producer.cwd, ())
