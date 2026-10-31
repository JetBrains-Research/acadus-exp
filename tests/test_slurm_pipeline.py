"""The slurm scheduler end to end against `fakeslurm.py`: sbatch scripts, states, TIMEOUT, OUT_OF_MEMORY, cancel, node loss, reconnect."""
import json
import os
import sys
from pathlib import Path

import pytest

import remote_scenarios as sc
import slurm_scenarios as ss
from acadus_exp import registry, runs
from acadus_exp.interfaces import HostError


@pytest.fixture
def remote(exp, tmp_path, monkeypatch, fake_slurm):
    monkeypatch.setitem(registry.BUILTINS["host"], "ssh", "fakehost:FakeSsh")
    runs._HOSTS.clear()
    work = tmp_path / "remote" / "work"
    scratch = tmp_path / "remote" / "scratch"
    scratch.mkdir(parents=True)

    def set_target(extra: str = "", env: str | None = None, scheduler: str | None = None) -> None:
        exp.compute(f"targets:\n  rt:\n    host: {{ssh: fake-box}}\n    workdir: {work}\n    scheduler: {scheduler or ss.sched(partition='cpu')}\n"
                    f"    env_vars: [ACADUS_TEST_SECRET]\n    helper_python: {sys.executable}\n"
                    f"    env: {env or '{kind: bare, interpreter: ' + sys.executable + '}'}\n{extra}default: rt\n")

    import subprocess

    def sh(script: str) -> str:
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True).stdout

    here = str(Path(__file__).parent)
    patch = ("import sys; sys.path.insert(0, %r); from acadus_exp import registry, cli; "
             "registry.BUILTINS['host']['ssh'] = 'fakehost:FakeSsh'; sys.exit(cli.main(sys.argv[1:]))" % here)
    r = sc.Remote("rt", str(work), str(scratch), sh, set_target, command=(sys.executable, "-c", patch))
    r.state = fake_slurm
    yield r
    runs._HOSTS.clear()


@pytest.fixture(autouse=True)
def quick_settle(monkeypatch):
    from acadus_exp.schedulers import slurm
    import time
    real = time.sleep
    monkeypatch.setattr(slurm, "_pause", lambda s: real(min(s, 0.05)))


def run_dir_of(rec: dict) -> str:
    return rec["cwd"].rsplit("/code", 1)[0]


def test_a_dirty_tree_runs_through_slurm_like_through_direct(exp, remote, capsys, monkeypatch):
    out = sc.full_run(exp, remote, capsys, monkeypatch)
    rec = exp.record(out["run_id"])
    assert rec["job_id"].isdigit() and rec["scheduler_state"] == "COMPLETED"
    assert rec["target"]["scheduler"]["kind"] == "slurm"


def test_a_secret_never_reaches_the_script_a_command_line_or_a_file(exp, remote, capsys, monkeypatch):
    ss.secrets_stay_off_disk(exp, remote, capsys, monkeypatch)


def test_detach_then_status_from_a_new_process(exp, remote, capsys):
    ss.detach_new_process(exp, remote, capsys)


def test_cancel_a_running_job(exp, remote, capsys):
    ss.cancel_running(exp, remote, capsys)


def test_a_queued_job_shows_slurms_reason_and_can_be_cancelled(exp, remote, capsys):
    (remote.state / "hold").touch()
    ss.queued_then_cancelled(exp, remote, capsys, scheduler={"partition": "cpu"})


def test_a_data_mapping(exp, remote, capsys):
    sc.data_mapping(exp, remote, capsys)


