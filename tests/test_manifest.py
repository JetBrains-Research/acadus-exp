"""The manifest reader: parity with the plugin's v1 parser, v2 features, migration, parameters."""
import textwrap

import pytest

from acadus_exp import manifest as mf
from acadus_exp.manifest import (
    ArtifactDecl,
    ParamError,
    ProducerTest,
    migrate_v1_to_v2,
    parse_manifest_text,
    resolve_params,
)

IDEA = "idea-trust-calibration-probe-k3x5q2"
KB = "kb-01jb3k9x4q8m2r7t5v6w0y1z2a"


def parse(text, **kw):
    return parse_manifest_text(textwrap.dedent(text), "manifest.yaml", **kw)


def messages(m):
    return [p.message for p in m.problems]


# --- v1, ported from the plugin's ManifestParserTest and its testData ------------------------------


def test_basic_manifest():
    m = parse("""
        version: 1
        producers:
          - id: train
            script: scripts/train.py
            inputs: [data/raw.csv, scripts/train.py]
            artifacts:
              - id: fig_loss
                kind: figure
                path: figures/loss.png
              - id: acc
                kind: value
                path: results/metrics.json
                selector: $.accuracy
                format: ".2%"
    """)
    assert m.problems == []
    (train,) = m.producers
    assert (train.id, train.script, train.interpreter) == ("train", "scripts/train.py", "project")
    assert train.inputs == ("data/raw.csv", "scripts/train.py")
    assert train.artifacts == (
        ArtifactDecl("fig_loss", "figure", "figures/loss.png"),
        ArtifactDecl("acc", "value", "results/metrics.json", "$.accuracy", ".2%"),
    )
    assert train.run.kind == "python" and train.shorthand


def test_execution_config_keeps_meaning():
    (train,) = parse("""
        version: 1
        producers:
          - id: train
            script: scripts/train.py
            interpreter: /opt/venv/bin/python
            args: [--epochs, "3"]
            env: {SEED: "7"}
            cwd: experiments
            inputs: [data/raw.csv]
            artifacts: [{id: acc, kind: value, path: r.json, selector: $.acc}]
    """).producers
    assert train.interpreter == "/opt/venv/bin/python"
    assert train.args == ("--epochs", "3")
    assert dict(train.env) == {"SEED": "7"}
    assert train.cwd == "experiments"


def test_values_block_and_shorthand():
    m = parse("""
        version: 1
        producers:
          - id: eda
            script: scripts/eda.py
            artifacts:
              - id: fig_eda
                kind: figure
                path: figures/eda.png
              - kind: values
                path: results/m.json
                prefix: m_
                entries:
                  acc: {selector: "$.accuracy", format: ".2%"}
                  f1: {selector: "$.f1"}
            values:
              path: results/eda_summary.json
              artifacts:
                - {id: eda_n_samples, selector: "json:.n_samples", format: "%d"}
    """)
    assert m.problems == []
    arts = {a.id: a for a in m.producers[0].artifacts}
    assert list(arts) == ["fig_eda", "m_acc", "m_f1", "eda_n_samples"]
    assert arts["m_acc"] == ArtifactDecl("m_acc", "value", "results/m.json", "$.accuracy", ".2%")
    assert arts["eda_n_samples"].path == "results/eda_summary.json"
    assert arts["eda_n_samples"].format == "%d"


def test_duplicate_ids_reported_later_producer_wins_in_first_position():
    m = parse("""
        version: 1
        producers:
          - {id: train, script: a.py, artifacts: [{id: f, kind: figure, path: a.png}]}
          - {id: other, script: o.py}
          - {id: train, script: b.py, artifacts: [{id: f, kind: figure, path: b.png}]}
    """)
    assert [p.id for p in m.producers] == ["train", "other"]
    assert m.producers[0].script == "b.py"
    assert any("Duplicate producer id: 'train'" in x for x in messages(m))
    m2 = parse("""
        version: 1
        producers:
          - {id: a, script: a.py, artifacts: [{id: f, kind: figure, path: a.png}]}
          - {id: b, script: b.py, artifacts: [{id: f, kind: figure, path: b.png}]}
    """)
    assert "Duplicate artifact id: 'f'" in messages(m2)


