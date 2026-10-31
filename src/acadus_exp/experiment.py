"""Experiment files, `.acadus/experiments/<id>.yaml`: reading, checking, and expanding them.

An experiment names a producer, the idea version it tests, a parameter grid and or list, seeds, a
target, a concurrency, and a budget. `load_experiment` reads one file and reports every problem
with the file, the experiment id, and the dotted field (a bad entry never hides the others, as in
`manifest.py`). `expand` turns the parameter sets into configurations in a fixed order, and
`planned_runs` multiplies them by the seeds. See `docs/experiments.md`.
"""
from __future__ import annotations

import difflib
import itertools
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .manifest import (IDEA_ID, KB_ID, Manifest, ParamError, Producer, ProducerTest, coerce_native, format_param,
                       kstr, resolve_params)
from .problems import Problem

EXPERIMENTS_RELPATH = Path(".acadus") / "experiments"
KEYS = ("id", "description", "producer", "tests", "params", "seeds", "target", "concurrency", "budget")
PARAMS_KEYS = ("grid", "list")
SEEDS_KEYS = ("count", "start")
BUDGET_KEYS = ("max_runs", "max_hours")
ID_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,99}")
MAX_CONFIGURATIONS = 1000
MAX_RUNS = 10_000
MAX_SEEDS = 1000
MAX_CONCURRENCY = 256
MAX_PROBLEMS_PER_FIELD = 10


@dataclass(frozen=True)
class Budget:
    max_runs: int
    max_hours: float | None = None

    def to_dict(self) -> dict:
        out: dict = {"max_runs": self.max_runs}
        if self.max_hours is not None:
            out["max_hours"] = self.max_hours
        return out


@dataclass(frozen=True)
class Experiment:
    id: str
    producer: str
    budget: Budget
    tests: tuple[ProducerTest, ...] = ()
    grid: Mapping[str, tuple] = field(default_factory=dict)
    entries: tuple[Mapping[str, Any], ...] = ()  # the `list` of the file
    seeds: tuple[int, ...] | None = None
    target: str | None = None
    concurrency: int = 1
    description: str | None = None

    def to_dict(self) -> dict:
        out: dict = {"id": self.id, "producer": self.producer, "concurrency": self.concurrency, "budget": self.budget.to_dict()}
        if self.description:
            out["description"] = self.description
        if self.tests:
            out["tests"] = [t.to_dict() for t in self.tests]
        if self.target:
            out["target"] = self.target
        if self.seeds is not None:
            out["seeds"] = list(self.seeds)
        params: dict = {}
        if self.grid:
            params["grid"] = {k: list(v) for k, v in self.grid.items()}
        if self.entries:
            params["list"] = [dict(e) for e in self.entries]
        if params:
            out["params"] = params
        return out


@dataclass
class Loaded:
    """What reading `<id>.yaml` gave: the experiment (None when it is unusable) and every problem."""

    id: str
    path: str
    exists: bool = True
    experiment: Experiment | None = None
    problems: list[Problem] = field(default_factory=list)

    @property
    def errors(self) -> list[Problem]:
        return [p for p in self.problems if p.is_error]

    @property
    def usable(self) -> bool:
        return self.experiment is not None and not self.errors


@dataclass(frozen=True)
class Configuration:
    """One parameter set. `params` holds every declared parameter (defaults filled in), `key` is
    `name=value` pairs sorted by name (`default` when the producer has no parameters), and `id` is the key
    reduced to letters, digits, and underscores, so a JSON selector can name it."""

    index: int
    key: str
    id: str
    params: Mapping[str, Any]


@dataclass(frozen=True)
class PlannedRun:
    """The run at position `index` of the plan (0-based): a configuration and a seed (None without seeds)."""

    index: int
    config: Configuration
    seed: int | None


# Paths ---------------------------------------------------------------------------------------

def experiments_dir(root: str | Path) -> Path:
    return Path(root) / EXPERIMENTS_RELPATH


def experiment_path(root: str | Path, experiment_id: str) -> Path:
    return experiments_dir(root) / f"{experiment_id}.yaml"


# Reading -------------------------------------------------------------------------------------

class _Ctx:
    def __init__(self, source: str, scope: str):
        self.source, self.scope = source, scope
        self.problems: list[Problem] = []

    def add(self, message: str, field_: str | None = None, severity: str = "error") -> None:
        self.problems.append(Problem(message, severity, self.source, self.scope, field_))


