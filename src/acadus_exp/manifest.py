"""The project manifest, `.acadus/manifest.yaml`, versions 1 and 2, in one model.

Version 1 is defined by the Acadus plugin (`ArtifactManifestParser`). This reader accepts what
the plugin accepts, with the same defaults, and reports the same problems with the same
messages: a malformed entry is skipped and reported, and one typo never hides the rest.
Version 2 adds a `run:` block, declared `params`, and a default `target` to a producer.
"""
from __future__ import annotations

import difflib
import math
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .problems import Problem

MANIFEST_RELPATH = Path(".acadus") / "manifest.yaml"
SUPPORTED_VERSIONS = (1, 2)
BUILTIN_RUNNER_KINDS = ("python", "command")
PARAM_TYPES = ("int", "float", "str", "bool")
PARAMS_STYLES = ("args", "env", "both")
DEFAULT_PARAMS_STYLE = "both"
MAX_TESTS = 100

# The id patterns of acadus-kb, as in the plugin.
IDEA_ID = re.compile(r"idea-[a-z0-9-]+-[a-z2-7]{6}")
KB_ID = re.compile(r"kb-[0-9a-hjkmnp-tv-z]{26}")
PARAM_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
PRODUCER_ID = re.compile(r"[A-Za-z0-9_]+")


class ParamError(ValueError):
    """Parameter overrides that do not fit the declarations. `problems` lists each failure."""

    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


# ---------------------------------------------------------------------------------------------
# The model


@dataclass(frozen=True)
class ProducerTest:
    kb: str | None
    idea: str
    version: int

    def to_dict(self) -> dict:
        out: dict = {"idea": self.idea, "version": self.version}
        if self.kb:
            out["kb"] = self.kb
        return out


@dataclass(frozen=True)
class ArtifactDecl:
    id: str
    kind: str  # "figure" or "value"
    path: str
    selector: str | None = None
    format: str | None = None


@dataclass(frozen=True)
class ParamDecl:
    """A declared parameter. `required` means there is no default."""

    name: str
    type: str = "str"
    default: Any = None
    required: bool = False
    choices: tuple | None = None
    description: str | None = None


@dataclass(frozen=True)
class RunSpec:
    """How a producer runs. `options` holds the kind's fields.

    `python`: `script`, `interpreter` (default `project`), `args`.
    `command`: `argv` (a list) or `shell` (a string run with `bash -c`).
    A kind added by a runner plugin keeps its fields in `options` unchecked.
    """

    kind: str
    options: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"kind": self.kind, **{k: (list(v) if isinstance(v, tuple) else v) for k, v in self.options.items()}}


