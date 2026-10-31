"""Compare, aggregate, and export of an experiment."""
import json
import math

import pytest
from test_experiment_run import GRID, IDEA, KB, MANIFEST, run_cli, sw  # noqa: F401  (sw is a fixture)

from acadus_exp import aggregate, bundle, runformat, runstore


def finished_sweep(sw, capsys):  # noqa: F811
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert code == 0, out
    return out


# --- the math -------------------------------------------------------------------------------

def test_stats_are_mean_sample_std_min_max_count():
    s = aggregate.stats([1.0, 2.0, 4.0])
    assert s["n"] == 3 and s["mean"] == pytest.approx(7 / 3) and s["min"] == 1.0 and s["max"] == 4.0
    assert s["std"] == pytest.approx(math.sqrt(((1 - 7 / 3) ** 2 + (2 - 7 / 3) ** 2 + (4 - 7 / 3) ** 2) / 2))


def test_one_value_has_no_std_and_none_has_no_numbers():
    assert aggregate.stats([5.0]) == {"n": 1, "mean": 5.0, "std": None, "min": 5.0, "max": 5.0}
    assert aggregate.stats([]) == {"n": 0, "mean": None, "std": None, "min": None, "max": None}


# --- compare --------------------------------------------------------------------------------

def test_compare_per_configuration(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    code, out = run_cli(capsys, "experiment", "compare", "sweep")
    assert code == 0 and out["metrics"] == ["acc", "loss"] and len(out["configurations"]) == 4
    c0 = out["configurations"][0]
    assert c0["key"] == "depth=2,fail_seed=-1,lr=0.1,sleep=0.0" and c0["params"]["depth"] == 2
    assert c0["runs"] == {"planned": 2, "pending": 0, "running": 0, "finished": 2, "failed": 0, "cancelled": 0, "lost": 0}
    acc = c0["metrics"]["acc"]
    assert acc["n"] == 2 and acc["mean"] == pytest.approx(3.5) and acc["std"] == pytest.approx(math.sqrt(0.5))
    assert acc["min"] == pytest.approx(3.0) and acc["max"] == pytest.approx(4.0) and len(acc["run_ids"]) == 2
    assert c0["metrics"]["loss"]["mean"] == pytest.approx(0.75)
    last = out["configurations"][3]["metrics"]["acc"]
    assert last["mean"] == pytest.approx(2.0 + 3 + 0.5)


def test_compare_metric_filter_table_and_unknown_metric(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    code, out = run_cli(capsys, "experiment", "compare", "sweep", "--metric", "loss", "--format", "table")
    assert out["metrics"] == ["loss"] and list(out["configurations"][0]["metrics"]) == ["loss"]
    header, first = out["table"].splitlines()[:2]
    assert header.split()[:4] == ["configuration", "metric", "n", "mean"] and first.split()[1:4] == ["loss", "2", "0.75"]
    code, out = run_cli(capsys, "experiment", "compare", "sweep", "--metric", "nope")
    assert code == 1 and out["code"] == "unknown-metric" and "acc, loss" in out["reason"]


def test_table_is_printed_when_not_quiet(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    from acadus_exp import cli
    assert cli.main(["experiment", "compare", "sweep", "--format", "table"]) == 0
    text = capsys.readouterr().out
    assert "configuration" in text.splitlines()[0] and text.strip().splitlines()[-1].startswith("{")


def test_compare_with_one_seed_has_null_std(sw, capsys):  # noqa: F811
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("seeds: [0, 1]", "seeds: [0]"))
    sw.commit_all()
    finished_sweep(sw, capsys)
    code, out = run_cli(capsys, "experiment", "compare", "sweep")
    acc = out["configurations"][0]["metrics"]["acc"]
    assert acc["n"] == 1 and acc["std"] is None and acc["mean"] == pytest.approx(3.0)


def test_compare_counts_failed_and_cancelled(sw, capsys):  # noqa: F811
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("grid: {lr: [0.1, 0.2], depth: [2, 3]}", "grid: {lr: [0.1], fail_seed: [1]}"))
    sw.commit_all()
    run_cli(capsys, "experiment", "run", "sweep")
    code, out = run_cli(capsys, "experiment", "compare", "sweep")
    c = out["configurations"][0]
    assert c["runs"]["finished"] == 1 and c["runs"]["failed"] == 1 and c["metrics"]["acc"]["n"] == 1 and c["metrics"]["acc"]["std"] is None
    code, out = run_cli(capsys, "experiment", "compare", "ghost")
    assert out["code"] == "experiment-not-found"


def test_compare_before_any_run_is_an_error(sw, capsys):  # noqa: F811
    code, out = run_cli(capsys, "experiment", "compare", "sweep")
    assert out["code"] == "experiment-not-run"


# --- aggregate ------------------------------------------------------------------------------

def test_aggregate_writes_the_file_and_a_record(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    code, out = run_cli(capsys, "experiment", "aggregate", "sweep")
    assert code == 0 and out["reused"] is False and out["runs"] == 8 and out["configurations"] == 4
    path = sw.root / ".acadus" / "experiments" / "sweep" / "aggregate.json"
    assert out["aggregate"] == str(path)
    doc = json.loads(path.read_text())
    assert doc["format"] == "acadus-aggregate/1" and doc["experiment_id"] == "sweep" and doc["metrics"] == ["acc", "loss"]
    c0 = doc["configurations"][0]
    assert c0["key"] == "depth=2,fail_seed=-1,lr=0.1,sleep=0.0" and c0["metrics"]["acc"]["mean"] == pytest.approx(3.5)
    assert len(c0["metrics"]["acc"]["run_ids"]) == 2 and c0["id"] == "depth_2_fail_seed_1_lr_0_1_sleep_0_0"
    assert doc["by_id"][c0["id"]]["acc"]["n"] == 2
    rec = sw.record(out["run_id"])
    assert rec["producer_id"] == "sweep-aggregate" and rec["runner"] == "acadus-exp" and rec["state"] == "finished"
    assert rec["experiment_id"] == "sweep" and rec["tests"] == [{"idea": IDEA, "version": 2}] and rec["exit_code"] == 0
    assert rec["script"] == ".acadus/experiments/sweep.yaml" and rec["aggregate_of"] == "sweep"
    assert rec["artifacts"] == [{"id": "aggregate", "kind": "value", "path": ".acadus/experiments/sweep/aggregate.json"}]
    cited = sorted(i["run_id"] for i in json.loads((sw.root / ".acadus" / "experiments" / "sweep.state.json").read_text())["items"])
    assert rec["inputs"] == [".acadus/experiments/sweep.yaml", *[f".acadus/runs/{r}.json" for r in cited]]
    assert rec["inputs_hash"].startswith("sha256:") and rec["outputs_hash"]["aggregate"].startswith("sha256:")
    assert rec["in_git"] and len(rec["produced_at_commit"]) == 40
    assert runformat.read_record(runstore.record_path(sw.root, out["run_id"])).state == "finished"
    exported = runformat.build_export(runformat.read_record(runstore.record_path(sw.root, out["run_id"])), "proj")
    assert exported["producer"]["id"] == "sweep-aggregate" and exported["run"]["experiment_id"] == "sweep"


def test_aggregate_is_deterministic_and_reuses_an_unchanged_record(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    _, first = run_cli(capsys, "experiment", "aggregate", "sweep")
    path = sw.root / ".acadus" / "experiments" / "sweep" / "aggregate.json"
    text = path.read_text()
    _, second = run_cli(capsys, "experiment", "aggregate", "sweep")
    assert second["reused"] is True and second["run_id"] == first["run_id"] and path.read_text() == text
    assert len([r for r in sw.run_ids() if r.startswith("sweep-aggregate")]) == 1
    run_cli(capsys, "experiment", "run", "sweep", "--rerun")
    _, third = run_cli(capsys, "experiment", "aggregate", "sweep")
    assert third["reused"] is False and third["run_id"] != first["run_id"]


def test_aggregate_needs_a_finished_run(sw, capsys):  # noqa: F811
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("grid: {lr: [0.1, 0.2], depth: [2, 3]}", "grid: {fail_seed: [0]}").replace("seeds: [0, 1]", "seeds: [0]"))
    sw.commit_all()
    run_cli(capsys, "experiment", "run", "sweep")
    code, out = run_cli(capsys, "experiment", "aggregate", "sweep")
    assert out["code"] == "nothing-to-aggregate"


def test_a_selector_can_bind_a_value_from_the_aggregate(sw, capsys):  # noqa: F811
    from acadus_exp import fingerprint
    finished_sweep(sw, capsys)
    run_cli(capsys, "experiment", "aggregate", "sweep")
    path = sw.root / ".acadus" / "experiments" / "sweep" / "aggregate.json"
    text = path.read_text()
    by_id = fingerprint.extract_value(text, "$.by_id.depth_2_fail_seed_1_lr_0_1_sleep_0_0.acc.mean")
    assert float(by_id) == pytest.approx(3.5)
    assert float(fingerprint.extract_value(text, "$.configurations[1].metrics.loss.n")) == 2


def test_emit_manifest_leaves_the_aggregate_pseudo_producer_out(sw, capsys):  # noqa: F811
    from acadus_exp.manifest_emit import merge_run_records
    finished_sweep(sw, capsys)
    run_cli(capsys, "experiment", "aggregate", "sweep")
    res = merge_run_records(str(sw.root))
    assert "sweep-aggregate" not in res["added"] + res["updated"]


# --- export ---------------------------------------------------------------------------------

def test_export_writes_one_file_per_run_and_a_bundle(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    code, out = run_cli(capsys, "experiment", "export", "sweep", "--outcome", "supports", "--statement", "deeper is better")
    assert code == 0 and out["runs"] == 8 and out["excluded"] == 0 and len(out["files"]) == 8
    directory = sw.root / ".acadus" / "exports" / "sweep"
    manifest = json.loads((directory / "bundle.json").read_text())
    assert manifest["format"] == "acadus-experiment-bundle/1" and manifest["experiment_id"] == "sweep" and manifest["run_format"] == "acadus-run/1"
    assert len(manifest["runs"]) == 8 and manifest["tests"] == [{"idea": IDEA, "version": 2}]
    assert manifest["aggregate"]["export"] and (directory / manifest["aggregate"]["export"]).is_file()
    assert manifest["aggregate"]["path"] == ".acadus/experiments/sweep/aggregate.json"
    for r in manifest["runs"]:
        e = json.loads((directory / r["file"]).read_text())
        assert e["format"] == "acadus-run/1" and e["run"]["experiment_id"] == "sweep" and e["run"]["run_id"] == r["run_id"]
        assert e["tests"] == [{"idea": IDEA, "version": 2}] and e["run"]["params"]["lr"] in (0.1, 0.2)
    assert manifest["total_bytes"] == out["total_bytes"] and manifest["kb_command"] == out["command"]
    argv = out["argv"]
    assert argv[:4] == ["acadus-kb", "ideation", "result", "add"] and argv[argv.index("--tests") + 1] == IDEA + "@2"
    assert argv[argv.index("--outcome") + 1] == "supports" and argv[argv.index("--statement") + 1] == "deeper is better"
    assert argv.count("--run") == 8 and all(a.startswith(str(directory)) for a in argv[argv.index("--run") + 1::2])
    assert out["warnings"] == []


def test_export_run_format_two_and_placeholders(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    code, out = run_cli(capsys, "experiment", "export", "sweep", "--run-format", "acadus-run/2", "--out", str(sw.root / "bundle"))
    assert json.loads(open(out["files"][0]).read())["format"] == "acadus-run/2"
    assert out["directory"] == str((sw.root / "bundle").resolve())
    assert "OUTCOME" in out["argv"] and any("replace OUTCOME" in w for w in out["warnings"])


def test_export_names_the_kb_when_the_experiment_does(sw, capsys):  # noqa: F811
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace(f"{{idea: {IDEA}, version: 2}}", f"{{idea: {IDEA}, version: 2, kb: {KB}}}"))
    sw.commit_all()
    finished_sweep(sw, capsys)
    code, out = run_cli(capsys, "experiment", "export", "sweep")
    assert out["argv"][out["argv"].index("--tests") + 1] == f"acadus-kb:{KB}/{IDEA}@2"


def test_export_without_tests_warns_with_a_placeholder(sw, capsys):  # noqa: F811
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace(f"tests: {{idea: {IDEA}, version: 2}}\n", ""))
    sw.commit_all()
    finished_sweep(sw, capsys)
    code, out = run_cli(capsys, "experiment", "export", "sweep")
    assert out["argv"][out["argv"].index("--tests") + 1] == "IDEA@N" and any("no single idea version" in w for w in out["warnings"])


def test_an_incomplete_experiment_is_not_exported_unless_allowed(sw, capsys):  # noqa: F811
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("max_runs: 100", "max_runs: 3"))
    sw.commit_all()
    run_cli(capsys, "experiment", "run", "sweep")
    code, out = run_cli(capsys, "experiment", "export", "sweep")
    assert code == 1 and out["code"] == "experiment-incomplete" and "5 pending" in out["reason"]
    code, out = run_cli(capsys, "experiment", "export", "sweep", "--allow-incomplete")
    assert code == 0 and out["runs"] == 3 and out["excluded"] == 5
    manifest = json.loads((sw.root / ".acadus" / "exports" / "sweep" / "bundle.json").read_text())
    assert len(manifest["excluded"]) == 5 and manifest["excluded"][0]["state"] == "pending"


def test_failed_runs_are_left_out_of_the_command(sw, capsys):  # noqa: F811
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("grid: {lr: [0.1, 0.2], depth: [2, 3]}", "grid: {lr: [0.1, 0.2], fail_seed: [1]}"))
    sw.commit_all()
    run_cli(capsys, "experiment", "run", "sweep")
    code, out = run_cli(capsys, "experiment", "export", "sweep", "--allow-incomplete")
    assert out["runs"] == 2 and out["excluded"] == 2 and out["argv"].count("--run") == 2