def _hint(name: str, known: tuple[str, ...] | list[str]) -> str:
    close = difflib.get_close_matches(name, list(known), n=1)
    return f" (did you mean '{close[0]}'?)" if close else ""


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _unknown_keys(raw: dict, known: tuple[str, ...], where: str, field_prefix: str, ctx: _Ctx) -> None:
    for key in raw:
        if key not in known:
            ctx.add(f"{where} has an unknown field '{kstr(key)}'{_hint(str(key), known)} (known: {', '.join(known)})", f"{field_prefix}{kstr(key)}".strip("."))


def _parse_tests(raw: Any, ctx: _Ctx) -> tuple[ProducerTest, ...]:
    if raw is None:
        return ()
    entries = raw if isinstance(raw, list) else [raw]
    tests: list[ProducerTest] = []
    for index, entry in enumerate(entries):
        field_ = f"tests[{index}]" if isinstance(raw, list) else "tests"
        where = f"'tests' entry {index}" if isinstance(raw, list) else "'tests'"
        if not isinstance(entry, dict):
            ctx.add(f"{where} must be a map with 'idea' and 'version' (and optionally 'kb')", field_)
            continue
        unknown = sorted(str(k) for k in entry if k not in ("idea", "version", "kb"))
        if unknown:
            ctx.add(f"{where} has unknown fields: {', '.join(unknown)} (known: idea, version, kb)", field_)
            continue
        idea = entry.get("idea")
        if not isinstance(idea, str):
            ctx.add(f"{where} is missing 'idea'", field_)
            continue
        if not IDEA_ID.fullmatch(idea):
            ctx.add(f"{where} has an invalid idea id: '{idea}' (expected idea-<words>-<6 characters>)", field_)
            continue
        version = entry.get("version")
        if version is None:
            ctx.add(f"{where} is missing 'version'", field_)
            continue
        if not _is_int(version) or version < 1:
            ctx.add(f"{where} has an invalid version: {kstr(version)} (expected a positive integer)", field_)
            continue
        kb = entry.get("kb")
        if kb is not None and (not isinstance(kb, str) or not KB_ID.fullmatch(kb)):
            ctx.add(f"{where} has an invalid kb id: {kstr(kb)} (expected kb- and 26 characters, as acadus-kb id prints it)", field_)
            continue
        test = ProducerTest(kb, idea, version)
        if test not in tests:
            tests.append(test)
    return tuple(tests)


def _parse_seeds(raw: Any, ctx: _Ctx) -> tuple[int, ...] | None:
    if raw is None:
        return None
    if isinstance(raw, dict):
        _unknown_keys(raw, SEEDS_KEYS, "'seeds'", "seeds.", ctx)
        if any(k not in SEEDS_KEYS for k in raw):
            return None
        count, start = raw.get("count"), raw.get("start", 0)
        if not _is_int(count) or count < 1:
            ctx.add(f"'seeds.count' must be a positive integer, got {kstr(count)}", "seeds.count")
            return None
        if not _is_int(start) or start < 0:
            ctx.add(f"'seeds.start' must be an integer of 0 or more, got {kstr(start)}", "seeds.start")
            return None
        if count > MAX_SEEDS:
            ctx.add(f"'seeds.count' is {count}; at most {MAX_SEEDS} are allowed", "seeds.count")
            return None
        return tuple(range(start, start + count))
    if isinstance(raw, list):
        if not raw:
            ctx.add("'seeds' is an empty list (leave it out to run each configuration once without a seed)", "seeds")
            return None
        seeds: list[int] = []
        for i, s in enumerate(raw):
            if not _is_int(s) or s < 0:
                ctx.add(f"'seeds[{i}]' must be an integer of 0 or more, got {kstr(s)}", f"seeds[{i}]")
                return None
            if s in seeds:
                ctx.add(f"'seeds[{i}]' repeats the seed {s}", f"seeds[{i}]")
                return None
            seeds.append(s)
        if len(seeds) > MAX_SEEDS:
            ctx.add(f"'seeds' lists {len(seeds)} seeds; at most {MAX_SEEDS} are allowed", "seeds")
            return None
        return tuple(seeds)
    ctx.add("'seeds' must be a list of integers or a map with 'count' and optionally 'start'", "seeds")
    return None


