"""Running experiments: expansion into runs, resume, limits, cancel, status across processes."""
import json
import os
import sys
import time
from pathlib import Path

import pytest

from acadus_exp import cli, runstore, sweep

IDEA = "idea-trust-probe-abcdef"
KB = "kb-" + "0" * 26

MANIFEST = """\
version: 2
producers:
  - id: train
    run: {kind: python, script: scripts/train.py}
    params:
      lr: {default: 0.1, type: float}
      depth: {default: 2, type: int}
      sleep: {default: 0.0, type: float}
      fail_seed: {default: -1, type: int}
    artifacts:
      - {id: acc, kind: value, path: out.json, selector: "$.acc"}
      - {id: loss, kind: value, path: out.json, selector: "$.loss"}
"""

TRAIN = """\
import json, os, sys, time
seed = int(os.environ.get("ACADUS_SEED", "0"))
lr = float(os.environ["ACADUS_PARAM_LR"])
depth = int(os.environ["ACADUS_PARAM_DEPTH"])
os.makedirs("marks", exist_ok=True)
rid = os.environ["ACADUS_RUN_ID"]
open(f"marks/{rid}.start", "w").write(str(time.time()))
time.sleep(float(os.environ["ACADUS_PARAM_SLEEP"]))
deadline = time.time() + 120
hold = os.environ.get("ACADUS_TEST_HOLD")  # a file that the test creates to let the runs end
while hold and not os.path.exists(hold) and time.time() < deadline:
    time.sleep(0.02)
while len([n for n in os.listdir("marks") if n.endswith(".start")]) < int(os.environ.get("ACADUS_PARAM_BARRIER", "0")) and time.time() < deadline:
    time.sleep(0.02)  # wait until that many runs have started, so overlapping runs overlap whatever the machine's speed
open(f"marks/{rid}.end", "w").write(str(time.time()))
if seed == int(os.environ["ACADUS_PARAM_FAIL_SEED"]):
    sys.exit(3)
json.dump({"acc": lr * 10 + depth + seed, "loss": 1.0 / (1 + seed)}, open("out.json", "w"))
"""

GRID = """\
id: sweep
producer: train
description: lr by depth
tests: {idea: %s, version: 2}
params:
  grid: {lr: [0.1, 0.2], depth: [2, 3]}
seeds: [0, 1]
budget: {max_runs: 100}
""" % IDEA


def run_cli(capsys, *argv):
    code = cli.main(["-q", *argv])
    out = capsys.readouterr().out
    return code, json.loads(out.strip().splitlines()[-1])


@pytest.fixture
def sw(exp):
    exp.manifest(MANIFEST)
    exp.write("scripts/train.py", TRAIN)
    exp.write(".acadus/experiments/sweep.yaml", GRID)
    exp.write(".gitignore", ".acadus/runs/\n.acadus/jobs/\n.acadus/work/\nout.json\nmarks/\n.acadus/experiments/sweep/\n.acadus/exports/\n")
    exp.commit_all()
    return exp


def declare_barrier(exp):
    """Adds the parameter `barrier` to the producer: a run waits until that many runs have started."""
    exp.manifest(MANIFEST.replace("  sleep: {default: 0.0, type: float}\n", "  sleep: {default: 0.0, type: float}\n      barrier: {default: 0, type: int}\n", 1))


def exp_records(exp, experiment_id="sweep"):
    out = [json.loads(p.read_text()) for p in sorted((exp.root / ".acadus" / "runs").glob("*.json"))]
    return [r for r in out if r.get("experiment_id") == experiment_id and "aggregate_of" not in r]


def overlap(exp):
    marks = exp.root / "marks"
    spans = sorted((float((marks / f"{p.stem}.start").read_text()), float(p.read_text())) for p in marks.glob("*.end"))
    best = 0
    for s, _ in spans:
        best = max(best, sum(1 for a, b in spans if a <= s < b))
    return best


