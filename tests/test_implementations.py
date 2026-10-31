"""Implementation records: the schema, the matching rule, `run.implementation` in exports, and the bundle manifest."""
import json

import pytest
from test_experiment_results import finished_sweep
from test_experiment_run import IDEA, run_cli, sw  # noqa: F401  (sw is a fixture)

from acadus_exp import bundle, implementations, runformat

KB = "kb-" + "0" * 26


def record(impl_id="impl-probe-abc123", *, producers=("train",), head=None, state="done", ended="2026-10-31T10:00:00Z", **over):
    rec = {"format": "acadus-implementation/1", "id": impl_id, "plan": "plan-probe-k3x9q2",
           "idea": {"idea": IDEA, "version": 2}, "agent": {"job_id": "job-1", "engine": "claude-cli", "model": "claude-opus"},
           "branch": "acadus/probe", "base_commit": "a" * 40, "head_commit": head, "producers": list(producers),
           "checks": [{"check": "manifest-valid", "status": "passed", "message": None}], "suggestions": [],
           "state": state, "created_at": "2026-10-31T09:00:00Z", "ended_at": ended}
    rec.update(over)
    return rec


def write_impl(exp, rec):
    exp.write(f".acadus/implementations/{rec['id']}.json", json.dumps(rec, indent=2))


def head(exp):
    return exp.git("rev-parse", "HEAD").strip()


@pytest.fixture
def repo(exp):
    """The `exp` project in git, with two commits: `c1`, then `c2` (an `extra.txt`), and a `side` branch from c1 with `c3`."""
    exp.write("scripts/extra.txt", "one")
    c1 = exp.commit_all()
    exp.write("scripts/extra.txt", "two")
    c2 = exp.commit_all()
    exp.git("checkout", "-q", "-b", "side", c1)
    exp.write("scripts/side.txt", "side")
    c3 = exp.commit_all()
    exp.git("checkout", "-q", "-")
    exp.c1, exp.c2, exp.c3 = c1, c2, c3
    return exp


def find(exp, commit, producer="hello"):
    return implementations.find_for_run(exp.root, producer, commit)


# --- the schema ------------------------------------------------------------------------------

def test_a_done_record_is_valid_and_read(exp):
    write_impl(exp, record(producers=["hello"], head="b" * 40))
    found, problems = implementations.list_implementations(exp.root)
    assert problems == [] and [r["id"] for r in found] == ["impl-probe-abc123"]
    assert implementations.idea_ref(found[0]["idea"]) == f"{IDEA}@2"
    assert implementations.idea_ref({**found[0]["idea"], "kb": KB}) == f"acadus-kb:{KB}/{IDEA}@2"


@pytest.mark.parametrize("change,fragment", [
    ({"state": "done", "head_commit": None}, "head_commit"),
    ({"state": "running", "ended_at": "2026-10-31T10:00:00Z"}, "ended_at"),
    ({"id": "impl-Bad id"}, "id"),
    ({"head_commit": "abc123"}, "head_commit"),
    ({"state": "finished"}, "state"),
    ({"checks": [{"check": "smoke-run", "status": "ok"}]}, "status"),
    ({"idea": {"idea": "idea-x", "version": 2}}, "idea"),
])
def test_invalid_records_are_refused(exp, change, fragment):
    rec = record(head="b" * 40)
    rec.update(change)
    problems = runformat.schema_problems(rec, "implementation-1.schema.json")
    assert problems and any(fragment in p for p in problems)


def test_a_running_record_may_have_no_head_and_a_failed_one_too(exp):
    for state, ended in (("running", None), ("failed", "2026-10-31T10:00:00Z"), ("abandoned", "2026-10-31T10:00:00Z")):
        rec = record(state=state, ended=ended, head=None)
        assert runformat.schema_problems(rec, "implementation-1.schema.json") == []


def test_a_file_that_does_not_match_is_reported_and_skipped(exp):
    write_impl(exp, record(head="b" * 40))
    exp.write(".acadus/implementations/impl-other-abc123.json", json.dumps(record(head="b" * 40)))  # id differs from the file name
    exp.write(".acadus/implementations/impl-broken-abc123.json", "{")
    found, problems = implementations.list_implementations(exp.root)
    assert len(found) == 1 and len(problems) == 2
    assert any("differs from the file name" in p for p in problems)


# --- the matching rule -----------------------------------------------------------------------

def test_head_equal_to_the_runs_commit_matches(repo):
    write_impl(repo, record(producers=["hello"], head=repo.c2))
    assert find(repo, repo.c2)["id"] == "impl-probe-abc123"


def test_head_that_is_an_ancestor_of_the_runs_commit_matches(repo):
    write_impl(repo, record(producers=["hello"], head=repo.c1))
    assert find(repo, repo.c2)["id"] == "impl-probe-abc123"


def test_head_after_the_runs_commit_does_not_match(repo):
    write_impl(repo, record(producers=["hello"], head=repo.c2))
    assert find(repo, repo.c1) is None