def test_timeout_is_failed_with_the_slurm_state(exp, remote, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SLURM_SCENARIO", "timeout")
    ss.timeout_run(exp, remote, capsys, time_limit="00:01:00")


def test_out_of_memory_is_failed_with_the_slurm_state(exp, remote, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SLURM_SCENARIO", "oom")
    rec = ss.oom_run(exp, remote, capsys, mem="100M")
    assert rec["exit_code"] == 137


def test_node_failure_is_failed_with_the_slurm_state(exp, remote, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SLURM_SCENARIO", "nodefail")
    ss.setup(exp, remote)
    out, rec = ss.run_to_end(exp, capsys, "sleepy")
    assert rec["state"] == "failed" and rec["scheduler_state"] == "NODE_FAIL", rec
    assert "NODE_FAIL" in out["reason"]
    assert not (exp.root / ".acadus" / "jobs" / f"{rec['run_id']}.json").exists()


def test_a_job_slurm_has_forgotten_is_lost_and_keeps_its_job_file(exp, remote, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SLURM_SCENARIO", "lostnode")
    ss.setup(exp, remote)
    run_id = ss.start_detached(capsys, "sleepy")
    got = ss.wait_state(capsys, run_id, {"lost"}, 60)
    assert got["state"] == "lost"
    assert (exp.root / ".acadus" / "jobs" / f"{run_id}.json").exists()
    assert exp.record(run_id)["state"] == "lost"


def test_without_accounting_the_helpers_status_file_still_finishes_the_run(exp, remote, capsys):
    (remote.state / "nosacct").touch()
    (remote.state / "forget").touch()
    ss.setup(exp, remote)
    out, rec = ss.run_to_end(exp, capsys, "quick")
    assert out["state"] == "finished" and "scheduler_state" not in rec


def test_sbatch_refusing_the_job_fails_the_run_and_frees_the_lock(exp, remote, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SLURM_FAIL_SBATCH", "1")
    ss.setup(exp, remote)
    code, out = sc.cli_json(capsys, "run", "quick", "--target", "rt")
    assert code == 1 and out["code"] == "submit-failed" and "Invalid account" in out["reason"], out
    rec = exp.record(exp.run_ids()[0])
    assert rec["state"] == "failed"
    assert not (exp.root / ".acadus" / "jobs" / "quick.lock").exists()


def test_the_script_holds_the_settings(exp, remote, capsys):
    ss.setup(exp, remote, partition="cpu", account="testbed", time="00:07:00", cpus=2, mem="3G", gpus=1)
    out, rec = ss.run_to_end(exp, capsys, "quick")
    text = (Path(run_dir_of(rec)) / "job.sbatch").read_text()
    for line in ("--partition=cpu", "--account=testbed", "--time=00:07:00", "--cpus-per-task=2", "--mem=3G", "--gres=gpu:1"):
        assert f"#SBATCH {line}" in text, text


def test_a_dropped_connection_while_waiting_is_retried(exp, remote, capsys, monkeypatch):
    import fakehost
    ss.setup(exp, remote)
    run_id = ss.start_detached(capsys, "quick")
    real = fakehost.FakeSsh.run
    state = {"down": 6}

    def flaky(self, argv, **kw):
        if state["down"] > 0 and argv and "squeue" in str(argv[0]):
            state["down"] -= 1
            raise HostError("the connection to 'fake-box' failed (Connection reset)", code="host-unreachable")
        return real(self, argv, **kw)

    monkeypatch.setattr(fakehost.FakeSsh, "run", flaky)
    from acadus_exp import registry as reg_mod
    rec = runs.wait_run(exp.root, run_id, reg_mod.discover(), sleep=lambda s: None)
    assert rec.state == "finished" and state["down"] == 0


def test_status_says_the_job_keeps_running_when_the_host_cannot_be_reached(exp, remote, capsys, monkeypatch):
    import fakehost
    (remote.state / "hold").touch()
    ss.setup(exp, remote)
    run_id = ss.start_detached(capsys, "quick")

    def down(self, *a, **kw):
        raise HostError("the connection to 'fake-box' failed (Connection timed out)", code="host-unreachable")

    monkeypatch.setattr(fakehost.FakeSsh, "run", down)
    monkeypatch.setattr(fakehost.FakeSsh, "read_range", down, raising=False)
    code, out = sc.cli_json(capsys, "status", run_id)
    assert code == 1 and out["code"] == "host-unreachable" and "keeps running" in out["reason"], out
    code, out = sc.cli_json(capsys, "status")
    assert code == 0 and out["problems"] and out["problems"][0]["run_id"] == run_id
    assert (exp.root / ".acadus" / "jobs" / f"{run_id}.json").exists()


def test_waiting_gives_up_after_the_patience_and_says_how_to_resume(exp, remote, capsys, monkeypatch):
    import fakehost
    (remote.state / "hold").touch()
    ss.setup(exp, remote)
    run_id = ss.start_detached(capsys, "quick")

    def down(self, *a, **kw):
        raise HostError("the connection to 'fake-box' failed (Connection reset)", code="host-unreachable")

    monkeypatch.setattr(fakehost.FakeSsh, "run", down)
    monkeypatch.setattr(fakehost.FakeSsh, "read_range", down, raising=False)
    ticks = iter(range(0, 10_000, 100))
    from acadus_exp.errors import ExpError
    with pytest.raises(ExpError, match="keeps running there") as e:
        runs.wait_run(exp.root, run_id, registry.discover(), sleep=lambda s: None, patience=250, clock=lambda: next(ticks))
    assert e.value.extra["code"] == "host-unreachable"


def test_runs_active_leaves_out_ended_runs(exp, remote, capsys):
    ss.setup(exp, remote)
    ss.run_to_end(exp, capsys, "quick")
    _, out = sc.cli_json(capsys, "runs", "--active")
    assert out["runs"] == []
    _, out = sc.cli_json(capsys, "runs")
    assert len(out["runs"]) == 1 and out["runs"][0]["scheduler_state"] == "COMPLETED"
    assert json.dumps(out)


def test_a_sweep_on_a_slurm_target_is_one_job_array(exp, remote, capsys, monkeypatch):
    ss.array_sweep(exp, remote, capsys, monkeypatch, scheduler={"partition": "cpu"})


def test_a_sweep_with_concurrency_one_runs_the_array_one_task_at_a_time(exp, remote, capsys, monkeypatch):
    out = ss.array_sweep(exp, remote, capsys, monkeypatch, concurrency=1, scheduler={"partition": "cpu"})
    assert out["concurrency"] == 1


def test_cancelling_an_experiment_cancels_the_array(exp, remote, capsys, monkeypatch):
    monkeypatch.setenv("ACADUS_TEST_FAKE_SSH", "1")  # the detached driver is a new process
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parent / "fakessh_site") + os.pathsep + os.environ.get("PYTHONPATH", ""))
    (remote.state / "hold").touch()
    ss.sweep_project(exp, remote, sleep=1.0, concurrency=2, partition="cpu")
    code, out = sc.cli_json(capsys, "experiment", "run", "sweep", "--target", "rt", "--detach")
    assert code == 0, out
    import time
    deadline = time.time() + 60
    while time.time() < deadline:
        _, seen = sc.cli_json(capsys, "experiment", "status", "sweep")
        if [r["state"] for r in seen.get("runs", [])].count("queued") == 4 and all(r.get("scheduler_detail") for r in seen["runs"]):
            break
        time.sleep(0.5)
    assert seen["runs"] and {r.get("scheduler_detail") for r in seen["runs"]} == {"Resources"} and {r.get("scheduler_state") for r in seen["runs"]} == {"PENDING"}, seen
    code, res = sc.cli_json(capsys, "experiment", "cancel", "sweep")
    assert code == 0 and res["counts"]["cancelled"] == 4, res
    recs = [exp.record(r["run_id"]) for r in res["runs"]]
    assert {r["scheduler_state"] for r in recs} == {"CANCELLED"} and "started_at" not in recs[0]
    assert not list((exp.root / ".acadus" / "jobs").glob("*.json"))


def test_an_array_that_sbatch_refuses_fails_every_run_and_stops_the_sweep(exp, remote, capsys, monkeypatch):
    monkeypatch.setenv("FAKE_SLURM_FAIL_SBATCH", "1")
    ss.sweep_project(exp, remote, partition="cpu")
    code, out = sc.cli_json(capsys, "experiment", "run", "sweep", "--target", "rt")
    assert code == 1 and out["counts"]["failed"] == 4 and out["stopped"] == "start-failures", out
    assert {exp.record(i)["state"] for i in exp.run_ids()} == {"failed"}
    assert not list((exp.root / ".acadus" / "jobs").glob("*.json"))