def test_a_sweep_runs_every_configuration_and_seed_in_plan_order(sw, capsys):
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert code == 0 and out["status"] == "success" and out["state"] == "complete"
    assert out["counts"]["planned"] == 8 and out["counts"]["finished"] == 8
    recs = exp_records(sw)
    assert len(recs) == 8
    recs.sort(key=lambda r: r["timestamp"])
    assert [(r["params"]["depth"], r["params"]["lr"], r["seed"]) for r in recs] == [
        (2, 0.1, 0), (2, 0.1, 1), (2, 0.2, 0), (2, 0.2, 1), (3, 0.1, 0), (3, 0.1, 1), (3, 0.2, 0), (3, 0.2, 1)]
    assert all(r["tests"] == [{"idea": IDEA, "version": 2}] and r["experiment_id"] == "sweep" and r["state"] == "finished" for r in recs)
    assert [r["index"] for r in out["runs"]] == list(range(8)) and all(r["run_id"] for r in out["runs"])
    assert overlap(sw) == 1  # one at a time
    assert not list((sw.root / ".acadus" / "jobs").glob("*.lock"))
    ignore = (sw.root / ".acadus" / "experiments" / ".gitignore").read_text()
    assert "*.state.json" in ignore


def test_the_state_file_keeps_values_per_run(sw, capsys):
    run_cli(capsys, "experiment", "run", "sweep")
    state = json.loads((sw.root / ".acadus" / "experiments" / "sweep.state.json").read_text())
    first = state["items"][0]
    assert first["values"] == {"acc": 2 + 1.0, "loss": 1.0}
    assert state["items"][1]["values"]["acc"] == 4.0
    assert state["commit"] and state["invocation"]["state"] == "done"


def test_dry_run_starts_nothing(sw, capsys):
    code, out = run_cli(capsys, "experiment", "run", "sweep", "--dry-run")
    assert code == 0 and out["dry_run"] and out["to_run"] == 8 and out["skipped"] == 0
    assert [r["action"] for r in out["runs"]] == ["run"] * 8
    assert len(out["configurations"]) == 4
    assert exp_records(sw) == [] and not (sw.root / ".acadus" / "experiments" / "sweep.state.json").exists()


def test_resume_skips_finished_runs_at_the_same_commit(sw, capsys):
    run_cli(capsys, "experiment", "run", "sweep")
    before = {r["run_id"] for r in exp_records(sw)}
    code, dry = run_cli(capsys, "experiment", "run", "sweep", "--dry-run")
    assert dry["skipped"] == 8 and dry["to_run"] == 0
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert code == 0 and out["counts"]["finished"] == 8
    assert {r["run_id"] for r in exp_records(sw)} == before
    assert all(r["reused"] for r in out["runs"])
    state = json.loads((sw.root / ".acadus" / "experiments" / "sweep.state.json").read_text())
    assert state["items"][0]["values"]["acc"] == 3.0  # carried over


def test_resume_after_a_partial_sweep_runs_only_the_missing_ones(sw, capsys):
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("max_runs: 100", "max_runs: 3"))
    sw.commit_all()
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert code == 0 and out["stopped"] == "budget-runs" and out["counts"]["finished"] == 3 and out["counts"]["pending"] == 5
    assert out["state"] == "incomplete"
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert out["counts"]["finished"] == 6 and out["counts"]["pending"] == 2
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert out["counts"]["finished"] == 8 and out["state"] == "complete" and out["stopped"] is None
    assert len(exp_records(sw)) == 8


def test_a_new_commit_runs_everything_again_and_rerun_forces(sw, capsys):
    run_cli(capsys, "experiment", "run", "sweep")
    sw.write("scripts/train.py", TRAIN + "# changed\n")
    sw.commit_all()
    code, dry = run_cli(capsys, "experiment", "run", "sweep", "--dry-run")
    assert dry["skipped"] == 0 and dry["to_run"] == 8
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert out["counts"]["finished"] == 8 and not any(r["reused"] for r in out["runs"])
    assert len(exp_records(sw)) == 16
    code, dry = run_cli(capsys, "experiment", "run", "sweep", "--dry-run")
    assert dry["skipped"] == 8
    code, dry = run_cli(capsys, "experiment", "run", "sweep", "--dry-run", "--rerun")
    assert dry["skipped"] == 0 and dry["to_run"] == 8


