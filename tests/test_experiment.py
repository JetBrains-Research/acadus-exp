import json
import textwrap

import pytest
import yaml

from acadus_exp import experiment as ex
from acadus_exp import manifest, runformat

IDEA = "idea-trust-probe-abcdef"
KB = "kb-" + "0" * 26

MANIFEST = """\
    version: 2
    producers:
      - id: train
        run: {kind: python, script: train.py}
        params:
          lr: {default: 0.1, type: float}
          depth: {default: 2, type: int}
          opt: {default: adam, choices: [adam, sgd]}
        artifacts:
          - {id: acc, kind: value, path: out.json, selector: "$.acc"}
      - id: plain
        run: {kind: python, script: train.py}
      - id: need
        run: {kind: python, script: train.py}
        params:
          n: {type: int}
"""


@pytest.fixture
def mf():
    return manifest.parse_manifest_text(textwrap.dedent(MANIFEST))


def load(text, mf=None, file_id="e"):
    loaded = ex.parse_experiment(textwrap.dedent(text), "e.yaml", file_id)
    if mf is not None and loaded.experiment is not None:
        loaded.problems.extend(ex.check_against(loaded.experiment, mf, "e.yaml"))
    return loaded


def messages(loaded):
    return [p.message for p in loaded.problems]


def configs(text, mf):
    loaded = load(text, mf)
    assert loaded.usable, messages(loaded)
    return ex.expand(loaded.experiment, mf.producer(loaded.experiment.producer))


BASE = "id: e\nproducer: train\nbudget: {max_runs: 100}\n"


def test_grid_expands_sorted_names_last_fastest(mf):
    cs = configs(BASE + "params:\n  grid: {lr: [0.1, 0.01], depth: [2, 4]}\n", mf)
    assert [c.key for c in cs] == [
        "depth=2,lr=0.1,opt=adam", "depth=2,lr=0.01,opt=adam", "depth=4,lr=0.1,opt=adam", "depth=4,lr=0.01,opt=adam"]
    assert [c.index for c in cs] == [0, 1, 2, 3]
    assert cs[0].params == {"depth": 2, "lr": 0.1, "opt": "adam"}
    assert cs[0].id == "depth_2_lr_0_1_opt_adam"


def test_list_follows_grid_and_defaults_fill_in(mf):
    cs = configs(BASE + "params:\n  grid: {depth: [2, 4]}\n  list:\n    - {lr: 0.5}\n    - {lr: 0.5, depth: 2, opt: sgd}\n", mf)
    assert [c.key for c in cs] == ["depth=2,lr=0.1,opt=adam", "depth=4,lr=0.1,opt=adam", "depth=2,lr=0.5,opt=adam", "depth=2,lr=0.5,opt=sgd"]


def test_duplicate_configurations_run_once_with_a_warning(mf):
    loaded = load(BASE + "params:\n  list: [{lr: 0.1}, {lr: 0.1, depth: 2}]\n", mf)
    assert loaded.usable
    assert any("appears more than once" in p.message and p.severity == "warning" for p in loaded.problems)
    assert len(ex.expand(loaded.experiment, mf.producer("train"))) == 1


def test_no_params_runs_the_defaults_once_and_none_declared_is_default(mf):
    assert [c.key for c in configs(BASE, mf)] == ["depth=2,lr=0.1,opt=adam"]
    assert [c.key for c in configs("id: e\nproducer: plain\nbudget: {max_runs: 1}\n", mf)] == ["default"]


def test_int_value_for_a_float_parameter_is_coerced(mf):
    cs = configs(BASE + "params: {grid: {lr: [1, 2]}}\n", mf)
    assert cs[0].params["lr"] == 1.0 and isinstance(cs[0].params["lr"], float)


def test_seed_forms_and_run_order(mf):
    a = load(BASE + "seeds: [3, 1, 2]\n").experiment
    b = load(BASE + "seeds: {count: 3, start: 10}\n").experiment
    c = load(BASE + "seeds: {count: 2}\n").experiment
    assert a.seeds == (3, 1, 2) and b.seeds == (10, 11, 12) and c.seeds == (0, 1)
    d = load(BASE).experiment
    assert d.seeds is None
    cs = configs(BASE + "params: {grid: {depth: [2, 4]}}\nseeds: [0, 1]\n", mf)
    exp = load(BASE + "params: {grid: {depth: [2, 4]}}\nseeds: [0, 1]\n").experiment
    runs = ex.planned_runs(exp, cs)
    assert [(r.config.params["depth"], r.seed) for r in runs] == [(2, 0), (2, 1), (4, 0), (4, 1)]
    assert [r.index for r in runs] == [0, 1, 2, 3]
    assert [r.seed for r in ex.planned_runs(d, cs)] == [None, None]