def test_empty_and_missing_pieces():
    assert parse("").producers == [] and parse("").problems == []
    assert parse("version: 1\n").problems == []
    m = parse("producers: []\n")
    assert messages(m) == ["Unsupported manifest version: null"]


@pytest.mark.parametrize("version,ok", [(1, True), ("1.0", True), ('"1"', False), (3, False), ("true", False), (2, True)])
def test_version_check(version, ok):
    m = parse(f"version: {version}\nproducers:\n  - {{id: p, script: s.py}}\n")
    assert (m.problems == []) is ok
    assert [p.id for p in m.producers] == ["p"]  # parsing goes on after an unsupported version


def test_unsupported_version_message_matches():
    assert messages(parse("version: 3\n")) == ["Unsupported manifest version: 3"]
    assert messages(parse("version: abc\n")) == ["Unsupported manifest version: abc"]


def test_malformed_producers_skipped_and_reported():
    m = parse("""
        version: 1
        producers:
          - just a string
          - {script: s.py}
          - {id: 7, script: s.py}
          - {id: noscript}
          - {id: badscript, script: [a]}
          - {id: good, script: s.py}
    """)
    assert [p.id for p in m.producers] == ["good"]
    assert messages(m) == [
        "Producer at index 0 is not a map",
        "Producer at index 1 missing 'id'",
        "Producer at index 2 missing 'id'",
        "Producer 'noscript' missing 'script'",
        "Producer 'badscript' missing 'script'",
    ]
    assert m.problems[3].scope == "noscript" and m.problems[3].field == "script"


def test_malformed_artifacts_skipped_and_reported():
    m = parse("""
        version: 1
        producers:
          - id: p
            script: s.py
            artifacts:
              - not a map
              - {kind: figure, path: a.png}
              - {id: a, kind: chart, path: a.png}
              - {id: b, path: b.png}
              - {id: c, kind: figure}
              - {id: d, kind: FIGURE, path: d.png}
              - {kind: values, entries: {x: {}}}
              - {kind: values, path: v.json}
              - {kind: values, path: v.json, entries: {x: 5, y: {selector: "$.y"}}}
            values:
              artifacts: [{id: z}]
    """)
    assert [a.id for a in m.producers[0].artifacts] == ["d", "y"]
    assert messages(m) == [
        "Artifact in producer 'p' missing 'id'",
        "Artifact 'a' has invalid kind: chart",
        "Artifact 'b' has invalid kind: null",
        "Artifact 'c' missing 'path'",
        "'values' shorthand in producer 'p' missing 'path'",
        "'values' shorthand in producer 'p' missing 'entries'",
        "'values' block in producer 'p' missing 'path'",
    ]


def test_values_block_entry_without_id():
    m = parse("""
        version: 1
        producers:
          - id: p
            script: s.py
            values: {path: v.json, artifacts: [{selector: "$.a"}, {id: ok}]}
    """)
    assert messages(m) == ["Artifact in 'values' block of producer 'p' missing 'id'"]
    assert [a.id for a in m.producers[0].artifacts] == ["ok"]


def test_lenient_scalar_conversions_match_the_plugin():
    (p,) = parse("""
        version: 1
        producers:
          - id: p
            script: s.py
            interpreter: 5
            inputs: data.csv
            args: [a, 1, b]
            env: {A: 1, B: true, C: null, D: 1.5}
            cwd: [x]
    """).producers
    assert p.interpreter == "project"
    assert p.inputs == ("data.csv",)
    assert p.args == ("a", "b")
    assert dict(p.env) == {"A": "1", "B": "true", "C": "null", "D": "1.5"}
    assert p.cwd is None


def test_non_mapping_and_bad_yaml_are_problems_not_crashes():
    assert messages(parse("- a\n- b\n"))[0].startswith("Failed to read manifest")
    assert messages(parse("a: [unclosed\n"))[0].startswith("Failed to read manifest")


def test_v2_fields_are_ignored_in_a_v1_file():
    m = parse("""
        version: 1
        producers:
          - {id: p, script: s.py, run: {kind: nope}, params: 5, target: [x]}
    """)
    assert m.problems == []
    assert m.producers[0].params == {} and m.producers[0].target is None


# --- tests entries -------------------------------------------------------------------------------