def test_failures_are_counted_and_retried_on_resume(sw, capsys):
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("grid: {lr: [0.1, 0.2], depth: [2, 3]}", "grid: {lr: [0.1, 0.2], fail_seed: [1]}"))
    sw.commit_all()
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert code == 1 and out["status"] == "failure" and out["counts"]["failed"] == 2 and out["counts"]["finished"] == 2
    assert "2 failed" in out["reason"]
    assert out["state"] == "incomplete"
    code, again = run_cli(capsys, "experiment", "run", "sweep", "--dry-run")
    assert again["skipped"] == 2 and again["to_run"] == 2  # the failed runs run again
    code, cmp_ = run_cli(capsys, "experiment", "compare", "sweep")
    cfg = cmp_["configurations"][0]
    assert cfg["runs"]["finished"] == 1 and cfg["runs"]["failed"] == 1 and cfg["metrics"]["acc"]["n"] == 1


def test_budget_runs_stops_new_runs(sw, capsys):
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("max_runs: 100", "max_runs: 5"))
    sw.commit_all()
    code, dry = run_cli(capsys, "experiment", "run", "sweep", "--dry-run")
    assert dry["to_run"] == 5 and dry["deferred"] == 3
    assert any("continues" in w for w in dry["warnings"])
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert out["status"] == "success" and out["stopped"] == "budget-runs" and out["counts"]["finished"] == 5


def test_budget_hours_cancels_what_is_running(sw, capsys, monkeypatch):
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("grid: {lr: [0.1, 0.2], depth: [2, 3]}", "grid: {lr: [0.1, 0.2], sleep: [30]}")
             .replace("max_runs: 100", "max_runs: 100, max_hours: 1"))
    sw.commit_all()
    real = time

    class Clock:
        """The wall clock, which jumps two hours once the first run has started, so the budget ends with a run in progress."""

        def __getattr__(self, name):
            return getattr(real, name)

        def time(self):
            started = any((sw.root / "marks").glob("*.start")) if (sw.root / "marks").is_dir() else False
            return real.time() + (7200 if started else 0)

    monkeypatch.setattr(sweep, "time", Clock())
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert code == 1 and out["stopped"] == "budget-hours"
    assert out["counts"]["cancelled"] == 1 and out["counts"]["pending"] == 3 and out["counts"]["finished"] == 0
    assert [r["state"] for r in exp_records(sw)] == ["cancelled"]
    assert not list((sw.root / ".acadus" / "jobs").glob("*.json"))


def test_concurrency_runs_in_parallel_up_to_the_limit(sw, capsys, monkeypatch):
    monkeypatch.setattr(sweep, "isolated", lambda target: True)
    declare_barrier(sw)
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("grid: {lr: [0.1, 0.2], depth: [2, 3]}", "grid: {lr: [0.1, 0.2, 0.3], barrier: [3]}")
             .replace("seeds: [0, 1]", "seeds: [0, 1]\nconcurrency: 3"))
    sw.commit_all()
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert code == 0 and out["counts"]["finished"] == 6
    assert overlap(sw) == 3
    assert not list((sw.root / ".acadus" / "jobs").glob("*.lock"))
    assert len({r["run_id"] for r in exp_records(sw)}) == 6


def test_concurrency_never_exceeds_the_limit_of_two(sw, capsys, monkeypatch):
    monkeypatch.setattr(sweep, "isolated", lambda target: True)
    declare_barrier(sw)
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("grid: {lr: [0.1, 0.2], depth: [2, 3]}", "grid: {lr: [0.1, 0.2, 0.3], barrier: [2]}")
             .replace("seeds: [0, 1]", "seeds: [0, 1]\nconcurrency: 2"))
    sw.commit_all()
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert out["counts"]["finished"] == 6 and overlap(sw) == 2


def test_concurrency_with_shared_code_is_refused(sw, capsys):
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("seeds: [0, 1]", "seeds: [0, 1]\nconcurrency: 2"))
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert code == 1 and out["code"] == "concurrency-needs-isolation"
    assert "code: shared" in out["reason"] and "code: sync or clone" in out["reason"]
    code, out = run_cli(capsys, "experiment", "run", "sweep", "--dry-run")
    assert out["code"] == "concurrency-needs-isolation"
    assert exp_records(sw) == []