def test_expansion_is_deterministic(mf):
    text = BASE + "params:\n  grid: {opt: [sgd, adam], lr: [0.3, 0.1], depth: [4, 2]}\n"
    assert [c.key for c in configs(text, mf)] == [c.key for c in configs(text, mf)]
    assert configs(text, mf)[0].key == "depth=4,lr=0.3,opt=sgd"


@pytest.mark.parametrize("text,fragment,field", [
    ("id: e\nbudget: {max_runs: 1}\n", "missing 'producer'", "producer"),
    ("id: e\nproducer: train\n", "missing 'budget'", "budget"),
    ("id: e\nproducer: train\nbudget: {}\n", "missing 'max_runs'", "budget.max_runs"),
    ("id: e\nproducer: train\nbudget: {max_runs: 0}\n", "positive integer", "budget.max_runs"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1, max_hours: 0}\n", "positive number", "budget.max_hours"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1, max_run: 3}\n", "did you mean 'max_runs'", "budget.max_run"),
    ("id: other\nproducer: train\nbudget: {max_runs: 1}\n", "must equal the file name 'e.yaml'", "id"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1}\nconcurrency: 0\n", "'concurrency'", "concurrency"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1}\nseeds: []\n", "empty list", "seeds"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1}\nseeds: [1, 1]\n", "repeats the seed 1", "seeds[1]"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1}\nseeds: {count: 0}\n", "seeds.count", "seeds.count"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1}\nseeds: {cnt: 2}\n", "unknown field", "seeds.cnt"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1}\nparams: {grid: {lr: []}}\n", "non-empty list", "params.grid.lr"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1}\nparams: {grd: {lr: [1]}}\n", "did you mean 'grid'", "params.grd"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1}\nparams: {}\n", "needs a 'grid' or a 'list'", "params"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1}\nparams: {list: [1]}\n", "must be a map", "params.list[0]"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1}\ntests: {idea: nope, version: 1}\n", "invalid idea id", "tests"),
    (f"id: e\nproducer: train\nbudget: {{max_runs: 1}}\ntests: {{idea: {IDEA}}}\n", "missing 'version'", "tests"),
    (f"id: e\nproducer: train\nbudget: {{max_runs: 1}}\ntests: {{idea: {IDEA}, version: 0}}\n", "invalid version", "tests"),
    (f"id: e\nproducer: train\nbudget: {{max_runs: 1}}\ntests: {{idea: {IDEA}, version: 1, kb: x}}\n", "invalid kb id", "tests"),
    ("id: e\nproducer: train\nbudget: {max_runs: 1}\nbogus: 1\n", "unknown field 'bogus'", "bogus"),
    ("- a\n", "top level must be a mapping", None),
    ("id: [\n", "Failed to read", None),
])
def test_validation_problems_are_located(text, fragment, field):
    loaded = load(text)
    hits = [p for p in loaded.problems if fragment in p.message]
    assert hits, messages(loaded)
    assert hits[0].field == field and hits[0].scope == "e" and hits[0].source == "e.yaml" and hits[0].is_error
    assert not loaded.usable


@pytest.mark.parametrize("params,fragment,field", [
    ("grid: {nope: [1]}", "unknown parameter 'nope' for producer 'train'", "params.grid.nope[0]"),
    ("grid: {depth: [2, x]}", "not a valid int", "params.grid.depth[1]"),
    ("grid: {opt: [adam, rmsprop]}", "is not one of adam, sgd", "params.grid.opt[1]"),
    ("list: [{lr: 0.1}, {depth: 2.5}]", "not a valid int", "params.list[1].depth"),
    ("list: [{lr: 0.1}, {zzz: 1}]", "unknown parameter 'zzz'", "params.list[1].zzz"),
])
def test_params_are_checked_against_the_producer(mf, params, fragment, field):
    loaded = load(BASE + f"params: {{{params}}}\n", mf)
    hits = [p for p in loaded.problems if fragment in p.message]
    assert hits, messages(loaded)
    assert hits[0].field == field and not loaded.usable