def test_a_second_export_removes_files_of_runs_no_longer_cited(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    _, first = run_cli(capsys, "experiment", "export", "sweep")
    run_cli(capsys, "experiment", "run", "sweep", "--rerun")
    _, second = run_cli(capsys, "experiment", "export", "sweep")
    directory = sw.root / ".acadus" / "exports" / "sweep"
    names = {p.name for p in directory.glob("sweep-2*.json")}
    assert not names & {p.split("/")[-1] for p in first["files"]}
    assert len(second["files"]) == 8


def test_more_than_the_kb_limit_of_runs_is_refused(sw, capsys, monkeypatch):  # noqa: F811
    finished_sweep(sw, capsys)
    monkeypatch.setattr(bundle, "KB_MAX_RUNS", 5)
    code, out = run_cli(capsys, "experiment", "export", "sweep")
    assert code == 1 and out["code"] == "too-many-runs" and out["limit"] == 5 and "at most 5" in out["reason"]
    assert not (sw.root / ".acadus" / "exports" / "sweep").exists()


def test_exports_over_the_kb_size_limit_are_refused(sw, capsys, monkeypatch):  # noqa: F811
    finished_sweep(sw, capsys)
    monkeypatch.setattr(bundle, "KB_MAX_BYTES", 5000)
    code, out = run_cli(capsys, "experiment", "export", "sweep")
    assert out["code"] == "bundle-too-large" and out["bytes"] > 5000 and "5000" in out["reason"]


def test_one_export_over_the_format_limit_is_refused(sw, capsys, monkeypatch):  # noqa: F811
    finished_sweep(sw, capsys)
    monkeypatch.setattr(runformat, "MAX_EXPORT_BYTES", 500)
    code, out = run_cli(capsys, "experiment", "export", "sweep")
    assert out["code"] == "too-large"


def test_the_real_size_of_a_bundle_is_under_the_limits(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    _, out = run_cli(capsys, "experiment", "export", "sweep")
    assert out["total_bytes"] < bundle.KB_MAX_BYTES and out["runs"] <= bundle.KB_MAX_RUNS
    assert sum(len(open(f, "rb").read()) for f in out["files"]) < bundle.KB_MAX_BYTES * 2


def test_invalid_export_arguments(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    with pytest.raises(SystemExit):
        run_cli(capsys, "experiment", "export", "sweep", "--outcome", "great")


def test_status_view_has_the_shape_the_plugin_reads(sw, capsys):  # noqa: F811
    finished_sweep(sw, capsys)
    _, out = run_cli(capsys, "experiment", "status", "sweep")
    assert set(out) >= {"status", "experiment_id", "producer", "state", "driver", "stopped", "target", "commit", "concurrency", "budget",
                        "tests", "started_at", "ended_at", "started_runs", "counts", "runs", "warnings"}
    assert set(out["runs"][0]) == {"index", "configuration", "params", "seed", "run_id", "state", "reused"}
    assert out["budget"] == {"max_runs": 100} and set(out["counts"]) == {"planned", "pending", "queued", "running", "finished", "failed", "cancelled", "lost"}