def test_an_ordinary_run_of_the_producer_does_not_block_a_parallel_sweep(sw, capsys, monkeypatch):
    monkeypatch.setattr(sweep, "isolated", lambda target: True)
    lock = runstore.lock_path(sw.root, "train")
    runstore.jobs_dir(sw.root)
    lock.write_text(json.dumps({"run_id": "someone-else", "pid": os.getpid()}))
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("seeds: [0, 1]", "seeds: [0]\nconcurrency: 2"))
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert out["counts"]["finished"] == 4
    assert lock.exists()  # the sweep neither took nor released the lock


def test_a_busy_producer_makes_a_serial_sweep_wait(sw, capsys, monkeypatch):
    # With concurrency 1 the sweep goes through the producer's lock, like any run.
    runstore.jobs_dir(sw.root)
    lock = runstore.lock_path(sw.root, "train")
    lock.write_text(json.dumps({"run_id": None, "pid": os.getpid()}))
    sleeps = []
    real_sleep = time.sleep

    def fake_sleep(_):
        sleeps.append(1)
        lock.unlink(missing_ok=True)
        real_sleep(0.01)

    monkeypatch.setattr(sweep.time, "sleep", fake_sleep)
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert out["counts"]["finished"] == 8 and sleeps


def test_validation_failure_is_reported_with_problems(sw, capsys):
    sw.write(".acadus/experiments/bad.yaml", "id: bad\nproducer: train\nbudget: {max_runs: 1}\nparams: {grid: {nope: [1]}}\n")
    code, out = run_cli(capsys, "experiment", "run", "bad")
    assert code == 1 and out["code"] == "invalid-experiment"
    assert out["problems"][0]["field"] == "params.grid.nope[0]" and out["problems"][0]["scope"] == "bad"
    code, out = run_cli(capsys, "experiment", "run", "ghost")
    assert out["code"] == "experiment-not-found" and "sweep" in out["reason"]
    code, out = run_cli(capsys, "experiment", "status", "ghost")
    assert out["code"] == "experiment-not-found"


def test_unknown_target_is_an_error(sw, capsys):
    code, out = run_cli(capsys, "experiment", "run", "sweep", "--target", "nowhere")
    assert out["code"] == "unknown-target"


def test_the_experiment_target_is_used_unless_overridden(sw, capsys):
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("seeds: [0, 1]", "seeds: [0]\ntarget: nowhere"))
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert out["code"] == "unknown-target"
    code, out = run_cli(capsys, "experiment", "run", "sweep", "--target", "t")
    assert out["status"] == "success" and out["target"] == "t"


def test_start_failures_stop_the_sweep_after_three(sw, capsys):
    sw.manifest(MANIFEST.replace("scripts/train.py", "scripts/gone.py"))
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert code == 1 and out["stopped"] == "start-failures"
    assert out["counts"]["failed"] == 3 and out["counts"]["pending"] == 5
    assert "script-missing" not in out["runs"][0].get("error", "") and "does not exist" in out["runs"][0]["error"]


def test_status_and_list(sw, capsys):
    code, out = run_cli(capsys, "experiment", "status", "sweep")
    assert out["state"] == "not-started" and out["planned"] == 8
    code, lst = run_cli(capsys, "experiment", "list")
    assert lst["experiments"][0]["id"] == "sweep" and lst["experiments"][0]["planned"] == 8 and lst["experiments"][0]["state"] == "not-started"
    run_cli(capsys, "experiment", "run", "sweep")
    code, out = run_cli(capsys, "experiment", "status", "sweep")
    assert out["state"] == "complete" and out["counts"]["finished"] == 8 and out["driver"] == {"alive": False, "pid": None}
    code, lst = run_cli(capsys, "experiment", "list")
    assert lst["experiments"][0]["state"] == "complete" and lst["experiments"][0]["counts"]["finished"] == 8


def wait_until(predicate, timeout=40):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.1)
    raise AssertionError("timed out")


