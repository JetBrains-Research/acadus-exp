"""The manifest and targets commands, doctor's registry section, and the manifest schema."""
import json
import textwrap

import pytest
import yaml

from acadus_exp import cli, manifest, registry


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr().out
    return code, json.loads(out.strip().splitlines()[-1])


@pytest.fixture(autouse=True)
def isolated_user_config(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("USER", "me")


def write(project, name, text):
    (project / ".acadus" / name).write_text(textwrap.dedent(text))


V1 = """\
# hand-written
version: 1   # format
producers:
  - id: train
    script: t.py
    artifacts: [{id: a, kind: figure, path: a.png}]
"""


def test_manifest_check_ok_and_problems(project, capsys):
    write(project, "manifest.yaml", V1)
    code, out = run(capsys, "-q", "manifest", "check")
    assert code == 0 and out["status"] == "success" and out["version"] == 1
    assert out["producers"] == ["train"] and out["errors"] == 0 and out["problems"] == []
    write(project, "manifest.yaml", "version: 2\nproducers:\n  - {id: p, script: s.py, run: {kind: python, script: s.py}}\n  - {id: q, script: s.py}\n")
    code, out = run(capsys, "-q", "manifest", "check")
    assert code == 1 and out["status"] == "failure" and out["producers"] == ["q"]
    assert out["problems"][0]["scope"] == "p" and out["problems"][0]["field"] == "run"
    assert out["problems"][0]["source"].endswith("manifest.yaml") and out["errors"] == 1


def test_manifest_check_without_manifest_or_project(project, capsys, tmp_path, monkeypatch):
    code, out = run(capsys, "-q", "manifest", "check")
    assert code == 1 and "no manifest" in out["reason"]
    monkeypatch.delenv("ACADUS_PROJECT_ROOT")
    monkeypatch.chdir(tmp_path)
    code, out = run(capsys, "-q", "manifest", "check")
    assert code == 1 and "no project" in out["reason"]


def test_manifest_migrate_dry_run_then_write(project, capsys):
    write(project, "manifest.yaml", V1)
    code, out = run(capsys, "-q", "manifest", "migrate", "--dry-run")
    assert code == 0 and out["would_change"] and not out["changed"] and "+version: 2" in out["diff"]
    assert (project / ".acadus" / "manifest.yaml").read_text() == V1
    code, out = run(capsys, "-q", "manifest", "migrate")
    assert code == 0 and out["changed"] and out["from"] == 1 and out["to"] == 2
    text = (project / ".acadus" / "manifest.yaml").read_text()
    assert text == V1.replace("version: 1   # format", "version: 2   # format")
    assert not list((project / ".acadus").glob(".manifest-*"))
    code, out = run(capsys, "-q", "manifest", "migrate")
    assert code == 0 and out["status"] == "no-op"


def test_manifest_migrate_refuses_a_bad_version(project, capsys):
    write(project, "manifest.yaml", "version: 9\n")
    code, out = run(capsys, "-q", "manifest", "migrate")
    assert code == 1 and "only version 1" in out["reason"]
    assert (project / ".acadus" / "manifest.yaml").read_text() == "version: 9\n"


def test_targets_list_and_show(project, capsys, tmp_path):
    xdg = tmp_path / "xdg" / "acadus"
    xdg.mkdir(parents=True)
    (xdg / "compute.yaml").write_text("targets: {laptop: {host: local, env: {kind: uv}}}\ndefault: laptop\n")
    write(project, "compute.yaml", """
        targets:
          cluster:
            host: {ssh: delft}
            workdir: /scratch/$USER/acadus
            scheduler: {kind: slurm, partition: gpu, time: "01:00:00"}
          broken: {code: nope}
    """)
    write(project, "compute.local.yaml", "targets: {cluster: {scheduler: {partition: gpu-a100}}}\n")
    code, out = run(capsys, "-q", "targets", "list")
    assert code == 0 and out["default"] == "laptop" and out["errors"] == 1
    assert [l["layer"] for l in out["layers"]] == ["user", "project", "local"] and all(l["exists"] for l in out["layers"])
    by = {t["name"]: t for t in out["targets"]}
    assert by["laptop"]["layers"] == {"env.kind": "user", "host": "user"} and by["laptop"]["default"]
    assert by["cluster"]["layers"]["scheduler.partition"] == "local"
    assert by["cluster"]["layers"]["scheduler.time"] == "project"
    assert by["cluster"]["summary"] == {"host": "delft", "scheduler": "slurm", "env": "bare"}
    assert not by["broken"]["valid"] and by["broken"]["problems"][0]["field"] == "code"

    code, out = run(capsys, "-q", "targets", "show", "cluster")
    assert code == 0
    t = out["target"]
    assert t["workdir"] == "/scratch/$USER/acadus" and t["scheduler"]["partition"] == "gpu-a100"
    assert out["layers"]["workdir"] == "project"

    code, out = run(capsys, "-q", "targets", "show")  # the default
    assert code == 0 and out["name"] == "laptop"
    code, out = run(capsys, "-q", "targets", "show", "broken")
    assert code == 1 and out["problems"] and "invalid" in out["reason"]
    code, out = run(capsys, "-q", "targets", "show", "nope")
    assert code == 1 and "defined: laptop, cluster, broken" in out["reason"]


def test_targets_show_without_a_default_asks_for_a_name(project, capsys):
    write(project, "compute.yaml", "targets:\n  a: {host: local, scheduler: direct, env: bare}\n")
    code, out = run(capsys, "-q", "targets", "show")
    assert code == 1 and "name a target" in out["reason"] and out["code"] == "unknown-target"
    assert "a, local (implicit)" in out["reason"]


def test_targets_list_without_any_configuration(project, capsys):
    code, out = run(capsys, "-q", "targets", "list")
    assert code == 0 and [t["name"] for t in out["targets"]] == ["local"] and out["targets"][0]["implicit"] is True and out["default"] is None


def test_doctor_reports_registry_and_problems(project, capsys, monkeypatch):
    write(project, "manifest.yaml", "version: 2\nproducers:\n  - {id: p}\n")
    write(project, "compute.yaml", "targets: {t: {code: nope}}\n")
    broken = registry.discover(entry_points=lambda group: [_BrokenEP()] if group == "acadus_exp.hosts" else [])
    monkeypatch.setattr(registry, "discover", lambda *a, **k: broken)
    code, out = run(capsys, "-q", "doctor")
    assert code == 0 and out["status"] == "success"
    assert out["registry"]["runners"][0]["name"] == "python"
    assert [h["status"] for h in out["registry"]["hosts"]] == ["ok", "ok", "broken"]
    assert out["api_version"] == 1
    assert out["manifest"]["producers"] == 0 and out["manifest"]["version"] == 2
    msgs = [p["message"] for p in out["problems"]]
    assert any("host 'bad'" in m for m in msgs) and any("missing 'script' or 'run'" in m for m in msgs) and any("not one of sync" in m for m in msgs)
    assert out["errors"] == 2 and out["warnings"] == 1


class _BrokenEP:
    name, value = "bad", "x:Y"
    dist = None

    def load(self):
        raise ImportError("boom")


# --- the JSON Schema -------------------------------------------------------------------------------


def schema():
    from importlib.resources import files
    return json.loads((files("acadus_exp") / "schema" / "manifest-2.schema.json").read_text())


def test_schema_is_a_valid_schema_and_accepts_what_the_reader_accepts():
    jsonschema = pytest.importorskip("jsonschema")
    jsonschema.Draft7Validator.check_schema(schema())
    doc = yaml.safe_load("""
        version: 2
        project: demo
        producers:
          - id: train
            run: {kind: python, script: scripts/train.py, args: [--fast]}
            params: {lr: {default: 0.1, type: float}, seed: 7, model: {default: s, choices: [s, l]}}
            target: cluster
            params_style: env
            artifacts: [{id: acc, kind: value, path: r.json, selector: $.acc}]
          - id: build
            run: {kind: command, shell: make}
            values: {path: v.json, artifacts: [{id: x, selector: $.x}]}
          - id: legacy
            script: old.py
            interpreter: python3
            artifacts: [{id: f, kind: figure, path: f.png}]
    """)
    jsonschema.validate(doc, schema())
    assert manifest.parse_manifest_text(yaml.safe_dump(doc)).problems == []


@pytest.mark.parametrize("producer", [
    {"id": "p", "script": "s.py", "run": {"kind": "python", "script": "s.py"}, "artifacts": []},
    {"id": "p", "artifacts": []},
    {"id": "p", "run": {"kind": "python"}, "artifacts": []},
    {"id": "p", "run": {"kind": "command", "argv": ["a"], "shell": "b"}, "artifacts": []},
    {"id": "p", "script": "s.py", "params_style": "sometimes", "artifacts": []},
    {"id": "p", "script": "s.py", "params": {"a": {"type": "dict"}}, "artifacts": []},
    {"id": "p", "script": "s.py", "target": "", "artifacts": []},
])
def test_schema_rejects_invalid_producers(producer):
    jsonschema = pytest.importorskip("jsonschema")
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate({"version": 2, "producers": [producer]}, schema())
