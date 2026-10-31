"""The mirror layer without MLflow: configuration, `track` commands, the unreachable-server rules, and the secrets rules.

A fake tracker registered as `fake` stands in for an adapter, so these tests run without the `mlflow` extra."""
import json
import sys
from pathlib import Path

import pytest
from test_run_commands import run_cli

from acadus_exp import compute, registry, runstore, tracking
from acadus_exp.interfaces import API_VERSION, AcadusExpPluginError
from acadus_exp.trackers import TrackerUnreachable, public_uri, scrub


class FakeTracker:
    kind = "fake"
    api_version = API_VERSION
    calls: list = []
    mode = "ok"

    def __init__(self, options):
        self.options = dict(options)

    def start(self, run):
        FakeTracker.calls.append(("start", run.run_id, dict(run.tags), run.experiment))
        if FakeTracker.mode == "down":
            raise TrackerUnreachable("the server http://u:pw@host/x?token=abc did not answer")
        return "ext-" + run.run_id

    def log_params(self, external_id, params):
        FakeTracker.calls.append(("params", external_id, dict(params)))

    def log_metrics(self, external_id, metrics, *, step=None):
        FakeTracker.calls.append(("metrics", external_id, dict(metrics)))

    def finish(self, external_id, state):
        FakeTracker.calls.append(("finish", external_id, state.value))

    def import_run(self, external_id):
        raise AcadusExpPluginError("no")


@pytest.fixture
def fake(exp, monkeypatch):
    monkeypatch.setitem(registry.BUILTINS.setdefault("tracker", {}), "fake", "test_tracking:FakeTracker")
    FakeTracker.calls, FakeTracker.mode = [], "ok"
    tracking._UNREACHABLE.clear()
    exp.compute(exp.root.joinpath(".acadus/compute.yaml").read_text() + "trackers:\n  fake: {enabled: true}\n")
    return exp


def tw(out):
    """The warnings that come from the tracker mirror."""
    return [w for w in out["warnings"] if w.startswith("tracker")]


def calls(kind):
    return [c for c in FakeTracker.calls if c[0] == kind]


# --- configuration ---------------------------------------------------------------------------------

def parse(text):
    layer = compute.Layer("project", Path("compute.yaml"), True, yaml_load(text))
    return compute.parse_config([layer], kinds=None)


def yaml_load(text):
    import yaml
    return yaml.safe_load(text)


def test_a_valid_mlflow_block_is_kept_with_its_options():
    cfg = parse("trackers:\n  mlflow: {tracking_uri: 'http://h:5000', experiment_name: e, artifacts: true, timeout: 5}\n")
    assert cfg.trackers == {"mlflow": {"tracking_uri": "http://h:5000", "experiment_name": "e", "artifacts": True, "timeout": 5}}
    assert not [p for p in cfg.problems if p.severity == "error"]


@pytest.mark.parametrize("block, fragment", [
    ("mlflow: {tracking_uri: x, token: abc}", "credentials never go in the configuration"),
    ("mlflow: {password: x}", "credentials never go in the configuration"),
    ("mlflow: {tracking_uri: 'http://u:secret@h:5000'}", "must not contain a password"),
    ("mlflow: {tracking_uri: x, experiment: y}", "unknown option"),
    ("mlflow: {enabled: yes please}", "must be true or false"),
    ("mlflow: {timeout: -1}", "non-negative"),
    ("mlflow: [1]", "must be a mapping of options"),
])
def test_a_bad_tracker_block_is_an_error_and_is_left_out(block, fragment):
    cfg = parse(f"trackers:\n  {block}\n")
    assert cfg.trackers == {}
    assert any(fragment in p.message and p.severity == "error" for p in cfg.problems), [p.message for p in cfg.problems]


def test_trackers_must_be_a_mapping():
    cfg = parse("trackers: [mlflow]\n")
    assert cfg.trackers == {} and any("'trackers' must be a mapping" in p.message for p in cfg.problems)


def test_a_third_party_tracker_accepts_any_option():
    assert parse("trackers:\n  wandb: {project: p}\n").trackers == {"wandb": {"project": "p"}}


# --- the helpers -----------------------------------------------------------------------------------

def test_public_uri_drops_user_information_and_queries():
    assert public_uri("https://me:pw@host:5000/x?token=abc") == "https://host:5000/x"
    assert public_uri("file:///tmp/m") == "file:///tmp/m"


def test_scrub_removes_urls_secrets_and_environment_values(monkeypatch):
    monkeypatch.setenv("MLFLOW_TRACKING_PASSWORD", "hunter2-secret")
    text = scrub("failed for https://me:pw@h/x?token=abc with hunter2-secret")
    assert "pw@" not in text and "token=abc" not in text and "hunter2-secret" not in text


# --- the commands ----------------------------------------------------------------------------------

def test_push_without_a_tracker_fails_with_a_code(exp, capsys):
    code, out = run_cli(capsys, "track", "push", "--all")
    assert code == 1 and out["code"] == "no-tracker"


def test_push_needs_exactly_one_selection(fake, capsys):
    code, out = run_cli(capsys, "track", "push")
    assert code == 1 and out["code"] == "invalid-arguments"
    code, out = run_cli(capsys, "track", "push", "--all", "--experiment", "x")
    assert code == 1 and out["code"] == "invalid-arguments"