def with_tests(tests_yaml):
    body = textwrap.indent(textwrap.dedent(tests_yaml).strip(), "      ")
    return f"version: 1\nproducers:\n  - id: calibration\n    script: c.py\n    tests:\n{body}\n"


def test_tests_declaration_parsed_and_deduplicated():
    m = parse_manifest_text(with_tests(f"""
        - {{idea: {IDEA}, version: 2, kb: {KB}}}
        - {{idea: {IDEA}, version: 3}}
        - {{idea: {IDEA}, version: 3}}
    """))
    assert m.problems == []
    assert m.producers[0].tests == (ProducerTest(KB, IDEA, 2), ProducerTest(None, IDEA, 3))


def test_tests_entries_with_errors_reported_and_skipped():
    m = parse_manifest_text(with_tests(f"""
        - {{idea: not-an-idea, version: 1}}
        - {{idea: {IDEA}, version: 0}}
        - {{idea: {IDEA}, version: "2"}}
        - {{idea: {IDEA}, version: 1.5}}
        - {{idea: {IDEA}, version: true}}
        - {{idea: {IDEA}}}
        - {{version: 1}}
        - {{idea: {IDEA}, version: 1, kb: kb-short}}
        - {{idea: {IDEA}, version: 1, kb: {KB.upper()}}}
        - just-a-string
        - {{idea: {IDEA}, version: 4}}
    """))
    assert m.producers[0].tests == (ProducerTest(None, IDEA, 4),)
    msgs = messages(m)
    assert len(msgs) == 10
    assert sum("invalid version" in x for x in msgs) == 4
    assert sum("invalid kb id" in x for x in msgs) == 2
    assert all("calibration" in x for x in msgs)
    assert m.problems[0].field == "tests[0]"


def test_tests_not_a_list_and_cap():
    m = parse("version: 1\nproducers:\n  - {id: p, script: s.py, tests: nope}\n")
    assert messages(m) == ["'tests' in producer 'p' must be a list"]
    assert m.producers[0].id == "p"
    entries = "\n".join(f"      - {{idea: idea-x-{a}{b}2222, version: 1}}" for a in "abcdefghij" for b in "abcdefghijk")
    m = parse_manifest_text(f"version: 1\nproducers:\n  - id: p\n    script: s.py\n    tests:\n{entries}\n")
    assert len(m.producers[0].tests) == 100
    assert any("at most 100" in x for x in messages(m))


# --- v2 ----------------------------------------------------------------------------------------


V2 = """
    version: 2
    producers:
      - id: train
        run: {kind: python, script: scripts/train.py, interpreter: .venv/bin/python, args: [--fast]}
        params:
          lr: {default: 0.1}
          epochs: {default: 10, type: int}
          model: {default: small, choices: [small, large]}
          seed: 7
          verbose: {default: false}
          tag: {type: str}
        target: cluster
        params_style: env
        artifacts: [{id: acc, kind: value, path: r.json, selector: $.acc}]
      - id: build
        run: {kind: command, shell: "make data"}
      - id: eval
        run: {kind: command, argv: [./eval.sh, --full]}
      - id: legacy
        script: old.py
        interpreter: python3
        args: [-x]
"""


def test_v2_producers():
    m = parse(V2)
    assert m.problems == [] and m.version == 2
    train, build, ev, legacy = m.producers
    assert train.run.kind == "python" and not train.shorthand
    assert train.script == "scripts/train.py" and train.interpreter == ".venv/bin/python"
    assert train.args == ("--fast",)
    assert train.target == "cluster" and train.params_style == "env"
    assert train.params["lr"].type == "float" and train.params["lr"].default == 0.1
    assert train.params["epochs"].type == "int"
    assert train.params["model"].choices == ("small", "large")
    assert train.params["seed"].default == 7 and train.params["seed"].type == "int"
    assert train.params["verbose"].type == "bool"
    assert train.params["tag"].required
    assert dict(build.run.options) == {"shell": "make data"}
    assert ev.run.options["argv"] == ("./eval.sh", "--full")
    assert legacy.shorthand and legacy.run.kind == "python" and legacy.interpreter == "python3"
    assert build.params_style == "both"