def test_head_on_another_branch_does_not_match(repo):
    write_impl(repo, record(producers=["hello"], head=repo.c3))
    assert find(repo, repo.c2) is None


def test_a_merged_branch_matches_through_the_merge_commit(repo):
    write_impl(repo, record(producers=["hello"], head=repo.c3))
    repo.git("merge", "-q", "--no-ff", "-m", "merge side", "side")
    merge = head(repo)
    assert len(repo.git("rev-list", "--parents", "-n1", merge).split()) == 3  # a merge commit, two parents
    assert find(repo, merge)["id"] == "impl-probe-abc123"


def test_the_newest_done_record_wins(repo):
    write_impl(repo, record("impl-old-aaaaaa", producers=["hello"], head=repo.c1, ended="2026-10-30T10:00:00Z"))
    write_impl(repo, record("impl-new-bbbbbb", producers=["hello"], head=repo.c2, ended="2026-10-31T10:00:00Z"))
    write_impl(repo, record("impl-mid-cccccc", producers=["hello"], head=repo.c1, ended="2026-10-30T20:00:00Z"))
    assert find(repo, repo.c2)["id"] == "impl-new-bbbbbb"


def test_an_unrelated_newer_record_does_not_hide_an_older_match(repo):
    write_impl(repo, record("impl-old-aaaaaa", producers=["hello"], head=repo.c1, ended="2026-10-30T10:00:00Z"))
    write_impl(repo, record("impl-side-bbbbbb", producers=["hello"], head=repo.c3, ended="2026-10-31T10:00:00Z"))
    assert find(repo, repo.c2)["id"] == "impl-old-aaaaaa"


@pytest.mark.parametrize("state,ended", [("abandoned", "2026-10-31T10:00:00Z"), ("failed", "2026-10-31T10:00:00Z"), ("running", None)])
def test_only_done_records_count(repo, state, ended):
    write_impl(repo, record(producers=["hello"], head=repo.c1, state=state, ended=ended))
    assert find(repo, repo.c2) is None


def test_a_record_for_another_producer_is_ignored(repo):
    write_impl(repo, record(producers=["sleepy"], head=repo.c1))
    assert find(repo, repo.c2) is None
    assert find(repo, repo.c2, producer="sleepy") is not None


def test_a_commit_the_repository_does_not_know_does_not_match(repo):
    write_impl(repo, record(producers=["hello"], head=repo.c1))
    assert find(repo, "f" * 40) is None
    write_impl(repo, record("impl-gone-dddddd", producers=["hello"], head="e" * 40, ended="2026-11-01T10:00:00Z"))
    assert find(repo, repo.c2)["id"] == "impl-probe-abc123"  # an unknown head commit is skipped


def test_no_commit_and_no_repository_match_nothing(exp):
    write_impl(exp, record(producers=["hello"], head="b" * 40))
    assert find(exp, None) is None and find(exp, "not-a-commit") is None
    assert find(exp, "b" * 40)["id"] == "impl-probe-abc123"  # the same commit needs no git


def test_a_project_outside_git_with_another_commit_matches_nothing(exp):
    write_impl(exp, record(producers=["hello"], head="b" * 40))
    assert find(exp, "c" * 40) is None


# --- run.implementation in exports ------------------------------------------------------------

def hello_record(exp, commit, **over):
    rec = runformat.RunRecord.new("hello-2026-10-31T10-00-00-001", "hello", at="2026-10-31T10:00:00Z")
    rec.script = "scripts/hello.py"
    rec.inputs_hash = "sha256:" + "1" * 64
    rec.in_git = commit is not None
    rec.produced_at_commit = commit
    rec.transition("running")
    rec.transition("finished", exit_code=0)
    for k, v in over.items():
        setattr(rec, k, v)
    return rec


def test_the_export_names_the_implementation_behind_the_producer(repo):
    write_impl(repo, record(producers=["hello"], head=repo.c1, idea={"idea": IDEA, "version": 2, "kb": KB}))
    export = runformat.build_export(hello_record(repo, repo.c2), "proj", root=repo.root)
    assert export["run"]["implementation"] == {"id": "impl-probe-abc123", "plan": "plan-probe-k3x9q2", "idea": f"acadus-kb:{KB}/{IDEA}@2",
                                               "base_commit": "a" * 40, "head_commit": repo.c1}
    assert runformat.schema_problems(export, "acadus-run-2.schema.json") == []


def test_the_export_has_no_field_without_a_match(repo):
    write_impl(repo, record(producers=["sleepy"], head=repo.c1))
    export = runformat.build_export(hello_record(repo, repo.c2), "proj", root=repo.root)
    assert "implementation" not in export["run"]
    assert "implementation" not in runformat.build_export(hello_record(repo, repo.c2), "proj")["run"]  # no root, no lookup
    assert runformat.schema_problems(export, "acadus-run-2.schema.json") == []