def test_push_of_an_unknown_run_fails(fake, capsys):
    code, out = run_cli(capsys, "track", "push", "nope")
    assert code == 1 and out["code"] == "run-not-found"


def test_a_finished_run_is_mirrored_in_order_and_noted(fake, capsys):
    code, out = run_cli(capsys, "run", "hello", "--param", "n=4", "--seed", "3")
    assert code == 0 and tw(out) == []
    run_id = out["run_id"]
    order = [c[0] for c in FakeTracker.calls]
    assert order == ["start", "params", "metrics", "finish"]
    assert calls("params")[0][2] == {"n": 4, "seed": 3}
    assert calls("metrics")[0][2] == {"acc": 0.8765}
    note = tracking.read_note(fake.root, run_id)
    assert note["trackers"]["fake"]["external_id"] == f"ext-{run_id}" and "tracker_errors" not in note
    assert note["metrics"] == {"acc": 0.8765}


def test_a_disabled_tracker_is_not_used(fake, capsys):
    fake.compute(fake.root.joinpath(".acadus/compute.yaml").read_text().replace("fake: {enabled: true}", "fake: {enabled: false}"))
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0 and FakeTracker.calls == []
    code, status = run_cli(capsys, "track", "status")
    assert status["trackers"][0]["enabled"] is False


def test_an_unreachable_tracker_never_fails_the_run_and_push_retries(fake, capsys):
    FakeTracker.mode = "down"
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0 and out["state"] == "finished"
    assert len(tw(out)) == 1 and "was not mirrored" in tw(out)[0]
    assert "pw@" not in tw(out)[0] and "token=abc" not in tw(out)[0]
    run_id = out["run_id"]
    note = tracking.read_note(fake.root, run_id)
    assert note["tracker_errors"][0]["tracker"] == "fake" and "pw@" not in json.dumps(note)
    code, status = run_cli(capsys, "track", "status")
    assert status["trackers"][0]["runs_with_errors"] == 1 and status["trackers"][0]["last_mirror"]["ok"] is False
    assert status["retry"] == "acadus-exp track push --all"
    FakeTracker.mode, FakeTracker.calls = "ok", []
    code, pushed = run_cli(capsys, "track", "push", "--all")
    assert code == 0 and pushed["pushed"] == 1 and pushed["failed"] == 0
    assert "tracker_errors" not in tracking.read_note(fake.root, run_id)
    code, again = run_cli(capsys, "track", "push", "--all")
    assert again["selected"] == 1 and again["pushed"] == 0 and again["skipped"] == 1  # nothing left to retry
    code, forced = run_cli(capsys, "track", "push", run_id)
    assert forced["pushed"] == 1  # a named run is always mirrored


def test_after_one_unreachable_answer_later_runs_do_not_wait_again(fake, capsys):
    FakeTracker.mode = "down"
    run_cli(capsys, "run", "hello")
    first = len(calls("start"))
    code, out = run_cli(capsys, "run", "hello")
    assert len(calls("start")) == first  # skipped without asking the server
    assert "skipped" in tw(out)[0]


def test_push_by_experiment_and_force(fake, capsys):
    run_cli(capsys, "run", "hello")
    code, out = run_cli(capsys, "track", "push", "--experiment", "nope")
    assert code == 1 and out["code"] == "experiment-not-found"
    code, out = run_cli(capsys, "track", "push", "--all", "--force")
    assert out["pushed"] == 1


def test_aggregate_records_are_not_mirrored(fake):
    records, _ = runstore.all_records(fake.root)
    assert records == []
    from acadus_exp import runformat
    rec = runformat.RunRecord.new("x-aggregate-1", "x-aggregate")
    rec.extra["aggregate_of"] = "x"
    rec.state = "finished"
    warnings = []
    tracking.mirror_finalized(fake.root, rec, registry.discover(), warnings)
    assert FakeTracker.calls == [] and warnings == []


def test_a_missing_mlflow_package_is_a_warning_with_the_install_command(exp, capsys, monkeypatch):
    monkeypatch.setitem(sys.modules, "mlflow", None)
    exp.compute(exp.root.joinpath(".acadus/compute.yaml").read_text() + "trackers:\n  mlflow: {tracking_uri: 'file:///tmp/none'}\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0 and out["state"] == "finished"
    assert "pip install 'acadus-exp[mlflow]'" in tw(out)[0]
    code, status = run_cli(capsys, "track", "status")
    assert status["trackers"][0]["available"] is False and "pip install" in status["trackers"][0]["problem"]


def test_mlflow_without_a_location_is_a_warning(exp, capsys, monkeypatch):
    pytest.importorskip("mlflow")
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    exp.compute(exp.root.joinpath(".acadus/compute.yaml").read_text() + "trackers:\n  mlflow: {enabled: true}\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0 and "MLFLOW_TRACKING_URI" in tw(out)[0]


def test_the_builtin_mlflow_tracker_is_registered():
    reg = registry.discover()
    plugin = [p for p in reg.plugins["tracker"] if p.name == "mlflow"][0]
    assert plugin.status == registry.OK and plugin.source == "builtin"