@dataclass(frozen=True)
class Producer:
    id: str
    run: RunSpec
    inputs: tuple[str, ...] = ()
    artifacts: tuple[ArtifactDecl, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    cwd: str | None = None
    tests: tuple[ProducerTest, ...] = ()
    params: Mapping[str, ParamDecl] = field(default_factory=dict)
    target: str | None = None
    params_style: str = DEFAULT_PARAMS_STYLE
    shorthand: bool = True  # declared with the v1 `script:` form

    # The v1 view of a Python producer, which the plugin's model exposes.
    @property
    def script(self) -> str | None:
        return self.run.options.get("script") if self.run.kind == "python" else None

    @property
    def interpreter(self) -> str:
        return self.run.options.get("interpreter", "project") if self.run.kind == "python" else "project"

    @property
    def args(self) -> tuple[str, ...]:
        return tuple(self.run.options.get("args", ())) if self.run.kind == "python" else ()


@dataclass
class Manifest:
    version: Any
    project: str | None
    producers: list[Producer]
    problems: list[Problem]
    path: str | None = None
    exists: bool = True

    def producer(self, producer_id: str) -> Producer | None:
        return next((p for p in self.producers if p.id == producer_id), None)


# ---------------------------------------------------------------------------------------------
# Helpers that mirror the plugin's Kotlin conversions


def kstr(value: Any) -> str:
    """`toString()` as Kotlin prints a value that SnakeYAML produced."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, list):
        return "[" + ", ".join(kstr(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{" + ", ".join(f"{kstr(k)}={kstr(v)}" for k, v in value.items()) + "}"
    return str(value)


def _string_list(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [x for x in raw if isinstance(x, str)]
    if isinstance(raw, str):
        return [raw]
    return []


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


class _Ctx:
    """Collects the problems of one parse."""

    def __init__(self, source: str):
        self.source = source
        self.problems: list[Problem] = []

    def add(self, message: str, *, scope: str | None = None, field_: str | None = None, severity: str = "error"):
        self.problems.append(Problem(message, severity, self.source, scope, field_))


# ---------------------------------------------------------------------------------------------
# v1 pieces, shared by both versions


def _parse_artifacts(raw: Any, pid: str, ctx: _Ctx) -> list[ArtifactDecl]:
    if not isinstance(raw, list):
        return []
    out: list[ArtifactDecl] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        kind_raw = entry.get("kind")
        kind_str = kind_raw.lower() if isinstance(kind_raw, str) else None
        if kind_str == "values":
            out.extend(_parse_values_shorthand(entry, pid, ctx))
            continue
        aid = entry.get("id")
        if not isinstance(aid, str):
            ctx.add(f"Artifact in producer '{pid}' missing 'id'", scope=pid, field_="artifacts")
            continue
        if kind_str not in ("figure", "value"):
            ctx.add(f"Artifact '{aid}' has invalid kind: {kstr(kind_raw)}", scope=pid, field_="artifacts")
            continue
        path = entry.get("path")
        if not isinstance(path, str):
            ctx.add(f"Artifact '{aid}' missing 'path'", scope=pid, field_="artifacts")
            continue
        out.append(ArtifactDecl(aid, kind_str, path, _opt_str(entry.get("selector")), _opt_str(entry.get("format"))))
    return out


def _opt_str(value: Any) -> str | None:
    return value if isinstance(value, str) else None


def _parse_values_shorthand(entry: dict, pid: str, ctx: _Ctx) -> list[ArtifactDecl]:
    path = entry.get("path")
    if not isinstance(path, str):
        ctx.add(f"'values' shorthand in producer '{pid}' missing 'path'", scope=pid, field_="artifacts")
        return []
    prefix_raw = entry.get("prefix")
    prefix = prefix_raw if isinstance(prefix_raw, str) else ""
    entries = entry.get("entries")
    if not isinstance(entries, dict):
        ctx.add(f"'values' shorthand in producer '{pid}' missing 'entries'", scope=pid, field_="artifacts")
        return []
    out = []
    for key, val in entries.items():
        if key is None or not isinstance(val, dict):
            continue
        out.append(ArtifactDecl(f"{prefix}{kstr(key)}", "value", path, _opt_str(val.get("selector")), _opt_str(val.get("format"))))
    return out


def _parse_values_block(raw: Any, pid: str, ctx: _Ctx) -> list[ArtifactDecl]:
    if not isinstance(raw, dict):
        return []
    path = raw.get("path")
    if not isinstance(path, str):
        ctx.add(f"'values' block in producer '{pid}' missing 'path'", scope=pid, field_="values")
        return []
    entries = raw.get("artifacts")
    if not isinstance(entries, list):
        return []
    out = []
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        eid = entry.get("id")
        if not isinstance(eid, str):
            ctx.add(f"Artifact in 'values' block of producer '{pid}' missing 'id'", scope=pid, field_="values")
            continue
        out.append(ArtifactDecl(eid, "value", path, _opt_str(entry.get("selector")), _opt_str(entry.get("format"))))
    return out


def _parse_tests(raw: Any, pid: str, ctx: _Ctx) -> list[ProducerTest]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        ctx.add(f"'tests' in producer '{pid}' must be a list", scope=pid, field_="tests")
        return []
    tests: list[ProducerTest] = []
    for index, entry in enumerate(raw):
        where = f"'tests' entry {index} of producer '{pid}'"
        field_ = f"tests[{index}]"
        if not isinstance(entry, dict):
            ctx.add(f"{where} is not a map", scope=pid, field_=field_)
            continue
        idea = entry.get("idea")
        if not isinstance(idea, str):
            ctx.add(f"{where} missing 'idea'", scope=pid, field_=field_)
            continue
        if not IDEA_ID.fullmatch(idea):
            ctx.add(f"{where} has an invalid idea id: '{idea}' (expected idea-<words>-<6 characters>)", scope=pid, field_=field_)
            continue
        version_raw = entry.get("version")
        if version_raw is None:
            ctx.add(f"{where} missing 'version'", scope=pid, field_=field_)
            continue
        if not _is_int(version_raw) or version_raw < 1:
            ctx.add(f"{where} has an invalid version: {kstr(version_raw)} (expected a positive integer)", scope=pid, field_=field_)
            continue
        kb_raw = entry.get("kb")
        if kb_raw is not None and (not isinstance(kb_raw, str) or not KB_ID.fullmatch(kb_raw)):
            ctx.add(f"{where} has an invalid kb id: {kstr(kb_raw)} (expected kb- and 26 characters, as acadus-kb id prints it)", scope=pid, field_=field_)
            continue
        test = ProducerTest(kb_raw, idea, version_raw)
        if test not in tests:
            tests.append(test)
    if len(tests) > MAX_TESTS:
        ctx.add(f"Producer '{pid}' declares {len(tests)} 'tests' entries; at most {MAX_TESTS} are used", scope=pid, field_="tests")
        return tests[:MAX_TESTS]
    return tests


def _parse_env(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    return {kstr(k): kstr(v) for k, v in raw.items()}


# ---------------------------------------------------------------------------------------------
# v2 pieces


def coerce_native(type_: str, value: Any) -> Any:
    """A YAML value as a parameter of `type_`. Raises ValueError with the reason."""
    if type_ == "int":
        if _is_int(value):
            return value
    elif type_ == "float":
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            if not math.isfinite(value):
                raise ValueError("must be a finite number")
            return float(value)
    elif type_ == "str":
        if isinstance(value, str):
            return value
    elif type_ == "bool":
        if isinstance(value, bool):
            return value
    raise ValueError(f"{kstr(value)!r} is not a valid {type_}" + (" (quote it to keep it a string)" if type_ == "str" else ""))


_TRUE = {"true", "yes", "1", "on", "y", "t"}
_FALSE = {"false", "no", "0", "off", "n", "f"}


def coerce_text(type_: str, text: str) -> Any:
    """A command-line string as a parameter of `type_`. Raises ValueError with the reason."""
    s = text.strip()
    if type_ == "int":
        try:
            return int(s)
        except ValueError:
            raise ValueError(f"{text!r} is not an int") from None
    if type_ == "float":
        try:
            value = float(s)
        except ValueError:
            raise ValueError(f"{text!r} is not a float") from None
        if not math.isfinite(value):
            raise ValueError(f"{text!r} is not a finite float")
        return value
    if type_ == "bool":
        low = s.lower()
        if low in _TRUE:
            return True
        if low in _FALSE:
            return False
        raise ValueError(f"{text!r} is not a bool (use true or false)")
    return text


def format_param(value: Any) -> str:
    """The text form of a parameter value on a command line or in the environment."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value) if not isinstance(value, float) else repr(value)


def _parse_param(name: Any, raw: Any, pid: str, ctx: _Ctx) -> ParamDecl | None:
    where = f"Parameter '{kstr(name)}' of producer '{pid}'"
    field_ = f"params.{kstr(name)}"
    if not isinstance(name, str) or not PARAM_NAME.fullmatch(name):
        ctx.add(f"{where} has an invalid name (letters, digits, and underscores, not starting with a digit)", scope=pid, field_=field_)
        return None
    if not isinstance(raw, dict):
        # A bare value is the default: `lr: 0.1`.
        raw = {"default": raw}
    unknown = sorted(str(k) for k in raw if k not in ("default", "type", "choices", "description"))
    if unknown:
        ctx.add(f"{where} has unknown fields: {', '.join(unknown)} (known: default, type, choices, description)", scope=pid, field_=field_)
        return None
    has_default = "default" in raw
    default = raw.get("default")
    type_raw = raw.get("type")
    if type_raw is None:
        if default is None:
            type_ = "str"
        elif isinstance(default, bool):
            type_ = "bool"
        elif isinstance(default, int):
            type_ = "int"
        elif isinstance(default, float):
            type_ = "float"
        else:
            type_ = "str"
    elif isinstance(type_raw, str) and type_raw in PARAM_TYPES:
        type_ = type_raw
    else:
        ctx.add(f"{where} has an invalid type: {kstr(type_raw)} (expected one of {', '.join(PARAM_TYPES)})", scope=pid, field_=field_ + ".type")
        return None
    choices = None
    if "choices" in raw:
        raw_choices = raw["choices"]
        if not isinstance(raw_choices, list) or not raw_choices:
            ctx.add(f"{where} has 'choices' that is not a non-empty list", scope=pid, field_=field_ + ".choices")
            return None
        try:
            choices = tuple(coerce_native(type_, c) for c in raw_choices)
        except ValueError as e:
            ctx.add(f"{where} has an invalid choice: {e}", scope=pid, field_=field_ + ".choices")
            return None
    if has_default and default is not None:
        try:
            default = coerce_native(type_, default)
        except ValueError as e:
            ctx.add(f"{where} has an invalid default: {e}", scope=pid, field_=field_ + ".default")
            return None
        if choices is not None and default not in choices:
            ctx.add(f"{where} has a default {format_param(default)} that is not one of its choices", scope=pid, field_=field_ + ".default")
            return None
    required = not has_default or default is None
    description = raw.get("description")
    return ParamDecl(name, type_, None if required else default, required, choices, description if isinstance(description, str) else None)


def _parse_params(raw: Any, pid: str, ctx: _Ctx) -> dict[str, ParamDecl] | None:
    """The declared parameters, or None when any declaration is unusable (the producer is skipped)."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        ctx.add(f"'params' in producer '{pid}' must be a map", scope=pid, field_="params")
        return None
    out: dict[str, ParamDecl] = {}
    ok = True
    for name, decl in raw.items():
        parsed = _parse_param(name, decl, pid, ctx)
        if parsed is None:
            ok = False
        else:
            out[parsed.name] = parsed
    return out if ok else None


def _hint(name: str, known: tuple[str, ...]) -> str:
    close = difflib.get_close_matches(name, known, n=1)
    return f" (did you mean '{close[0]}'?)" if close else ""


def _parse_run(raw: Any, pid: str, ctx: _Ctx, runner_kinds: tuple[str, ...]) -> RunSpec | None:
    if not isinstance(raw, dict):
        ctx.add(f"'run' in producer '{pid}' must be a map", scope=pid, field_="run")
        return None
    kind = raw.get("kind")
    if not isinstance(kind, str):
        ctx.add(f"'run' in producer '{pid}' missing 'kind'", scope=pid, field_="run.kind")
        return None
    if kind not in runner_kinds:
        ctx.add(f"'run' in producer '{pid}' has unknown kind '{kind}' (expected one of {', '.join(runner_kinds)})", scope=pid, field_="run.kind")
        return None
    rest = {str(k): v for k, v in raw.items() if k != "kind"}
    if kind == "python":
        return _parse_python_run(rest, pid, ctx)
    if kind == "command":
        return _parse_command_run(rest, pid, ctx)
    return RunSpec(kind, rest)  # a runner plugin's kind: its fields are its own


def _check_fields(rest: dict, known: tuple[str, ...], kind: str, pid: str, ctx: _Ctx) -> bool:
    ok = True
    for key in rest:
        if key not in known:
            ctx.add(f"'run' in producer '{pid}' has unknown field '{key}' for kind '{kind}'{_hint(key, known)}", scope=pid, field_=f"run.{key}")
            ok = False
    return ok


def _strict_str_list(value: Any, what: str, pid: str, field_: str, ctx: _Ctx) -> list[str] | None:
    if not isinstance(value, list) or not all(isinstance(x, str) for x in value):
        ctx.add(f"'{what}' in producer '{pid}' must be a list of strings", scope=pid, field_=field_)
        return None
    return list(value)


def _parse_python_run(rest: dict, pid: str, ctx: _Ctx) -> RunSpec | None:
    if not _check_fields(rest, ("script", "interpreter", "args"), "python", pid, ctx):
        return None
    script = rest.get("script")
    if not isinstance(script, str) or not script:
        ctx.add(f"'run' in producer '{pid}' missing 'script'", scope=pid, field_="run.script")
        return None
    interpreter = rest.get("interpreter", "project")
    if not isinstance(interpreter, str) or not interpreter:
        ctx.add(f"'interpreter' in 'run' of producer '{pid}' must be a string", scope=pid, field_="run.interpreter")
        return None
    args = _strict_str_list(rest.get("args", []), "args in 'run'", pid, "run.args", ctx)
    if args is None:
        return None
    return RunSpec("python", {"script": script, "interpreter": interpreter, "args": tuple(args)})


def _parse_command_run(rest: dict, pid: str, ctx: _Ctx) -> RunSpec | None:
    if not _check_fields(rest, ("argv", "shell"), "command", pid, ctx):
        return None
    if ("argv" in rest) == ("shell" in rest):
        ctx.add(f"'run' of kind 'command' in producer '{pid}' needs exactly one of 'argv' and 'shell'", scope=pid, field_="run")
        return None
    if "argv" in rest:
        argv = _strict_str_list(rest["argv"], "argv in 'run'", pid, "run.argv", ctx)
        if argv is None:
            return None
        if not argv or not argv[0]:
            ctx.add(f"'argv' in 'run' of producer '{pid}' must not be empty", scope=pid, field_="run.argv")
            return None
        return RunSpec("command", {"argv": tuple(argv)})
    shell = rest["shell"]
    if not isinstance(shell, str) or not shell.strip():
        ctx.add(f"'shell' in 'run' of producer '{pid}' must be a non-empty string", scope=pid, field_="run.shell")
        return None
    return RunSpec("command", {"shell": shell})


def _parse_producer_v2(map_: dict, pid: str, ctx: _Ctx, runner_kinds: tuple[str, ...]) -> Producer | None:
    has_script = "script" in map_
    has_run = "run" in map_
    if has_script and has_run:
        ctx.add(f"Producer '{pid}' has both 'script' and 'run'; use one (script: is shorthand for run: {{kind: python, script: ...}})", scope=pid, field_="run")
        return None
    if has_run:
        for key in ("interpreter", "args"):
            if key in map_:
                ctx.add(f"Producer '{pid}': '{key}' belongs inside 'run' when 'run' is given", scope=pid, field_=key)
                return None
        run = _parse_run(map_["run"], pid, ctx, runner_kinds)
        shorthand = False
    elif has_script:
        script = map_["script"]
        if not isinstance(script, str):
            ctx.add(f"Producer '{pid}' missing 'script'", scope=pid, field_="script")
            return None
        interpreter = map_.get("interpreter")
        run = RunSpec("python", {
            "script": script,
            "interpreter": interpreter if isinstance(interpreter, str) else "project",
            "args": tuple(_string_list(map_.get("args"))),
        })
        shorthand = True
    else:
        ctx.add(f"Producer '{pid}' missing 'script' or 'run'", scope=pid, field_="run")
        return None
    if run is None:
        return None
    params = _parse_params(map_.get("params"), pid, ctx)
    if params is None:
        return None
    target = map_.get("target")
    if "target" in map_ and (not isinstance(target, str) or not target):
        ctx.add(f"'target' in producer '{pid}' must be a non-empty string", scope=pid, field_="target")
        return None
    style = map_.get("params_style", DEFAULT_PARAMS_STYLE)
    if style not in PARAMS_STYLES:
        ctx.add(f"'params_style' in producer '{pid}' has invalid value: {kstr(style)} (expected one of {', '.join(PARAMS_STYLES)})", scope=pid, field_="params_style")
        return None
    if not PRODUCER_ID.fullmatch(pid):
        ctx.add(f"Producer id '{pid}' has characters other than letters, digits, and underscores", severity="warning", scope=pid, field_="id")
    return _finish(map_, pid, ctx, run, params, target, style, shorthand)


def _finish(map_, pid, ctx, run, params, target, style, shorthand) -> Producer:
    artifacts = _parse_artifacts(map_.get("artifacts"), pid, ctx) + _parse_values_block(map_.get("values"), pid, ctx)
    cwd = map_.get("cwd")
    return Producer(
        id=pid,
        run=run,
        inputs=tuple(_string_list(map_.get("inputs"))),
        artifacts=tuple(artifacts),
        env=_parse_env(map_.get("env")),
        cwd=cwd if isinstance(cwd, str) else None,
        tests=tuple(_parse_tests(map_.get("tests"), pid, ctx)),
        params=params,
        target=target,
        params_style=style,
        shorthand=shorthand,
    )


def _parse_producer_v1(map_: dict, pid: str, ctx: _Ctx) -> Producer | None:
    script = map_.get("script")
    if not isinstance(script, str):
        ctx.add(f"Producer '{pid}' missing 'script'", scope=pid, field_="script")
        return None
    interpreter = map_.get("interpreter")
    run = RunSpec("python", {
        "script": script,
        "interpreter": interpreter if isinstance(interpreter, str) else "project",
        "args": tuple(_string_list(map_.get("args"))),
    })
    return _finish(map_, pid, ctx, run, {}, None, DEFAULT_PARAMS_STYLE, True)


# ---------------------------------------------------------------------------------------------
# Entry points


def parse_manifest_text(text: str, source: str = "manifest.yaml", runner_kinds: tuple[str, ...] | None = None) -> Manifest:
    """Parse manifest text. Never raises: every failure becomes a problem.

    `runner_kinds` lists the accepted `run.kind` values (the registry's runners); the default
    is the built-in `python` and `command`.
    """
    kinds = tuple(runner_kinds) if runner_kinds else BUILTIN_RUNNER_KINDS
    ctx = _Ctx(source)
    try:
        doc = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError) as e:
        ctx.add(f"Failed to read manifest: {e}")
        return Manifest(None, None, [], ctx.problems, source)
    if doc is None:
        return Manifest(None, None, [], ctx.problems, source)
    if not isinstance(doc, dict):
        ctx.add("Failed to read manifest: the top level must be a mapping")
        return Manifest(None, None, [], ctx.problems, source)

    version = doc.get("version")
    is_v1 = type(version) in (int, float) and version == 1
    is_v2 = type(version) is int and version == 2
    if not (is_v1 or is_v2):
        ctx.add(f"Unsupported manifest version: {kstr(version)}", field_="version")
    project = doc.get("project")
    manifest = Manifest(2 if is_v2 else version, project if isinstance(project, str) else None, [], ctx.problems, source)

    entries = doc.get("producers")
    if not isinstance(entries, list):
        return manifest
    by_id: dict[str, Producer] = {}
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict):
            ctx.add(f"Producer at index {index} is not a map", scope=f"producers[{index}]")
            continue
        pid = entry.get("id")
        if not isinstance(pid, str):
            ctx.add(f"Producer at index {index} missing 'id'", scope=f"producers[{index}]", field_="id")
            continue
        producer = _parse_producer_v2(entry, pid, ctx, kinds) if is_v2 else _parse_producer_v1(entry, pid, ctx)
        if producer is None:
            continue
        if pid in by_id:
            ctx.add(f"Duplicate producer id: '{pid}'", scope=pid, field_="id")
        by_id[pid] = producer  # the later declaration wins, in the first one's position, as in the plugin
    manifest.producers = list(by_id.values())

    seen: set[str] = set()
    for producer in manifest.producers:
        for art in producer.artifacts:
            if art.id in seen:
                ctx.add(f"Duplicate artifact id: '{art.id}'", scope=producer.id, field_="artifacts")
            seen.add(art.id)
    return manifest


def manifest_path(root: str | os.PathLike) -> Path:
    return Path(root) / MANIFEST_RELPATH


def load_manifest(root: str | os.PathLike, runner_kinds: tuple[str, ...] | None = None) -> Manifest:
    """Load `<root>/.acadus/manifest.yaml`. A missing file is an empty manifest with `exists` False."""
    path = manifest_path(root)
    if not path.is_file():
        return Manifest(None, None, [], [], str(path), exists=False)
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return Manifest(None, None, [], [Problem(f"Failed to read manifest: {e}", "error", str(path))], str(path))
    return parse_manifest_text(text, str(path), runner_kinds)


# ---------------------------------------------------------------------------------------------
# Migration

_VERSION_LINE = re.compile(r"^(version[ \t]*:[ \t]*)(1(?:\.0)?)([ \t]*(?:#.*)?)$", re.MULTILINE)


class MigrationError(ValueError):
    """The manifest cannot be migrated."""


@dataclass
class Migration:
    text: str
    changed: bool
    from_version: Any
    problems: list[Problem]


def migrate_v1_to_v2(text: str, source: str = "manifest.yaml") -> Migration:
    """Rewrite a version 1 manifest as version 2.

    Version 2 is a superset: every v1 field keeps its meaning and `script:` stays valid
    shorthand. The migration therefore changes the `version:` line and nothing else, so comments,
    key order, quoting, and layout stay byte for byte. A version 2 manifest is returned unchanged.
    """
    parsed = parse_manifest_text(text, source)
    if type(parsed.version) is int and parsed.version == 2:
        return Migration(text, False, 2, parsed.problems)
    if not (type(parsed.version) in (int, float) and parsed.version == 1):
        raise MigrationError(f"cannot migrate a manifest with version {kstr(parsed.version)}; only version 1 is supported")
    matches = list(_VERSION_LINE.finditer(text))
    if len(matches) != 1:
        raise MigrationError("cannot find a single top-level 'version: 1' line to rewrite; change it to 'version: 2' by hand")
    m = matches[0]
    new = text[: m.start()] + m.group(1) + "2" + m.group(3) + text[m.end():]
    return Migration(new, True, 1, parsed.problems)


# ---------------------------------------------------------------------------------------------
# Parameters


@dataclass(frozen=True)
class ResolvedParams:
    """Parameter values by name in canonical (sorted) order, and where each came from."""

    values: Mapping[str, Any]
    sources: Mapping[str, str]

    def as_strings(self) -> dict[str, str]:
        return {k: format_param(v) for k, v in self.values.items()}

    def to_dict(self) -> dict:
        return dict(self.values)


def resolve_params(producer: Producer, overrides: Mapping[str, Any] | None = None) -> ResolvedParams:
    """Resolve a producer's declared parameters against `overrides` (from `--param k=v`).

    Strings are coerced to the declared type; other values must already fit it. Unknown names,
    values of the wrong type, values outside `choices`, and a required parameter without a value
    are all reported together in one `ParamError`. The result is sorted by name, so the same
    inputs always give the same command line and the same record.
    """
    overrides = dict(overrides or {})
    problems: list[str] = []
    for name in sorted(overrides):
        if name not in producer.params:
            declared = ", ".join(sorted(producer.params)) or "none"
            problems.append(f"Unknown parameter '{name}' for producer '{producer.id}' (declared: {declared})")
    values: dict[str, Any] = {}
    sources: dict[str, str] = {}
    for name in sorted(producer.params):
        decl = producer.params[name]
        if name in overrides:
            raw = overrides[name]
            try:
                value = coerce_text(decl.type, raw) if isinstance(raw, str) else coerce_native(decl.type, raw)
            except ValueError as e:
                problems.append(f"Parameter '{name}' of producer '{producer.id}': {e}")
                continue
            if decl.choices is not None and value not in decl.choices:
                options = ", ".join(format_param(c) for c in decl.choices)
                problems.append(f"Parameter '{name}' of producer '{producer.id}': {format_param(value)} is not one of {options}")
                continue
            values[name], sources[name] = value, "override"
        elif decl.required:
            problems.append(f"Parameter '{name}' of producer '{producer.id}' has no default and needs a value (--param {name}=...)")
        else:
            values[name], sources[name] = decl.default, "default"
    if problems:
        raise ParamError(problems)
    return ResolvedParams(values, sources)
