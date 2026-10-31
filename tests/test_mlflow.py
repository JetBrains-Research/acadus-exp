"""The MLflow tracker against a local file store (marker `mlflow`; skipped without the `mlflow` extra)."""
import json
import socket

import pytest
from test_experiment_run import GRID, run_cli, sw  # noqa: F401  (sw is a fixture)

mlflow = pytest.importorskip("mlflow", reason="the mlflow extra is not installed")
pytestmark = pytest.mark.mlflow

from mlflow import MlflowClient  # noqa: E402

from acadus_exp import tracking  # noqa: E402

MIXED = """\
version: 2
producers:
  - id: mixed
    run: {kind: python, script: scripts/mixed.py}
    artifacts:
      - {id: acc, kind: value, path: out/m.json, selector: "$.acc"}
      - {id: label, kind: value, path: out/m.json, selector: "$.label"}
      - {id: bad, kind: value, path: out/m.json, selector: "$.bad"}
      - {id: n.items, kind: value, path: out/m.json, selector: "$.n"}
      - {id: fig, kind: figure, path: out/f.txt}
  - id: boom
    run: {kind: python, script: scripts/boom.py}
    artifacts: []
"""
MIXED_PY = """\
import json, os
os.makedirs("out", exist_ok=True)
json.dump({"acc": 0.5, "label": "good", "bad": None, "n": 12}, open("out/m.json", "w"))
open("out/f.txt", "w").write("figure")
"""


@pytest.fixture(autouse=True)
def file_store(monkeypatch):
    monkeypatch.setenv("MLFLOW_ALLOW_FILE_STORE", "true")
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    tracking._UNREACHABLE.clear()


@pytest.fixture
def mlf(exp, tmp_path):
    """The project `exp` with MLflow pointed at a file store under tmp_path; returns (project, client, store path)."""
    store = tmp_path / "mlruns"
    exp.write(".gitignore", ".acadus/runs/\n.acadus/jobs/\n.acadus/work/\nresults/\nfigures/\nout/\nout.json\nmarks/\n.acadus/experiments/sweep/\n.acadus/exports/\n")
    exp.write("scripts/mixed.py", MIXED_PY)
    exp.write("scripts/boom.py", "import sys\nsys.exit(3)\n")
    exp.manifest(open(exp.root / ".acadus" / "manifest.yaml").read() + MIXED.split("producers:\n", 1)[1])
    configure(exp, store)
    exp.commit_all()
    return exp, MlflowClient(tracking_uri=f"file://{store}"), store


def configure(exp, store, extra=""):
    base = (exp.root / ".acadus" / "compute.yaml").read_text().split("trackers:")[0]
    exp.compute(base + f"trackers:\n  mlflow: {{tracking_uri: 'file://{store}'{extra}}}\n")


def only_run(client, name):
    exp = client.get_experiment_by_name(name)
    assert exp is not None, [e.name for e in client.search_experiments()]
    runs = client.search_runs([exp.experiment_id])
    return exp, runs


def test_a_run_is_mirrored_with_tags_params_and_metrics(mlf, capsys):
    exp, client, _ = mlf
    code, out = run_cli(capsys, "run", "hello", "--param", "n=5", "--seed", "7")
    assert code == 0 and [w for w in out["warnings"] if w.startswith("tracker")] == []
    commit = exp.git("rev-parse", "HEAD").strip()
    _, runs = only_run(client, "hello")  # no experiment: named by the producer
    assert len(runs) == 1
    r = runs[0]
    assert r.info.status == "FINISHED" and r.info.run_name == out["run_id"]
    tags = r.data.tags
    assert tags["acadus.run_id"] == out["run_id"] and tags["acadus.producer"] == "hello"
    assert tags["acadus.commit"] == commit and tags["acadus.dirty"] == "false"
    assert tags["acadus.target"] == "t" and tags["acadus.environment"] == "bare"
    assert "acadus.experiment_id" not in tags
    assert r.data.params == {"n": "5", "seed": "7"}
    assert r.data.metrics == {"acc": 0.8765}
    assert client.list_artifacts(r.info.run_id) == []  # figures are off by default


def test_only_numeric_value_artifacts_become_metrics(mlf, capsys):
    exp, client, _ = mlf
    code, out = run_cli(capsys, "run", "mixed")
    assert code == 0
    _, runs = only_run(client, "mixed")
    assert runs[0].data.metrics == {"acc": 0.5, "n.items": 12.0}  # the text, the null, and nothing else