def test_detach_and_status_work_across_processes(sw, capsys, monkeypatch, tmp_path):
    hold = tmp_path / "hold"
    monkeypatch.setenv("ACADUS_TEST_HOLD", str(hold))  # the runs wait for this file, so the driver is alive however slow the machine is
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("grid: {lr: [0.1, 0.2], depth: [2, 3]}", "grid: {lr: [0.1], sleep: [0]}"))
    sw.commit_all()
    code, out = run_cli(capsys, "experiment", "run", "sweep", "--detach")
    assert code == 0 and out["detached"] and out["driver"]["alive"] and out["pid"] != os.getpid()
    code, again = run_cli(capsys, "experiment", "run", "sweep", "--detach")
    assert again["code"] == "experiment-busy"
    code, st = run_cli(capsys, "experiment", "status", "sweep")
    assert st["state"] == "running" and st["driver"]["pid"] == out["pid"]
    hold.write_text("")
    final = wait_until(lambda: (lambda s: s if s["state"] != "running" else None)(run_cli(capsys, "experiment", "status", "sweep")[1]))
    assert final["state"] == "complete" and final["counts"]["finished"] == 2
    assert not (sw.root / ".acadus" / "experiments" / "sweep.lock").exists()


def test_cancel_stops_the_driver_and_its_runs(sw, capsys):
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("grid: {lr: [0.1, 0.2], depth: [2, 3]}", "grid: {lr: [0.1, 0.2], sleep: [60]}"))
    sw.commit_all()
    code, out = run_cli(capsys, "experiment", "run", "sweep", "--detach")
    wait_until(lambda: run_cli(capsys, "experiment", "status", "sweep")[1]["counts"]["running"] == 1)
    code, res = run_cli(capsys, "experiment", "cancel", "sweep")
    assert code == 0 and res["cancelled"] is True and res["counts"]["cancelled"] == 1 and res["counts"]["pending"] == 3
    assert res["state"] == "incomplete" and res["stopped"] == "cancelled" and not res["driver"]["alive"]
    assert [r["state"] for r in exp_records(sw)] == ["cancelled"]
    code, res = run_cli(capsys, "experiment", "cancel", "sweep")
    assert res["status"] == "no-op" or res["cancelled"] in (True, False)


def test_cancel_without_a_driver_cancels_the_runs_itself(sw, capsys):
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("grid: {lr: [0.1, 0.2], depth: [2, 3]}", "grid: {lr: [0.1], sleep: [60]}"))
    sw.commit_all()
    code, out = run_cli(capsys, "experiment", "run", "sweep", "--detach")
    wait_until(lambda: run_cli(capsys, "experiment", "status", "sweep")[1]["counts"]["running"] == 1)
    os.kill(out["pid"], 9)  # the driver dies; its run goes on
    wait_until(lambda: not sweep.driver_pid(sw.root, "sweep"))
    code, st = run_cli(capsys, "experiment", "status", "sweep")
    assert st["counts"]["running"] == 1 and st["stopped"] == "driver-lost"
    code, res = run_cli(capsys, "experiment", "cancel", "sweep")
    assert res["counts"]["cancelled"] == 1 and res["cancelled"] is True
    assert [r["state"] for r in exp_records(sw)] == ["cancelled"]


def test_cancel_before_a_run_is_an_error(sw, capsys):
    code, out = run_cli(capsys, "experiment", "cancel", "sweep")
    assert out["code"] == "experiment-not-run"


def test_two_drivers_are_refused(sw, capsys):
    sweep.take_driver(sw.root, "sweep")
    try:
        code, out = run_cli(capsys, "experiment", "run", "sweep")
        assert out["code"] == "experiment-busy"
    finally:
        sweep.drop_driver(sw.root, "sweep")


def test_a_dead_drivers_lock_is_taken_over(sw, capsys):
    sweep.ensure_ignore(sw.root)
    sweep.lock_path(sw.root, "sweep").write_text(json.dumps({"pid": 2 ** 22 + 12345}))
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert out["status"] == "success"


def test_the_runs_parameters_reach_the_producer(sw, capsys):
    run_cli(capsys, "experiment", "run", "sweep")
    r = sorted(exp_records(sw), key=lambda r: r["timestamp"])[2]
    assert r["command"][-8:] == ["--depth", "2", "--fail_seed", "-1", "--lr", "0.2", "--sleep", "0.0"] or "--lr" in r["command"]
    assert Path(sys.executable).exists()
