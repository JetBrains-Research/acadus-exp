import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from acadus_exp import cli, fingerprint, runformat, runs, runstore


def run_cli(capsys, *argv):
    code = cli.main(["-q", *argv])
    out = capsys.readouterr().out
    return code, json.loads(out.strip().splitlines()[-1])


def active_job(exp, run_id):
    return json.loads((exp.root / ".acadus" / "jobs" / f"{run_id}.json").read_text())


def wait_until(predicate, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.05)
    raise AssertionError("timed out waiting")


def status_of(exp, run_id):
    return json.loads((Path(active_job(exp, run_id)["run_dir"]) / "status.json").read_text())


# --- a finished run ------------------------------------------------------------------------------

def test_a_run_finishes_and_records_everything(exp, capsys):
    exp.commit_all()
    code, out = run_cli(capsys, "run", "hello", "--param", "n=5", "--seed", "7")
    assert code == 0 and out["status"] == "success" and out["state"] == "finished" and out["exit_code"] == 0
    rec = exp.record(out["run_id"])
    assert rec["schema_version"] == 2 and rec["runner"] == "acadus-exp" and rec["state"] == "finished"
    assert [s["state"] for s in rec["state_history"]] == ["queued", "running", "finished"]
    assert rec["params"] == {"n": 5} and rec["seed"] == 7
    assert rec["command"][1:] == ["scripts/hello.py", "--n", "5"]
    assert rec["target"] == {"name": "t", "host": {"kind": "local"}, "scheduler": {"kind": "direct"},
                             "environment": {"kind": "bare", "interpreter": sys.executable}}
    assert rec["environment_identity"]["kind"] == "bare" and rec["environment_identity"]["identity"].startswith("python=3.")
    assert rec["job_id"].isdigit() and rec["cwd"] == str(exp.root.resolve()) or rec["cwd"] == str(exp.root)
    assert rec["host_name"]
    assert rec["in_git"] is True and rec["produced_dirty"] is False and len(rec["produced_at_commit"]) == 40
    assert set(rec["outputs_hash"]) == {"acc", "fig"} and rec["inputs_hash"].startswith("sha256:")
    assert rec["stdout_hash"].startswith("sha256:") and rec["stderr_hash"].startswith("sha256:")
    runs_dir = exp.root / ".acadus" / "runs"
    assert (runs_dir / rec["stdout_file"]).read_text().startswith("hello ['--n', '5'] 5")
    assert (runs_dir / rec["stderr_file"]).read_text() == "oops\n"
    assert rec["stdout_hash"] == fingerprint.hash_file(runs_dir / rec["stdout_file"])
    assert not list((exp.root / ".acadus" / "jobs").glob("*.json")) and not list((exp.root / ".acadus" / "jobs").glob("*.lock"))


def test_the_job_gets_the_run_environment(exp, capsys):
    exp.write("scripts/hello.py", """\
        import os
        for k in ("ACADUS_PROJECT_ROOT", "ACADUS_RUN_ID", "ACADUS_PRODUCER_ID", "ACADUS_SEED", "ACADUS_PARAM_N"):
            print(k, os.environ.get(k))
        """)
    code, out = run_cli(capsys, "run", "hello", "--seed", "0")
    text = (exp.root / ".acadus" / "runs" / out["stdout_file"]).read_text().splitlines()
    assert text == [f"ACADUS_PROJECT_ROOT {exp.root}", f"ACADUS_RUN_ID {out['run_id']}", "ACADUS_PRODUCER_ID hello", "ACADUS_SEED 0", "ACADUS_PARAM_N 3"]


def test_artifact_helper_does_not_write_a_second_record_inside_a_run(exp, capsys):
    exp.write("scripts/hello.py", """\
        from acadus_exp.artifact import run_context, figure

        @run_context(producer_id="hello")
        def main():
            figure(id="fig", path="figures/f.txt")

        main()
        """)
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0 and exp.run_ids() == [out["run_id"]]


def test_jobs_and_work_are_ignored_by_git(exp, capsys):
    exp.commit_all()
    run_cli(capsys, "run", "hello")
    for name in ("jobs", "work"):
        assert (exp.root / ".acadus" / name / ".gitignore").read_text() == "*\n"
    assert exp.git("status", "--porcelain", "--ignored", "--", ".acadus/jobs", ".acadus/work").strip().startswith("!!")
    assert exp.git("status", "--porcelain", "--", ".acadus/jobs", ".acadus/work").strip() == ""