def test_figures_are_uploaded_when_the_option_is_on(mlf, capsys):
    exp, client, store = mlf
    configure(exp, store, ", artifacts: true")
    code, out = run_cli(capsys, "run", "mixed")
    _, runs = only_run(client, "mixed")
    files = client.list_artifacts(runs[0].info.run_id, "figures")
    assert [f.path for f in files] == ["figures/f.txt"]


def test_a_failed_run_is_mirrored_as_failed(mlf, capsys):
    exp, client, _ = mlf
    code, out = run_cli(capsys, "run", "boom")
    assert code == 1 and out["state"] == "failed"
    _, runs = only_run(client, "boom")
    assert runs[0].info.status == "FAILED" and runs[0].data.tags["acadus.state"] == "failed"


def test_remirroring_updates_the_same_mlflow_run(mlf, capsys):
    exp, client, _ = mlf
    code, out = run_cli(capsys, "run", "hello")
    run_id = out["run_id"]
    for _ in range(2):
        code, pushed = run_cli(capsys, "track", "push", run_id)
        assert code == 0 and pushed["pushed"] == 1
    code, pushed = run_cli(capsys, "track", "push", "--all", "--force")
    assert code == 0
    _, runs = only_run(client, "hello")
    assert len(runs) == 1
    history = client.get_metric_history(runs[0].info.run_id, "acc")
    assert len(history) == 1  # an unchanged value adds no point
    assert runs[0].info.status == "FINISHED"


def test_a_sweep_maps_to_one_mlflow_experiment_with_a_run_per_run(sw, tmp_path, capsys):  # noqa: F811
    store = tmp_path / "mlruns"
    configure(sw, store)
    sw.commit_all()
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert code == 0 and out["counts"]["finished"] == 8
    client = MlflowClient(tracking_uri=f"file://{store}")
    _, runs = only_run(client, "sweep")  # named by the acadus-exp experiment
    assert len(runs) == 8
    assert {r.data.tags["acadus.experiment_id"] for r in runs} == {"sweep"}
    assert {r.data.tags["acadus.tests"] for r in runs} == {"idea-trust-probe-abcdef@2"}
    assert {r.data.params["seed"] for r in runs} == {"0", "1"}
    assert {r.data.params["lr"] for r in runs} == {"0.1", "0.2"}
    by_run = {r.data.tags["acadus.run_id"]: r for r in runs}
    assert set(by_run) == {i["run_id"] for i in out["runs"]}
    for item in out["runs"]:  # each run has its own numbers, although all runs wrote the same file
        r = by_run[item["run_id"]]
        assert r.data.metrics["acc"] == pytest.approx(float(r.data.params["lr"]) * 10 + int(r.data.params["depth"]) + int(r.data.params["seed"]))
    assert len({r.data.tags["acadus.run_id"] for r in runs}) == 8


def test_experiment_name_overrides_the_mapping(mlf, tmp_path, capsys):
    exp, client, store = mlf
    configure(exp, store, ", experiment_name: my-study")
    run_cli(capsys, "run", "hello")
    _, runs = only_run(client, "my-study")
    assert len(runs) == 1 and client.get_experiment_by_name("hello") is None