def _parse_budget(raw: Any, ctx: _Ctx) -> Budget | None:
    if raw is None:
        ctx.add("missing 'budget': give at least 'max_runs', the most runs one invocation starts", "budget")
        return None
    if not isinstance(raw, dict):
        ctx.add("'budget' must be a map with 'max_runs' and optionally 'max_hours'", "budget")
        return None
    _unknown_keys(raw, BUDGET_KEYS, "'budget'", "budget.", ctx)
    if any(k not in BUDGET_KEYS for k in raw):
        return None
    max_runs = raw.get("max_runs")
    if max_runs is None:
        ctx.add("'budget' is missing 'max_runs'", "budget.max_runs")
        return None
    if not _is_int(max_runs) or max_runs < 1:
        ctx.add(f"'budget.max_runs' must be a positive integer, got {kstr(max_runs)}", "budget.max_runs")
        return None
    hours = raw.get("max_hours")
    if hours is not None:
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not math.isfinite(hours) or hours <= 0:
            ctx.add(f"'budget.max_hours' must be a positive number, got {kstr(hours)}", "budget.max_hours")
            return None
        hours = float(hours)
    return Budget(max_runs, hours)


def _parse_params_block(raw: Any, ctx: _Ctx) -> tuple[dict[str, tuple], tuple[dict, ...]] | None:
    if raw is None:
        return {}, ()
    if not isinstance(raw, dict):
        ctx.add("'params' must be a map with 'grid' and or 'list'", "params")
        return None
    _unknown_keys(raw, PARAMS_KEYS, "'params'", "params.", ctx)
    if any(k not in PARAMS_KEYS for k in raw):
        return None
    grid: dict[str, tuple] = {}
    ok = True
    raw_grid = raw.get("grid")
    if raw_grid is not None:
        if not isinstance(raw_grid, dict) or not raw_grid:
            ctx.add("'params.grid' must be a non-empty map of parameter name to a list of values", "params.grid")
            ok = False
        else:
            for name, values in raw_grid.items():
                if not isinstance(name, str):
                    ctx.add(f"'params.grid' has a key that is not a name: {kstr(name)}", "params.grid")
                    ok = False
                elif not isinstance(values, list) or not values:
                    ctx.add(f"'params.grid.{name}' must be a non-empty list of values", f"params.grid.{name}")
                    ok = False
                else:
                    grid[name] = tuple(values)
    entries: list[dict] = []
    raw_list = raw.get("list")
    if raw_list is not None:
        if not isinstance(raw_list, list) or not raw_list:
            ctx.add("'params.list' must be a non-empty list of maps (parameter name to value)", "params.list")
            ok = False
        else:
            for i, entry in enumerate(raw_list):
                if not isinstance(entry, dict) or not all(isinstance(k, str) for k in entry):
                    ctx.add(f"'params.list[{i}]' must be a map of parameter name to value", f"params.list[{i}]")
                    ok = False
                else:
                    entries.append(dict(entry))
    if "grid" not in raw and "list" not in raw:
        ctx.add("'params' needs a 'grid' or a 'list' (leave 'params' out to run the declared defaults once)", "params")
        ok = False
    return (grid, tuple(entries)) if ok else None