def test_required_param_without_value_is_reported_per_configuration(mf):
    loaded = load("id: e\nproducer: need\nbudget: {max_runs: 1}\n", mf)
    assert any("Parameter 'n'" in m and "needs a value" in m for m in messages(loaded))
    ok = load("id: e\nproducer: need\nbudget: {max_runs: 1}\nparams: {grid: {n: [1, 2]}}\n", mf)
    assert ok.usable


def test_unknown_producer_and_size_limits(mf):
    loaded = load("id: e\nproducer: nope\nbudget: {max_runs: 1}\n", mf)
    assert any("unknown producer 'nope' (producers: train, plain, need)" in m for m in messages(loaded))
    big = load("id: e\nproducer: train\nbudget: {max_runs: 1}\nparams: {grid: {depth: " + str(list(range(60))) + ", lr: " + str([x / 10 for x in range(1, 30)]) + "}}\n", mf)
    assert any("at most 1000 are allowed" in m for m in messages(big))


def test_max_runs_below_the_plan_is_a_warning(mf):
    loaded = load("id: e\nproducer: train\nbudget: {max_runs: 1}\nseeds: [0, 1]\n", mf)
    assert loaded.usable
    assert any(p.severity == "warning" and "continues" in p.message for p in loaded.problems)


def test_tests_forms(mf):
    one = load(BASE + f"tests: {{idea: {IDEA}, version: 2, kb: {KB}}}\n").experiment
    many = load(BASE + f"tests:\n  - {{idea: {IDEA}, version: 2}}\n  - {{idea: {IDEA}, version: 2}}\n").experiment
    assert one.tests[0].to_dict() == {"idea": IDEA, "version": 2, "kb": KB}
    assert len(many.tests) == 1


def test_load_experiment_missing_and_present(tmp_path, mf):
    (tmp_path / ".acadus" / "experiments").mkdir(parents=True)
    missing = ex.load_experiment(tmp_path, "e", mf)
    assert not missing.exists and "no experiment file" in missing.problems[0].message
    (tmp_path / ".acadus" / "experiments" / "e.yaml").write_text(textwrap.dedent(BASE))
    assert ex.load_experiment(tmp_path, "e", mf).usable
    assert ex.list_experiment_ids(tmp_path) == ["e"]


FULL = f"""\
id: e
description: sweep
producer: train
tests: {{idea: {IDEA}, version: 1, kb: {KB}}}
params:
  grid: {{lr: [0.1, 0.01], depth: [2, 4]}}
  list: [{{lr: 0.5}}]
seeds: {{count: 3, start: 0}}
target: t
concurrency: 2
budget: {{max_runs: 20, max_hours: 1.5}}
"""


def schema_errors(text):
    return runformat.schema_problems(yaml.safe_load(text), "experiment-1.schema.json")


def test_schema_accepts_what_the_reader_accepts():
    assert schema_errors(FULL) == []
    assert schema_errors(BASE) == []
    assert json.loads(json.dumps(yaml.safe_load(FULL)))  # plain JSON data


@pytest.mark.parametrize("text", [
    "id: e\nproducer: train\n",
    "id: e\nproducer: train\nbudget: {}\n",
    "id: e\nproducer: train\nbudget: {max_runs: 1}\nseeds: []\n",
    "id: e\nproducer: train\nbudget: {max_runs: 1}\nseeds: [1, 1]\n",
    "id: e\nproducer: train\nbudget: {max_runs: 1}\nparams: {}\n",
    "id: e\nproducer: train\nbudget: {max_runs: 1}\nparams: {grid: {lr: []}}\n",
    "id: e\nproducer: train\nbudget: {max_runs: 1}\nbogus: 1\n",
    "id: e\nproducer: train\nbudget: {max_runs: 1}\nconcurrency: 0\n",
    "id: e\nproducer: train\nbudget: {max_runs: 1}\ntests: {idea: x, version: 1}\n",
])
def test_schema_rejects_what_the_reader_rejects(text):
    assert schema_errors(text)
    assert not load(text).usable


def test_to_dict_round_trips_through_the_schema():
    exp = load(FULL).experiment
    assert runformat.schema_problems(exp.to_dict(), "experiment-1.schema.json") == []