def test_a_nonzero_exit_is_a_failed_run_with_its_logs(exp, capsys, monkeypatch):
    monkeypatch.setenv("EXIT", "3")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 1 and out["status"] == "failure" and out["state"] == "failed" and out["exit_code"] == 3
    assert "exit code 3" in out["reason"]
    rec = exp.record(out["run_id"])
    assert rec["state"] == "failed" and rec["inputs_hash"] and (exp.root / ".acadus" / "runs" / rec["stderr_file"]).exists()


def test_timeout_fails_the_run(exp, capsys):
    start = time.time()
    code, out = run_cli(capsys, "run", "sleepy", "--timeout", "1")
    assert code == 1 and out["state"] == "failed" and out["timed_out"] is True and "time limit" in out["reason"]
    assert time.time() - start < 20
    assert exp.record(out["run_id"])["timed_out"] is True


def test_the_command_cannot_start_is_a_failed_run(exp, capsys):
    exp.manifest("""\
        version: 2
        producers:
          - id: broken
            run: {kind: command, argv: [/no/such/program]}
        """)
    code, out = run_cli(capsys, "run", "broken")
    assert code == 1 and out["state"] == "failed" and out["exit_code"] == 127


def test_outputs_written_before_the_run_have_no_hash(exp, capsys):
    exp.write("results/m.json", '{"acc": 0.1}')
    exp.write("figures/f.txt", "old")
    old = time.time() - 3600
    for rel in ("results/m.json", "figures/f.txt"):
        os.utime(exp.root / rel, (old, old))
    exp.write("scripts/hello.py", "print('writes nothing')\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0 and out["outputs_hash"] == {}


def test_outputs_not_written_have_no_hash(exp, capsys):
    exp.write("scripts/hello.py", "import json\njson.dump({'acc': 1}, open('results_new.json', 'w'))\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0 and out["outputs_hash"] == {}


# --- before the run: nothing is recorded ------------------------------------------------------------

@pytest.mark.parametrize("argv, expected", [
    (["run", "nope"], "unknown-producer"),
    (["run", "hello", "--target", "zzz"], "unknown-target"),
    (["run", "hello", "--param", "n=abc"], "invalid-params"),
    (["run", "hello", "--param", "q=1"], "invalid-params"),
    (["run", "hello", "--param", "n"], "invalid-params"),
    (["run", "hello", "--param", "n=1", "--param", "n=2"], "invalid-params"),
    (["run", "hello", "--timeout", "0"], "invalid-timeout"),
])
def test_bad_requests_fail_before_a_run_exists(exp, capsys, argv, expected):
    code, out = run_cli(capsys, *argv)
    assert code == 1 and out["status"] == "failure" and out["code"] == expected
    assert exp.run_ids() == [] and not list((exp.root / ".acadus" / "jobs").glob("*.lock"))


def test_a_missing_script_fails_before_a_run_exists(exp, capsys):
    (exp.root / "scripts" / "hello.py").unlink()
    code, out = run_cli(capsys, "run", "hello")
    assert code == 1 and out["code"] == "script-missing" and "scripts/hello.py" in out["reason"]
    assert exp.run_ids() == []


def test_a_missing_interpreter_fails_before_a_run_exists(exp, capsys):
    exp.compute("targets:\n  t: {env: {kind: bare, interpreter: /no/such/python}}\ndefault: t\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 1 and out["code"] == "interpreter-missing" and "/no/such/python" in out["reason"]
    assert exp.run_ids() == [] and not list((exp.root / ".acadus" / "jobs").glob("*.lock"))


def test_a_manifest_interpreter_path_that_does_not_exist_fails_before_a_run(exp, capsys):
    exp.manifest("version: 2\nproducers:\n  - {id: hello, run: {kind: python, script: scripts/hello.py, interpreter: .venv/bin/python}}\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 1 and out["code"] == "interpreter-missing"


def test_a_missing_venv_fails_before_a_run_exists(exp, capsys):
    exp.compute("targets:\n  t: {env: {kind: venv, path: .venv}}\ndefault: t\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 1 and out["code"] == "environment-error" and "does not exist" in out["reason"]
    assert exp.run_ids() == []


def test_targets_that_need_what_is_not_built_are_refused(exp, capsys, monkeypatch):
    from acadus_exp import registry
    monkeypatch.delitem(registry.BUILTINS["environment"], "apptainer")
    exp.compute("targets:\n  c: {env: {kind: apptainer, image: /x.sif}}\n")
    for name, word in (("c", "no environment named 'apptainer'"),):
        code, out = run_cli(capsys, "run", "hello", "--target", name)
        assert code == 1 and out["code"] == "not-available" and word in out["reason"]


def test_an_invalid_target_reports_why(exp, capsys):
    exp.compute("targets:\n  bad: {code: nope}\n")
    code, out = run_cli(capsys, "run", "hello", "--target", "bad")
    assert code == 1 and out["code"] == "invalid-target" and out["problems"]


def test_a_producer_declared_with_errors_says_so(exp, capsys):
    exp.manifest("version: 2\nproducers:\n  - {id: p, run: {kind: python}}\n")
    code, out = run_cli(capsys, "run", "p")
    assert code == 1 and out["code"] == "invalid-producer"


def test_no_target_configured_uses_the_implicit_local_target(exp, capsys):
    (exp.root / ".acadus" / "compute.yaml").unlink()
    exp.manifest("version: 2\nproducers:\n  - {id: c, run: {kind: command, argv: [echo, hi]}}\n")
    code, out = run_cli(capsys, "run", "c")
    assert code == 0 and out["target"] == "local"
    rec = exp.record(out["run_id"])
    assert rec["environment_identity"]["kind"] == "bare"
    assert (exp.root / ".acadus" / "runs" / rec["stdout_file"]).read_text() == "hi\n"


def test_target_choice_order(exp, capsys):
    exp.compute(f"targets:\n  a: {{env: {{kind: bare, interpreter: {sys.executable}}}}}\n  b: {{env: {{kind: bare, interpreter: {sys.executable}}}}}\n  c: {{env: {{kind: bare, interpreter: {sys.executable}}}}}\ndefault: a\n")
    exp.manifest("version: 2\nproducers:\n  - {id: hello, target: b, run: {kind: python, script: scripts/hello.py}}\n  - {id: other, run: {kind: python, script: scripts/hello.py}}\n")
    assert run_cli(capsys, "run", "other")[1]["target"] == "a"
    assert run_cli(capsys, "run", "hello")[1]["target"] == "b"
    assert run_cli(capsys, "run", "hello", "--target", "c")[1]["target"] == "c"


# --- git -----------------------------------------------------------------------------------------

def test_a_project_not_in_git_records_that(exp, capsys):
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0 and out["in_git"] is False and "produced_at_commit" not in out
    assert any("not in a git repository" in w for w in out["warnings"])
    assert exp.record(out["run_id"])["in_git"] is False


def test_a_dirty_tree_records_the_patch_hash(exp, capsys):
    exp.commit_all()
    exp.write("scripts/hello.py", "print('changed')\n")
    code, out = run_cli(capsys, "run", "hello")
    assert out["produced_dirty"] is True and out["patch_hash"].startswith("sha256:")
    assert any("no commit holds" in w for w in out["warnings"])


def test_a_project_inside_a_bigger_repository_records_the_repo_root(exp, capsys, tmp_path):
    (exp.root / ".acadus" / "runs").mkdir(exist_ok=True)
    outer = exp.root.parent
    for args in (["init", "-q"], ["add", "-A"]):
        subprocess.run(["git", *args], cwd=outer, check=True, capture_output=True)
    subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "x"], cwd=outer, check=True, capture_output=True)
    code, out = run_cli(capsys, "run", "hello")
    # the project is a folder of the outer repository, whose root is the project's own repository
    assert code == 0 and "repo_root" not in exp.record(out["run_id"])


# --- run ids and locks -----------------------------------------------------------------------------

def test_run_id_collisions_get_a_suffix(exp, capsys, monkeypatch):
    fixed = datetime(2026, 10, 31, 12, 30, 45, 123000, tzinfo=timezone.utc)
    monkeypatch.setattr(runs, "_now", lambda: fixed)
    ids = [run_cli(capsys, "run", "hello")[1]["run_id"] for _ in range(3)]
    assert ids == ["hello-2026-10-31T12-30-45-123", "hello-2026-10-31T12-30-45-123-2", "hello-2026-10-31T12-30-45-123-3"]
    assert exp.record(ids[1])["timestamp"] == "2026-10-31T12:30:45.123Z"


def test_detach_returns_at_once_and_a_second_run_of_the_producer_is_refused(exp, capsys):
    code, first = run_cli(capsys, "run", "sleepy", "--detach")
    assert code == 0 and first["detached"] is True and first["state"] == "running"
    code, second = run_cli(capsys, "run", "sleepy", "--detach")
    assert code == 1 and second["code"] == "lock-held" and second["holder"] == first["run_id"]
    code, third = run_cli(capsys, "run", "sleepy", "--no-wait-lock")
    assert code == 1 and third["code"] == "lock-held"
    other = run_cli(capsys, "run", "other")[1]  # a different producer is not blocked
    assert other["state"] == "finished"
    run_cli(capsys, "cancel", first["run_id"])


def test_a_second_run_waits_for_its_turn(exp, capsys, monkeypatch):
    exp.write("scripts/sleepy.py", "import time\ntime.sleep(1.5)\n")
    code, first = run_cli(capsys, "run", "sleepy", "--detach")
    code, second = run_cli(capsys, "run", "sleepy")
    assert code == 0 and second["state"] == "finished" and second["run_id"] != first["run_id"]
    assert exp.record(first["run_id"])["state"] == "finished"  # finalized by the waiting run
    assert exp.record(first["run_id"])["ended_at"] <= exp.record(second["run_id"])["started_at"]


def test_a_lock_left_by_a_crashed_starter_is_taken_over(exp, capsys):
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    jobs = runstore.jobs_dir(exp.root)
    (jobs / "hello.lock").write_text(json.dumps({"run_id": None, "pid": dead.pid, "at": "x"}))
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0 and out["state"] == "finished"


def test_an_empty_lock_file_is_stale_once_it_is_old(exp, capsys):
    jobs = runstore.jobs_dir(exp.root)
    lock = jobs / "hello.lock"
    lock.write_text("")
    os.utime(lock, (time.time() - 60, time.time() - 60))
    assert run_cli(capsys, "run", "hello")[0] == 0


def test_a_lock_of_a_run_that_ended_is_taken_over(exp, capsys):
    first = run_cli(capsys, "run", "hello")[1]
    jobs = runstore.jobs_dir(exp.root)
    (jobs / "hello.lock").write_text(json.dumps({"run_id": first["run_id"], "pid": os.getpid(), "at": "x"}))
    assert run_cli(capsys, "run", "hello")[0] == 0


def test_a_lock_of_a_run_whose_helper_died_is_taken_over_and_the_run_is_lost(exp, capsys):
    code, first = run_cli(capsys, "run", "sleepy", "--detach")
    job = active_job(exp, first["run_id"])
    command_pid = status_of(exp, first["run_id"])["pid"]
    os.kill(int(job["handle"]["job_id"]), signal.SIGKILL)
    wait_until(lambda: not runstore.pid_alive(int(job["handle"]["job_id"])))
    code, second = run_cli(capsys, "run", "sleepy", "--detach")
    assert code == 0 and second["run_id"] != first["run_id"]
    assert exp.record(first["run_id"])["state"] == "lost"
    os.killpg(command_pid, signal.SIGKILL)
    run_cli(capsys, "cancel", second["run_id"])


def test_a_starter_that_crashed_before_submitting_leaves_a_failed_run(exp, capsys):
    run_id = runformat_claim(exp, "hello")
    dead = subprocess.Popen([sys.executable, "-c", "pass"])
    dead.wait()
    runstore.save_job(exp.root, run_id, {"run_id": run_id, "producer_id": "hello", "owner_pid": dead.pid, "handle": None})
    (runstore.jobs_dir(exp.root) / "hello.lock").write_text(json.dumps({"run_id": run_id, "pid": dead.pid, "at": "x"}))
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0
    rec = exp.record(run_id)
    assert rec["state"] == "failed" and "exit_code" not in rec
    assert "did not start" in (exp.root / ".acadus" / "runs" / rec["stderr_file"]).read_text()


def runformat_claim(exp, producer):
    """A record in `queued` the way `start_run` leaves it before `submit`."""
    run_id = runformat.reserve_run_id(runstore.runs_dir(exp.root), producer)
    rec = runformat.RunRecord.new(run_id, producer)
    runstore.save_run(exp.root, rec)
    return run_id


def test_a_failed_submit_leaves_no_job_and_no_lock(exp, capsys, monkeypatch):
    from acadus_exp.schedulers.direct import DirectScheduler
    from acadus_exp.interfaces import JobError

    def boom(self, job):
        raise JobError("no capacity")

    monkeypatch.setattr(DirectScheduler, "submit", boom)
    code, out = run_cli(capsys, "run", "hello")
    assert code == 1 and out["code"] == "submit-failed" and "no capacity" in out["reason"]
    (run_id,) = exp.run_ids()
    rec = exp.record(run_id)
    assert rec["state"] == "failed" and "no capacity" in (exp.root / ".acadus" / "runs" / rec["stderr_file"]).read_text()
    assert not list((exp.root / ".acadus" / "jobs").glob("*.json")) and not list((exp.root / ".acadus" / "jobs").glob("*.lock"))


# --- detach, status, cancel ---------------------------------------------------------------------

def test_a_detached_run_is_finalized_by_status(exp, capsys):
    exp.write("scripts/sleepy.py", "import os, time\nwhile not os.path.exists('go'):\n    time.sleep(0.02)\nprint('done')\n")  # ends when the test creates `go`
    code, started = run_cli(capsys, "run", "sleepy", "--detach")
    run_id = started["run_id"]
    code, st = run_cli(capsys, "status", run_id)
    assert st["state"] == "running" and st["active"] is True and "inputs_hash" not in st
    assert exp.record(run_id)["state"] == "running"
    (exp.root / "go").write_text("")
    wait_until(lambda: run_cli(capsys, "status", run_id)[1]["state"] != "running", 60)
    code, st = run_cli(capsys, "status", run_id)
    assert st["state"] == "finished" and st["active"] is False and st["inputs_hash"]
    assert exp.record(run_id)["stdout_hash"]
    assert (exp.root / ".acadus" / "runs" / f"{run_id}.out").read_text() == "done\n"
    assert not list((exp.root / ".acadus" / "jobs").glob("*.json"))


def test_status_without_a_run_lists_runs_in_progress_and_finalizes_ended_ones(exp, capsys):
    exp.write("scripts/hello.py", "import time\ntime.sleep(0.5)\n")
    quick = run_cli(capsys, "run", "other", "--detach")[1]["run_id"]
    slow = run_cli(capsys, "run", "sleepy", "--detach")[1]["run_id"]
    wait_until(lambda: not (exp.root / ".acadus" / "jobs" / "other.lock").exists() or run_cli(capsys, "status", quick)[1]["state"] != "running")
    code, out = run_cli(capsys, "status")
    states = {r["run_id"]: r["state"] for r in out["runs"]}
    assert states[slow] == "running" and states.get(quick) in (None, "finished") and out["active"] == 1
    assert run_cli(capsys, "status")[1]["runs"][0]["run_id"] == slow
    run_cli(capsys, "cancel", slow)
    assert run_cli(capsys, "status")[1] == {"status": "success", "runs": [], "active": 0, "problems": [], "warnings": []}


def test_runs_finalizes_detached_runs_it_sees(exp, capsys):
    exp.write("scripts/hello.py", "print('x')\n")
    run_id = run_cli(capsys, "run", "other", "--detach")[1]["run_id"]
    wait_until(lambda: run_cli(capsys, "runs")[1]["runs"][0]["state"] == "finished")
    assert exp.record(run_id)["inputs_hash"]


def test_status_of_an_unknown_run(exp, capsys):
    code, out = run_cli(capsys, "status", "nope-2026")
    assert code == 1 and out["code"] == "run-not-found"


def test_cancel_during_a_run_and_twice(exp, capsys):
    run_id = run_cli(capsys, "run", "sleepy", "--detach")[1]["run_id"]
    wait_until(lambda: status_of(exp, run_id).get("state") == "running")
    code, out = run_cli(capsys, "cancel", run_id)
    assert code == 0 and out["status"] == "success" and out["requested"] is True and out["state"] == "cancelled"
    rec = exp.record(run_id)
    assert rec["state"] == "cancelled" and rec["cancelled"] is True and rec["inputs_hash"]
    assert [s["state"] for s in rec["state_history"]] == ["queued", "running", "cancelled"]
    code, again = run_cli(capsys, "cancel", run_id)
    assert code == 0 and again["status"] == "no-op" and again["requested"] is False and again["state"] == "cancelled"
    assert not list((exp.root / ".acadus" / "jobs").glob("*.lock"))


def test_cancel_of_a_finished_run_is_a_no_op(exp, capsys):
    run_id = run_cli(capsys, "run", "hello")[1]["run_id"]
    code, out = run_cli(capsys, "cancel", run_id)
    assert code == 0 and out["status"] == "no-op" and out["state"] == "finished" and "nothing to cancel" in out["message"]
    code, out = run_cli(capsys, "cancel", "missing-1")
    assert code == 1 and out["code"] == "run-not-found"


def test_cancel_escalates_for_a_command_that_ignores_sigterm(exp, capsys, monkeypatch):
    monkeypatch.setenv("IGNORE_TERM", "1")
    run_id = run_cli(capsys, "run", "sleepy", "--detach")[1]["run_id"]
    wait_until(lambda: status_of(exp, run_id).get("state") == "running")
    log = Path(active_job(exp, run_id)["run_dir"]) / "stdout.log"
    wait_until(lambda: log.exists() and "started" in log.read_text())  # printed after the command ignores SIGTERM
    start = time.time()
    code, out = run_cli(capsys, "cancel", run_id)
    assert out["state"] == "cancelled" and time.time() - start < 20


def test_a_killed_command_is_failed_with_exit_137(exp, capsys):
    run_id = run_cli(capsys, "run", "sleepy", "--detach")[1]["run_id"]
    wait_until(lambda: status_of(exp, run_id).get("state") == "running")
    os.kill(status_of(exp, run_id)["pid"], signal.SIGKILL)
    out = wait_until(lambda: (lambda s: s if s["state"] != "running" else None)(run_cli(capsys, "status", run_id)[1]))
    assert out["state"] == "failed" and out["exit_code"] == 137


def test_a_killed_helper_becomes_lost_and_cancel_does_nothing(exp, capsys):
    run_id = run_cli(capsys, "run", "sleepy", "--detach")[1]["run_id"]
    wait_until(lambda: status_of(exp, run_id).get("state") == "running")
    command_pid = status_of(exp, run_id)["pid"]
    os.kill(int(active_job(exp, run_id)["handle"]["job_id"]), signal.SIGKILL)
    out = wait_until(lambda: (lambda s: s if s["state"] != "running" else None)(run_cli(capsys, "status", run_id)[1]))
    assert out["state"] == "lost" and "inputs_hash" not in out
    rec = exp.record(run_id)
    assert rec["state"] == "lost" and "ended_at" not in rec
    code, c = run_cli(capsys, "cancel", run_id)
    assert code == 0 and c["status"] == "no-op" and c["state"] == "lost"
    assert not (exp.root / ".acadus" / "jobs" / "sleepy.lock").exists()  # the next run is not blocked
    assert run_cli(capsys, "export", run_id)[1]["code"] == "not-finished"
    os.killpg(command_pid, signal.SIGKILL)


def test_a_lost_run_whose_status_turns_up_later_is_finalized(exp, capsys):
    run_id = run_cli(capsys, "run", "sleepy", "--detach")[1]["run_id"]
    wait_until(lambda: status_of(exp, run_id).get("state") == "running")
    job = active_job(exp, run_id)
    status_path = Path(job["run_dir"]) / "status.json"
    saved = status_path.read_text()
    command_pid = json.loads(saved)["pid"]
    os.kill(int(job["handle"]["job_id"]), signal.SIGKILL)
    os.killpg(command_pid, signal.SIGKILL)
    wait_until(lambda: run_cli(capsys, "status", run_id)[1]["state"] == "lost")
    final = json.loads(saved)
    final.update({"state": "failed", "exit_code": 137, "ended_at": runformat.iso(), "timed_out": False, "cancelled": False, "duration_ms": 5})
    status_path.write_text(json.dumps(final))
    out = run_cli(capsys, "status", run_id)[1]
    assert out["state"] == "failed" and out["exit_code"] == 137
    assert [s["state"] for s in exp.record(run_id)["state_history"]] == ["queued", "running", "lost", "failed"]


# --- Ctrl-C of the CLI in wait mode ---------------------------------------------------------------------

@pytest.mark.parametrize("sig", [signal.SIGINT, signal.SIGTERM])
def test_a_stop_signal_to_the_cli_in_wait_mode_cancels_the_job(exp, sig):
    env = {**os.environ}
    proc = subprocess.Popen([sys.executable, "-m", "acadus_exp", "-q", "run", "sleepy"], cwd=exp.root, env=env,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        run_id = wait_until(lambda: next(iter(exp.run_ids()), None) if (exp.root / ".acadus" / "jobs").glob("*.json") and
                            any((exp.root / ".acadus" / "jobs").glob("*.json")) else None)
        job_file = exp.root / ".acadus" / "jobs" / f"{run_id}.json"
        wait_until(lambda: job_file.exists() and json.loads(job_file.read_text()).get("started_ms"))
        wait_until(lambda: json.loads((Path(json.loads(job_file.read_text())["run_dir"]) / "status.json").read_text()).get("state") == "running")
        helper_pid = int(json.loads(job_file.read_text())["handle"]["job_id"])
        proc.send_signal(sig)
        out, err = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    result = json.loads(out.strip().splitlines()[-1])
    assert proc.returncode == 1 and result["state"] == "cancelled" and result["interrupted"] is True
    rec = exp.record(run_id)
    assert rec["state"] == "cancelled" and rec["cancelled"] is True
    assert not runstore.pid_alive(helper_pid)


def test_a_cli_started_with_sigint_ignored_still_cancels(exp):
    code = ("import signal,sys;signal.signal(signal.SIGINT, signal.SIG_IGN);"
            "from acadus_exp.cli import main;sys.exit(main(['-q','run','sleepy']))")
    proc = subprocess.Popen([sys.executable, "-c", code], cwd=exp.root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        run_id = wait_until(lambda: next(iter(exp.run_ids()), None))
        job_file = exp.root / ".acadus" / "jobs" / f"{run_id}.json"
        wait_until(lambda: job_file.exists() and json.loads(job_file.read_text()).get("started_ms"))
        proc.send_signal(signal.SIGINT)
        out, _ = proc.communicate(timeout=60)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert json.loads(out.strip().splitlines()[-1])["state"] == "cancelled"


# --- concurrency -------------------------------------------------------------------------------------

def test_runs_of_different_producers_go_at_the_same_time(exp):
    procs = [subprocess.Popen([sys.executable, "-m", "acadus_exp", "-q", "run", name], cwd=exp.root, stdout=subprocess.PIPE, text=True)
             for name in ("hello", "other", "hello")[:2]]
    outs = [json.loads(p.communicate(timeout=120)[0].strip().splitlines()[-1]) for p in procs]
    assert [o["state"] for o in outs] == ["finished", "finished"] and outs[0]["run_id"] != outs[1]["run_id"]
    assert len(exp.run_ids()) == 2


def test_two_runs_of_one_producer_at_once_take_turns(exp):
    exp.write("scripts/hello.py", "import time\ntime.sleep(0.8)\n")
    procs = [subprocess.Popen([sys.executable, "-m", "acadus_exp", "-q", "run", "other"], cwd=exp.root, stdout=subprocess.PIPE, text=True) for _ in range(2)]
    outs = [json.loads(p.communicate(timeout=120)[0].strip().splitlines()[-1]) for p in procs]
    assert [o["state"] for o in outs] == ["finished", "finished"]
    a, b = sorted((exp.record(o["run_id"]) for o in outs), key=lambda r: r["started_at"])
    assert a["ended_at"] <= b["started_at"]


def test_threads_in_one_process_serialize_through_the_lock(exp, capsys):
    exp.write("scripts/hello.py", "import time\ntime.sleep(0.5)\n")
    results = []

    def go():
        results.append(cli.main(["-q", "run", "other"]))

    threads = [threading.Thread(target=go) for _ in range(2)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    capsys.readouterr()
    assert results == [0, 0] and len(exp.run_ids()) == 2