def test_the_export_has_no_field_for_a_run_outside_git(repo):
    write_impl(repo, record(producers=["hello"], head=repo.c1))
    rec = hello_record(repo, None, produced_dirty=False, in_git=False)
    assert "implementation" not in runformat.build_export(rec, "proj", root=repo.root)["run"]


def test_a_malformed_implementation_schema_value_is_caught_by_the_export_schema(repo):
    export = runformat.build_export(hello_record(repo, repo.c2), "proj")
    export["run"]["implementation"] = {"id": "impl-x-abc123", "plan": "p", "idea": "nonsense", "base_commit": "a" * 40, "head_commit": "short"}
    assert len(runformat.schema_problems(export, "acadus-run-2.schema.json")) == 2


def test_acadus_exp_export_writes_the_field(repo, capsys):
    repo.manifest("version: 2\nproducers:\n  - id: hello\n    run: {kind: python, script: scripts/hello.py}\n    artifacts:\n      - {id: o, kind: value, path: out.json, selector: '$.x'}\n")
    repo.write("scripts/hello.py", "import json\njson.dump({'x': 1}, open('out.json', 'w'))\n")
    repo.write(".gitignore", ".acadus/runs/\n.acadus/jobs/\n.acadus/work/\n.acadus/exports/\nout.json\n")
    write_impl(repo, record(producers=["hello"], head=repo.c2))
    repo.commit_all()
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0, out
    code, out = run_cli(capsys, "export", out["run_id"])
    assert code == 0
    export = json.loads(open(out["export"]).read())
    assert export["run"]["implementation"]["id"] == "impl-probe-abc123" and export["run"]["implementation"]["head_commit"] == repo.c2


# --- the bundle -------------------------------------------------------------------------------

def test_the_bundle_manifest_has_the_experiment_and_the_aggregate_and_validates(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    code, out = run_cli(capsys, "experiment", "export", "sweep", "--outcome", "supports", "--statement", "s")
    assert code == 0
    manifest = json.loads(open(out["bundle"]).read())
    assert runformat.schema_problems(manifest, bundle.BUNDLE_SCHEMA) == []
    assert manifest["experiment_id"] == "sweep"
    agg = manifest["aggregate"]
    assert agg["metrics"] == ["acc", "loss"] and len(agg["configurations"]) == 4
    first = agg["configurations"][0]
    assert first["key"] == "depth=2,fail_seed=-1,lr=0.1,sleep=0.0" and first["params"]["depth"] == 2 and len(first["run_ids"]) == 2
    assert first["metrics"]["acc"] == {"n": 2, "mean": pytest.approx(3.5), "std": pytest.approx(0.7071067811865476), "min": 3.0, "max": 4.0}
    assert set(first["metrics"]["acc"]) == {"n", "mean", "std", "min", "max"}
    assert sorted(r for c in agg["configurations"] for r in c["run_ids"]) == sorted(r["run_id"] for r in manifest["runs"])
    assert manifest["limits"]["max_configurations"] == 50


def test_the_printed_command_passes_the_bundle_manifest(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    code, out = run_cli(capsys, "experiment", "export", "sweep", "--outcome", "supports", "--statement", "s")
    argv = out["argv"]
    assert argv[-2:] == ["--experiment", out["bundle"]] and argv.count("--experiment") == 1
    assert out["command"].endswith(f"--experiment {out['bundle']}")
    assert json.loads(open(out["bundle"]).read())["kb_command"] == out["command"]
    code, out = run_cli(capsys, "experiment", "export", "sweep", "--omit-experiment")
    assert "--experiment" not in out["argv"]


def test_an_aggregate_with_too_many_configurations_is_refused(sw, capsys, monkeypatch):  # noqa: F811
    finished_sweep(sw, capsys)
    monkeypatch.setattr(bundle, "KB_MAX_CONFIGURATIONS", 3)
    code, out = run_cli(capsys, "experiment", "export", "sweep")
    assert code != 0 and out["code"] == "aggregate-too-large"


def test_a_manifest_over_the_size_limit_is_refused(sw, capsys, monkeypatch):  # noqa: F811
    finished_sweep(sw, capsys)
    monkeypatch.setattr(bundle, "KB_MAX_MANIFEST_BYTES", 2000)
    code, out = run_cli(capsys, "experiment", "export", "sweep")
    assert code != 0 and out["code"] == "manifest-too-large"


def test_bundle_run_exports_carry_the_implementation(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    state = json.loads((sw.root / ".acadus" / "experiments" / "sweep.state.json").read_text())
    commit = state["commit"]
    write_impl(sw, record(producers=["train"], head=commit, idea={"idea": IDEA, "version": 2}))
    code, out = run_cli(capsys, "experiment", "export", "sweep")
    assert code == 0
    for f in out["files"]:
        e = json.loads(open(f).read())
        assert e["run"]["implementation"]["id"] == "impl-probe-abc123" and e["run"]["implementation"]["head_commit"] == commit