@pytest.mark.parametrize("producer,expect,field", [
    ("{id: p, script: s.py, run: {kind: python, script: s.py}}", "both 'script' and 'run'", "run"),
    ("{id: p}", "missing 'script' or 'run'", "run"),
    ("{id: p, run: x}", "'run' in producer 'p' must be a map", "run"),
    ("{id: p, run: {script: s.py}}", "missing 'kind'", "run.kind"),
    ("{id: p, run: {kind: notebook}}", "unknown kind 'notebook'", "run.kind"),
    ("{id: p, run: {kind: python}}", "missing 'script'", "run.script"),
    ("{id: p, run: {kind: python, script: s.py, intepreter: x}}", "unknown field 'intepreter'", "run.intepreter"),
    ("{id: p, run: {kind: python, script: s.py}, args: [a]}", "'args' belongs inside 'run'", "args"),
    ("{id: p, run: {kind: python, script: s.py, args: x}}", "must be a list of strings", "run.args"),
    ("{id: p, run: {kind: command}}", "exactly one of 'argv' and 'shell'", "run"),
    ("{id: p, run: {kind: command, argv: [a], shell: b}}", "exactly one of 'argv' and 'shell'", "run"),
    ("{id: p, run: {kind: command, argv: []}}", "must not be empty", "run.argv"),
    ("{id: p, run: {kind: command, shell: '  '}}", "non-empty string", "run.shell"),
    ("{id: p, script: s.py, target: 5}", "'target' in producer 'p'", "target"),
    ("{id: p, script: s.py, params_style: both2}", "invalid value", "params_style"),
    ("{id: p, script: s.py, params: [a]}", "'params' in producer 'p' must be a map", "params"),
    ("{id: p, script: s.py, params: {1x: 3}}", "invalid name", "params.1x"),
    ("{id: p, script: s.py, params: {a: {typ: int}}}", "unknown fields: typ", "params.a"),
    ("{id: p, script: s.py, params: {a: {type: dict}}}", "invalid type", "params.a.type"),
    ("{id: p, script: s.py, params: {a: {type: int, default: x}}}", "invalid default", "params.a.default"),
    ("{id: p, script: s.py, params: {a: {type: int, default: true}}}", "invalid default", "params.a.default"),
    ("{id: p, script: s.py, params: {a: {type: str, default: 5}}}", "quote it", "params.a.default"),
    ("{id: p, script: s.py, params: {a: {choices: []}}}", "non-empty list", "params.a.choices"),
    ("{id: p, script: s.py, params: {a: {type: int, choices: [1, x]}}}", "invalid choice", "params.a.choices"),
    ("{id: p, script: s.py, params: {a: {default: 3, choices: [1, 2]}}}", "not one of its choices", "params.a.default"),
])
def test_v2_problems_skip_the_producer(producer, expect, field):
    m = parse(f"version: 2\nproducers:\n  - {producer}\n  - {{id: ok, script: s.py}}\n")
    assert [p.id for p in m.producers] == ["ok"]
    (prob,) = m.problems
    assert expect in prob.message
    assert prob.scope == "p" and prob.field == field and prob.severity == "error"


def test_v2_shares_v1_entry_level_problems_without_skipping():
    m = parse("version: 2\nproducers:\n  - {id: p, run: {kind: python, script: s.py}, artifacts: [{id: a, kind: bad, path: x}]}\n")
    assert [p.id for p in m.producers] == ["p"]
    assert messages(m) == ["Artifact 'a' has invalid kind: bad"]


def test_runner_kinds_from_the_registry_are_accepted():
    text = "version: 2\nproducers:\n  - {id: p, run: {kind: notebook, path: a.ipynb}}\n"
    assert parse(text).producers == []
    (p,) = parse(text, runner_kinds=("python", "command", "notebook")).producers
    assert p.run.kind == "notebook" and p.run.options["path"] == "a.ipynb"


def test_v2_id_warning():
    m = parse("version: 2\nproducers:\n  - {id: my-prod, script: s.py}\n")
    assert [p.id for p in m.producers] == ["my-prod"]
    assert m.problems[0].severity == "warning"


# --- migration -----------------------------------------------------------------------------------

V1_TEXT = """\
# Project manifest, edited by hand.
version: 1   # the format
project: demo

producers:
  # Training
  - id: train
    script: scripts/train.py   # entry
    args: [--epochs, "3"]
    artifacts:
      - {id: acc, kind: value, path: r.json, selector: "$.acc"}   # headline
  - id: eval
    script: scripts/eval.py
"""