def parse_experiment(text: str, source: str, file_id: str) -> Loaded:
    """Parses experiment text. Never raises: every failure becomes a problem. The producer's
    declarations are not consulted here (see `check_against`)."""
    loaded = Loaded(file_id, source)
    ctx = _Ctx(source, file_id)
    loaded.problems = ctx.problems
    try:
        doc = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError) as e:
        ctx.add(f"Failed to read the experiment: {e}")
        return loaded
    if not isinstance(doc, dict):
        ctx.add("Failed to read the experiment: the top level must be a mapping")
        return loaded
    _unknown_keys(doc, KEYS, "the experiment", "", ctx)
    failed = any(k not in KEYS for k in doc)

    exp_id = doc.get("id")
    if not isinstance(exp_id, str):
        ctx.add("missing 'id'", "id")
        failed = True
    elif not ID_PATTERN.fullmatch(exp_id):
        ctx.add(f"invalid id '{exp_id}' (letters, digits, '_' and '-', starting with a letter or digit, at most 100 characters)", "id")
        failed = True
    elif exp_id != file_id:
        ctx.add(f"the id '{exp_id}' must equal the file name '{file_id}.yaml'", "id")
        failed = True
    producer = doc.get("producer")
    if not isinstance(producer, str) or not producer:
        ctx.add("missing 'producer' (the id of a producer in the manifest)", "producer")
        failed = True
    target = doc.get("target")
    if "target" in doc and (not isinstance(target, str) or not target):
        ctx.add("'target' must be a non-empty string", "target")
        failed = True
    concurrency = doc.get("concurrency", 1)
    if not _is_int(concurrency) or concurrency < 1 or concurrency > MAX_CONCURRENCY:
        ctx.add(f"'concurrency' must be an integer from 1 to {MAX_CONCURRENCY}, got {kstr(concurrency)}", "concurrency")
        failed = True
    description = doc.get("description")
    if "description" in doc and not isinstance(description, str):
        ctx.add("'description' must be text", "description")
        failed = True
    tests_before = len(ctx.problems)
    tests = _parse_tests(doc.get("tests"), ctx)
    failed = failed or len(ctx.problems) > tests_before
    seeds_before = len(ctx.problems)
    seeds = _parse_seeds(doc.get("seeds"), ctx)
    failed = failed or len(ctx.problems) > seeds_before
    budget = _parse_budget(doc.get("budget"), ctx)
    failed = failed or budget is None
    params = _parse_params_block(doc.get("params"), ctx)
    failed = failed or params is None
    if failed or params is None or budget is None:
        return loaded
    grid, entries = params
    loaded.experiment = Experiment(file_id, producer, budget, tests, grid, entries, seeds, target, concurrency,
                                   description if isinstance(description, str) else None)
    return loaded


def load_experiment(root: str | Path, experiment_id: str, manifest: Manifest | None = None) -> Loaded:
    """Reads `.acadus/experiments/<id>.yaml`. With a manifest, the experiment is also checked against the
    producer it names. A missing file is `exists` False with one problem."""
    path = experiment_path(root, experiment_id)
    if not path.is_file():
        return Loaded(experiment_id, str(path), exists=False,
                      problems=[Problem(f"no experiment file at {path}", "error", str(path), experiment_id)])
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        return Loaded(experiment_id, str(path), problems=[Problem(f"Failed to read the experiment: {e}", "error", str(path), experiment_id)])
    loaded = parse_experiment(text, str(path), experiment_id)
    if manifest is not None and loaded.experiment is not None:
        loaded.problems.extend(check_against(loaded.experiment, manifest, str(path)))
    return loaded


def list_experiment_ids(root: str | Path) -> list[str]:
    directory = experiments_dir(root)
    if not directory.is_dir():
        return []
    return sorted(p.stem for p in directory.glob("*.yaml") if p.is_file() and not p.name.startswith("."))


# Checking against the producer ---------------------------------------------------------------

def _value_problems(producer: Producer, name: str, value: Any, where: str) -> str | None:
    decl = producer.params.get(name)
    if decl is None:
        declared = ", ".join(sorted(producer.params)) or "none"
        return f"{where}: unknown parameter '{name}' for producer '{producer.id}' (declared: {declared}){_hint(name, list(producer.params))}"
    try:
        coerced = coerce_native(decl.type, value)
    except ValueError as e:
        return f"{where}: parameter '{name}': {e}"
    if decl.choices is not None and coerced not in decl.choices:
        options = ", ".join(format_param(c) for c in decl.choices)
        return f"{where}: parameter '{name}': {format_param(coerced)} is not one of {options}"
    return None