def test_the_location_may_come_from_the_environment(exp, tmp_path, capsys, monkeypatch):
    store = tmp_path / "envstore"
    monkeypatch.setenv("MLFLOW_TRACKING_URI", f"file://{store}")
    exp.compute((exp.root / ".acadus" / "compute.yaml").read_text() + "trackers:\n  mlflow: {enabled: true}\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0
    _, runs = only_run(MlflowClient(tracking_uri=f"file://{store}"), "hello")
    assert len(runs) == 1
    code, status = run_cli(capsys, "track", "status")
    assert status["trackers"][0]["tracking_uri"] == f"file://{store}" and status["trackers"][0]["available"] is True
    assert status["trackers"][0]["mirrored_runs"] == 1 and status["trackers"][0]["last_mirror"]["ok"] is True


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_an_unreachable_server_is_a_warning_and_push_retries_it(mlf, tmp_path, capsys):
    exp, client, store = mlf
    configure(exp, tmp_path / "unused")
    exp.compute((exp.root / ".acadus" / "compute.yaml").read_text().split("trackers:")[0]
                + f"trackers:\n  mlflow: {{tracking_uri: 'http://127.0.0.1:{free_port()}', timeout: 2, retries: 0}}\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0 and out["state"] == "finished"
    warn = [w for w in out["warnings"] if w.startswith("tracker")]
    assert len(warn) == 1 and "was not mirrored" in warn[0] and "127.0.0.1" in warn[0]
    run_id = out["run_id"]
    note = tracking.read_note(exp.root, run_id)
    assert note["tracker_errors"][0]["tracker"] == "mlflow" and "trackers" not in note
    code, status = run_cli(capsys, "track", "status")
    assert status["trackers"][0]["runs_with_errors"] == 1 and status["trackers"][0]["last_mirror"]["ok"] is False
    code, again = run_cli(capsys, "run", "hello")  # the second run does not wait for the dead server again
    assert [w for w in again["warnings"] if "skipped" in w]
    code, pushed = run_cli(capsys, "track", "push", "--all")
    assert code == 1 and pushed["failed"] == 2 and "reason" in pushed
    configure(exp, store)  # the server is back
    code, pushed = run_cli(capsys, "track", "push", "--all")
    assert code == 0 and pushed["pushed"] == 2 and pushed["failed"] == 0
    assert "tracker_errors" not in tracking.read_note(exp.root, run_id)
    _, runs = only_run(client, "hello")
    assert len(runs) == 2 and {r.data.metrics["acc"] for r in runs} == {0.8765}


def test_import_lists_the_runs_of_a_tracker_experiment_and_creates_no_record(mlf, capsys):
    exp, client, _ = mlf
    run_cli(capsys, "run", "hello", "--seed", "1")
    other = client.create_experiment("external")  # a run that acadus-exp did not make
    r = client.create_run(other, tags={"team": "x"})
    client.log_param(r.info.run_id, "lr", "0.3")
    client.log_metric(r.info.run_id, "acc", 0.9)
    client.set_terminated(r.info.run_id, "FINISHED")
    before = exp.run_ids()
    code, out = run_cli(capsys, "track", "import", "--experiment", "external")
    assert code == 0 and out["count"] == 1 and out["tracker"] == "mlflow"
    item = out["runs"][0]
    assert item["params"] == {"lr": "0.3"} and item["metrics"] == {"acc": 0.9} and item["state"] == "FINISHED"
    assert item["acadus_run_id"] is None and item["tags"]["team"] == "x"
    code, ours = run_cli(capsys, "track", "import", "--experiment", "hello")
    assert ours["runs"][0]["acadus_run_id"] == before[0]
    assert exp.run_ids() == before  # no acadus-exp record came out of it
    code, missing = run_cli(capsys, "track", "import", "--experiment", "nope")
    assert code == 1 and missing["code"] == "tracker-failed" and "nope" in missing["reason"]


def test_import_run_reads_one_run(mlf, capsys):
    exp, client, store = mlf
    run_cli(capsys, "run", "hello")
    from acadus_exp.trackers.mlflow import MlflowTracker
    tracker = MlflowTracker({"tracking_uri": f"file://{store}"})
    rid = client.search_runs([client.get_experiment_by_name("hello").experiment_id])[0].info.run_id
    imported = tracker.import_run(rid)
    assert imported.external_id == rid and imported.metrics == {"acc": 0.8765} and imported.state == "FINISHED"
    from acadus_exp.interfaces import AcadusExpPluginError
    with pytest.raises(AcadusExpPluginError):
        tracker.import_run("0" * 32)


def test_secrets_reach_no_tag_param_note_or_record(mlf, tmp_path, capsys, monkeypatch):
    exp, client, store = mlf
    secrets = {"MLFLOW_TRACKING_PASSWORD": "hunter2-pass-8841", "MLFLOW_TRACKING_TOKEN": "tok-secret-7712", "AWS_SECRET_ACCESS_KEY": "aws-secret-5530"}
    for k, v in secrets.items():
        monkeypatch.setenv(k, v)
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0
    code, _ = run_cli(capsys, "track", "push", "--all", "--force")
    configure(exp, tmp_path / "x")
    exp.compute((exp.root / ".acadus" / "compute.yaml").read_text().split("trackers:")[0]
                + f"trackers:\n  mlflow: {{tracking_uri: 'http://127.0.0.1:{free_port()}', timeout: 2, retries: 0}}\n")
    code, bad = run_cli(capsys, "run", "hello")
    blob = ""
    for base in (exp.root / ".acadus", store):
        for p in base.rglob("*"):
            if p.is_file() and ".git" not in p.parts:
                blob += p.read_text(errors="ignore")
    blob += json.dumps(out) + json.dumps(bad)
    for value in secrets.values():
        assert value not in blob


def test_a_password_in_the_location_is_refused_before_anything_is_sent(exp, capsys):
    exp.compute((exp.root / ".acadus" / "compute.yaml").read_text() + "trackers:\n  mlflow: {tracking_uri: 'http://me:pw@127.0.0.1:5000'}\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0 and not [w for w in out["warnings"] if "was not mirrored" in w]  # the block is left out of the configuration
    code, status = run_cli(capsys, "track", "status")
    assert status["trackers"] == [] and any("must not contain a password" in p["message"] for p in status["problems"])