def test_migration_changes_only_the_version_line():
    mig = migrate_v1_to_v2(V1_TEXT)
    assert mig.changed and mig.from_version == 1
    assert mig.text == V1_TEXT.replace("version: 1   # the format", "version: 2   # the format")
    before, after = parse_manifest_text(V1_TEXT), parse_manifest_text(mig.text)
    assert after.version == 2 and after.problems == []
    assert before.producers == after.producers


def test_migration_round_trip_is_stable_and_idempotent():
    once = migrate_v1_to_v2(V1_TEXT)
    twice = migrate_v1_to_v2(once.text)
    assert not twice.changed and twice.text == once.text


def test_migration_keeps_reported_problems_and_unusual_forms():
    mig = migrate_v1_to_v2("version: 1.0\nproducers:\n  - {id: p}\n")
    assert mig.text.startswith("version: 2\n")
    assert messages_of(mig) == ["Producer 'p' missing 'script'"]


def messages_of(mig):
    return [p.message for p in mig.problems]


@pytest.mark.parametrize("text", ["version: 3\n", "producers: []\n", "- a\n"])
def test_migration_refuses_other_versions(text):
    with pytest.raises(mf.MigrationError):
        migrate_v1_to_v2(text)


def test_migration_refuses_a_version_it_cannot_find_a_line_for():
    with pytest.raises(mf.MigrationError, match="by hand"):
        migrate_v1_to_v2("{version: 1, producers: []}\n")


# --- parameters ----------------------------------------------------------------------------------


def make_producer():
    return parse(V2).producers[0]


def test_resolve_defaults_in_canonical_order():
    r = resolve_params(make_producer(), {"tag": "x"})
    assert list(r.values) == ["epochs", "lr", "model", "seed", "tag", "verbose"]
    assert r.sources["tag"] == "override" and r.sources["lr"] == "default"
    assert r.as_strings() == {"epochs": "10", "lr": "0.1", "model": "small", "seed": "7", "tag": "x", "verbose": "false"}


def test_resolve_coerces_text():
    r = resolve_params(make_producer(), {"tag": "t", "epochs": " 5 ", "lr": "1e-3", "verbose": "YES", "model": "large", "seed": "-2"})
    assert r.values["epochs"] == 5 and r.values["lr"] == 0.001 and r.values["verbose"] is True
    assert r.values["seed"] == -2 and r.values["model"] == "large"


def test_resolve_accepts_native_values_and_widens_int_to_float():
    r = resolve_params(make_producer(), {"tag": "t", "lr": 1, "epochs": 3})
    assert r.values["lr"] == 1.0 and isinstance(r.values["lr"], float)


@pytest.mark.parametrize("overrides,expect", [
    ({"tag": "t", "nope": "1"}, "Unknown parameter 'nope'"),
    ({"tag": "t", "epochs": "1.5"}, "not an int"),
    ({"tag": "t", "epochs": "x"}, "not an int"),
    ({"tag": "t", "lr": "abc"}, "not a float"),
    ({"tag": "t", "lr": "nan"}, "finite"),
    ({"tag": "t", "verbose": "maybe"}, "not a bool"),
    ({"tag": "t", "model": "huge"}, "not one of small, large"),
    ({"tag": "t", "epochs": True}, "not a valid int"),
    ({}, "no default"),
])
def test_resolve_errors(overrides, expect):
    with pytest.raises(ParamError, match=expect):
        resolve_params(make_producer(), overrides)


def test_resolve_reports_every_problem_at_once():
    with pytest.raises(ParamError) as e:
        resolve_params(make_producer(), {"epochs": "x", "zzz": "1"})
    assert len(e.value.problems) == 3  # unknown zzz, bad epochs, missing tag
    assert "declared: epochs, lr, model, seed, tag, verbose" in e.value.problems[0]


def test_producer_without_params_rejects_overrides():
    p = parse("version: 2\nproducers:\n  - {id: p, script: s.py}\n").producers[0]
    assert resolve_params(p).values == {}
    with pytest.raises(ParamError, match="declared: none"):
        resolve_params(p, {"a": "1"})


def test_format_param():
    assert [mf.format_param(v) for v in (True, False, 3, 0.1, "s", 1e-05)] == ["true", "false", "3", "0.1", "s", "1e-05"]