def check_against(exp: Experiment, manifest: Manifest, source: str) -> list[Problem]:
    """Problems of `exp` that need the manifest: the producer, the parameter names, types, choices, and
    the configurations the grid and list expand to."""
    out: list[Problem] = []

    def add(message: str, field_: str | None, severity: str = "error") -> None:
        out.append(Problem(message, severity, source, exp.id, field_))

    producer = manifest.producer(exp.producer)
    if producer is None:
        known = ", ".join(p.id for p in manifest.producers) or "none"
        broken = [p.message for p in manifest.problems if p.scope == exp.producer and p.is_error]
        why = f" (it is declared but unusable: {'; '.join(broken)})" if broken else f" (producers: {known})"
        add(f"unknown producer '{exp.producer}'{why}", "producer")
        return out
    for name, values in exp.grid.items():
        count = 0
        for i, value in enumerate(values):
            message = _value_problems(producer, name, value, f"'params.grid.{name}[{i}]'")
            if message:
                count += 1
                if count <= MAX_PROBLEMS_PER_FIELD:
                    add(message, f"params.grid.{name}[{i}]")
                if name not in producer.params:
                    break
    for i, entry in enumerate(exp.entries):
        for name, value in entry.items():
            message = _value_problems(producer, name, value, f"'params.list[{i}]'")
            if message:
                add(message, f"params.list[{i}].{name}")
    if out:
        return out
    try:
        configs, dupes = _expand(exp, producer)
    except ParamError as e:
        for message in e.problems[:MAX_PROBLEMS_PER_FIELD]:
            add(message, "params")
        return out
    if len(configs) > MAX_CONFIGURATIONS:
        add(f"the parameters expand to {len(configs)} configurations; at most {MAX_CONFIGURATIONS} are allowed", "params")
    runs = len(configs) * len(exp.seeds or (None,))
    if runs > MAX_RUNS:
        add(f"the experiment plans {runs} runs; at most {MAX_RUNS} are allowed", "params")
    for key in dupes:
        add(f"the configuration '{key}' appears more than once and runs once", "params", "warning")
    if not out and runs > exp.budget.max_runs:
        add(f"the experiment plans {runs} runs and 'budget.max_runs' is {exp.budget.max_runs}: one invocation starts the first "
            f"{exp.budget.max_runs}, and running it again continues", "budget.max_runs", "warning")
    return out


# Expansion -----------------------------------------------------------------------------------

def config_key(params: Mapping[str, Any]) -> str:
    """`name=value` pairs sorted by name, joined with `,`; `default` when there are none."""
    if not params:
        return "default"
    return ",".join(f"{name}={format_param(params[name])}" for name in sorted(params))


def config_slug(key: str) -> str:
    return re.sub(r"[^A-Za-z0-9]+", "_", key).strip("_") or "default"


def _expand(exp: Experiment, producer: Producer) -> tuple[list[Configuration], list[str]]:
    """Configurations in order and the keys that repeated. Raises `ParamError` with every problem."""
    sets: list[tuple[str, dict]] = []
    if exp.grid:
        names = sorted(exp.grid)
        for combo in itertools.product(*(exp.grid[n] for n in names)):
            sets.append(("params.grid", dict(zip(names, combo, strict=True))))
    for i, entry in enumerate(exp.entries):
        sets.append((f"params.list[{i}]", dict(entry)))
    if not sets:
        sets.append(("params", {}))
    problems: list[str] = []
    seen: dict[str, Configuration] = {}
    slugs: set[str] = set()
    dupes: list[str] = []
    out: list[Configuration] = []
    for where, overrides in sets:
        try:
            values = dict(resolve_params(producer, overrides).values)
        except ParamError as e:
            problems.extend(f"{where}: {p}" for p in e.problems)
            continue
        key = config_key(values)
        if key in seen:
            if key not in dupes:
                dupes.append(key)
            continue
        slug = base = config_slug(key)
        n = 2
        while slug in slugs:
            slug = f"{base}_{n}"
            n += 1
        slugs.add(slug)
        config = Configuration(len(out), key, slug, values)
        seen[key] = config
        out.append(config)
    if problems:
        raise ParamError(problems)
    return out, dupes


def expand(exp: Experiment, producer: Producer) -> list[Configuration]:
    """The configurations of `exp`, in a fixed order.

    The grid comes first: its parameters sorted by name, the cartesian product with the last name varying
    fastest and the values in the order the file lists them. Then the `list` entries in file order. Every
    configuration has all of the producer's parameters (defaults filled in), and one that repeats an earlier
    configuration is dropped. Raises `ParamError` when a configuration does not fit the declarations."""
    return _expand(exp, producer)[0]


def planned_runs(exp: Experiment, configs: list[Configuration]) -> list[PlannedRun]:
    """Configuration by configuration, each with its seeds in the order listed (one run with no seed when
    the experiment has none), so a partial sweep holds complete configurations."""
    seeds: tuple[int | None, ...] = exp.seeds if exp.seeds is not None else (None,)
    out: list[PlannedRun] = []
    for config in configs:
        for seed in seeds:
            out.append(PlannedRun(len(out), config, seed))
    return out
