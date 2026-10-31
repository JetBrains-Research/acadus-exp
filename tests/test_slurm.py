"""The slurm scheduler's pure parts: the script, the state table, times, probing, and checks."""
import pytest

from acadus_exp.compute import SchedulerSpec
from acadus_exp.hosts.local import LocalHost
from acadus_exp.interfaces import Command, JobError, JobHandle, JobSpec, JobState, RunResult, Scheduler
from acadus_exp.schedulers import slurm
from acadus_exp.schedulers.slurm import (SlurmScheduler, build_script, directives, exit_from_slurm, format_slurm_time, map_state,
                                         parse_slurm_time, state_word)


def job(**kw):
    command = kw.pop("command", Command(("python3", "scripts/a.py", "x y"), {"TOKEN": "hunter2", "ACADUS_RUN_ID": "r1"}))
    return JobSpec(command, "/runs/r1", "r1", code_dir="/runs/r1/code", **kw)


def script(options=None, **kw):
    j = job(**kw)
    return build_script(options or {}, j, run_dir="/runs/r1", code_dir="/runs/r1/code", cwd="/runs/r1/code", python="python3",
                        helper="/runs/r1/acadus_helper.py", grace=10)


def lines(text):
    return [ln for ln in text.splitlines() if ln.startswith("#SBATCH")]


@pytest.mark.parametrize("options,expected", [
    ({"partition": "gpu-a100"}, "#SBATCH --partition=gpu-a100"),
    ({"account": "proj1"}, "#SBATCH --account=proj1"),
    ({"qos": "short"}, "#SBATCH --qos=short"),
    ({"time": "04:00:00"}, "#SBATCH --time=04:00:00"),
    ({"nodes": 2}, "#SBATCH --nodes=2"),
    ({"cpus": 8}, "#SBATCH --cpus-per-task=8"),
    ({"mem": "32G"}, "#SBATCH --mem=32G"),
    ({"mem_per_cpu": "4G"}, "#SBATCH --mem-per-cpu=4G"),
    ({"ntasks": 1}, "#SBATCH --ntasks=1"),
    ({"gpus": 2}, "#SBATCH --gres=gpu:2"),
    ({"gpus": "a100:2"}, "#SBATCH --gres=gpu:a100:2"),
    ({"gpus": 2, "gpu_flag": "gpus"}, "#SBATCH --gpus=2"),
    ({"gpus": "a100:2", "gpu_flag": "gpus"}, "#SBATCH --gpus=a100:2"),
    ({"extra": ["--exclusive"]}, "#SBATCH --exclusive"),
    ({"extra": ["#SBATCH --constraint=a100"]}, "#SBATCH --constraint=a100"),
])
def test_each_setting_becomes_a_directive(options, expected):
    assert expected in lines(script(options))


def test_a_script_without_settings_has_the_name_and_the_files_in_the_run_directory():
    text = script()
    assert text.startswith("#!/bin/bash\n")
    got = lines(text)
    assert "#SBATCH --job-name=r1" in got
    assert '#SBATCH --output="/runs/r1/slurm.out"' in got and '#SBATCH --error="/runs/r1/slurm.err"' in got
    assert '#SBATCH --chdir="/runs/r1"' in got and "#SBATCH --open-mode=append" in got
    assert not any("--partition" in ln or "--gres" in ln or "--time" in ln for ln in got)


def test_gpus_zero_adds_nothing():
    assert not any("gres" in ln for ln in lines(script({"gpus": 0})))


def test_the_script_runs_the_helper_and_holds_no_environment_value():
    text = script({"partition": "p"})
    assert "hunter2" not in text and "export " not in text
    assert "# Environment variables of the job: ACADUS_RUN_ID TOKEN" in text
    last = text.strip().splitlines()[-1]
    assert last.startswith("exec python3 /runs/r1/acadus_helper.py --run-dir /runs/r1 --cwd /runs/r1/code --root /runs/r1/code --grace 10 -- python3 scripts/a.py 'x y'")


def test_setup_lines_wrap_the_command_in_a_shell():
    text = script(setup=("module load x", "export A=1"))
    assert "bash -c 'set -e\nmodule load x\nexport A=1\nexec \"$@\"' acadus python3" in text


def test_artifacts_and_a_timeout_go_to_the_helper_and_the_time_limit_follows_the_timeout():
    text = script(artifacts=(("fig", "out/f.png"),), timeout=3600)
    assert "--artifact fig=out/f.png" in text and "--timeout 3600" in text
    assert "#SBATCH --time=1:02:00" in text  # timeout, the grace period, and a minute, in whole minutes
    assert "#SBATCH --time=09:00:00" in script({"time": "09:00:00"}, timeout=3600)  # an explicit time wins


@pytest.mark.parametrize("bad", ["a\nb", "a\rb"])
def test_a_line_break_in_a_directive_is_refused(bad):
    with pytest.raises(JobError):
        script({"extra": [bad]})


def test_a_run_directory_with_a_double_quote_is_refused_and_percent_is_doubled():
    j = job()
    with pytest.raises(JobError):
        directives({}, j, '/runs/"x"', 10)
    assert '--output="/runs/100%%/slurm.out"' in " ".join(directives({}, j, "/runs/100%", 10))


@pytest.mark.parametrize("text,seconds", [("30", 1800), ("5:30", 330), ("1:00:00", 3600), ("2-0", 172800), ("1-12", 129600),
                                          ("1-12:30", 131400), ("1-0:0:10", 86410), ("UNLIMITED", None), ("infinite", None), ("junk", None)])
def test_slurm_times(text, seconds):
    assert parse_slurm_time(text) == seconds


def test_a_derived_time_rounds_up_to_whole_minutes():
    assert format_slurm_time(61) == "0:02:00" and format_slurm_time(3600) == "1:00:00" and format_slurm_time(1) == "0:01:00"


@pytest.mark.parametrize("word,state", [
    ("PENDING", JobState.QUEUED), ("CONFIGURING", JobState.QUEUED), ("REQUEUED", JobState.QUEUED), ("REQUEUE_HOLD", JobState.QUEUED),
    ("RESV_DEL_HOLD", JobState.QUEUED), ("SPECIAL_EXIT", JobState.QUEUED),
    ("RUNNING", JobState.RUNNING), ("COMPLETING", JobState.RUNNING), ("SUSPENDED", JobState.RUNNING), ("RESIZING", JobState.RUNNING),
    ("SIGNALING", JobState.RUNNING), ("STAGE_OUT", JobState.RUNNING), ("STOPPED", JobState.RUNNING),
    ("COMPLETED", JobState.FINISHED), ("CANCELLED", JobState.CANCELLED), ("CANCELLED by 1001", JobState.CANCELLED), ("CANCELLED+", JobState.CANCELLED),
    ("FAILED", JobState.FAILED), ("TIMEOUT", JobState.FAILED), ("OUT_OF_MEMORY", JobState.FAILED), ("NODE_FAIL", JobState.FAILED),
    ("BOOT_FAIL", JobState.FAILED), ("PREEMPTED", JobState.FAILED), ("DEADLINE", JobState.FAILED), ("REVOKED", JobState.FAILED),
    ("pending", JobState.QUEUED),
])
def test_every_slurm_state_maps_to_a_run_state(word, state):
    assert map_state(word) is state


def test_an_unknown_word_maps_to_nothing():
    assert map_state("WEIRD") is None and state_word("CANCELLED by 12") == "CANCELLED"


@pytest.mark.parametrize("text,word,code", [("0:0", "COMPLETED", None), ("1:0", "FAILED", 1), ("0:9", "FAILED", 137), ("0:15", "TIMEOUT", 143),
                                            ("0:125", "OUT_OF_MEMORY", None), ("", "FAILED", None), ("x:y", "FAILED", None)])
def test_exit_codes_from_sacct(text, word, code):
    assert exit_from_slurm(text, word) == code


# The scheduler against canned command output ------------------------------------------------

class Canned(LocalHost):
    """A local host whose Slurm commands answer from a table: `answers[name]` is a RunResult or a function of argv."""

    def __init__(self, answers, files=None):
        super().__init__()
        self.answers, self.files, self.calls = answers, files or {}, []

    def run(self, argv, **kw):
        self.calls.append(list(argv))
        name = str(argv[0]).rsplit("/", 1)[-1]
        if argv[0] == "sh" and argv[2].startswith("command -v"):
            return RunResult(0, f"/usr/bin/{argv[-1]}\n") if argv[-1] in self.answers else RunResult(1)
        if argv[0] == "sh" and "test -x" in argv[2]:
            return RunResult(1)
        if argv[0] == "bash" and argv[1] == "-lc":
            return RunResult(1)
        if name in self.answers:
            a = self.answers[name]
            return a(argv) if callable(a) else a
        return super().run(argv, **kw)

    def read_range(self, path, offset=0, limit=None):
        data = self.files.get(path.rsplit("/", 1)[-1])
        return None if data is None else data.encode()[offset:]

    def exists(self, path):
        return path.rsplit("/", 1)[-1] in self.files


def sched(answers, files=None, **options):
    return SlurmScheduler(SchedulerSpec("slurm", options), Canned(answers, files), grace=1)


H = JobHandle("slurm", "42", "/runs/r1")
FINAL = '{"state": "%s", "exit_code": %s, "timed_out": false}'


def test_it_is_a_scheduler():
    assert isinstance(sched({}), Scheduler) and SlurmScheduler.kind == "slurm"


def test_a_queued_job_shows_the_reason():
    s = sched({"squeue": RunResult(0, "PENDING|Priority\n")})
    st = s.status(H)
    assert (st.state, st.detail, st.scheduler_state) == (JobState.QUEUED, "Priority", "PENDING")


def test_a_running_job_is_running_with_or_without_a_status_file():
    s = sched({"squeue": RunResult(0, "RUNNING|None\n")}, {"status.json": '{"state": "running"}'})
    assert s.status(H).state is JobState.RUNNING
    assert sched({"squeue": RunResult(0, "CONFIGURING|None\n")}).status(H).state is JobState.QUEUED


def test_sacct_decides_when_squeue_has_forgotten_the_job():
    sacct = lambda state, code: RunResult(0, f"{state}|{code}|None\n")  # noqa: E731
    base = {"squeue": RunResult(0, "")}
    st = sched({**base, "sacct": sacct("TIMEOUT", "0:15")}).status(H)
    assert (st.state, st.timed_out, st.scheduler_state, st.exit_code) == (JobState.FAILED, True, "TIMEOUT", 143)
    st = sched({**base, "sacct": sacct("OUT_OF_MEMORY", "0:125")}).status(H)
    assert (st.state, st.scheduler_state, st.exit_code) == (JobState.FAILED, "OUT_OF_MEMORY", None) and "memory" in st.detail
    st = sched({**base, "sacct": sacct("CANCELLED by 1001", "0:0")}).status(H)
    assert (st.state, st.scheduler_state) == (JobState.CANCELLED, "CANCELLED")
    for word in ("NODE_FAIL", "BOOT_FAIL", "PREEMPTED", "DEADLINE", "FAILED"):
        assert sched({**base, "sacct": sacct(word, "1:0")}).status(H).state is JobState.FAILED


def test_a_job_neither_command_knows_is_lost():
    st = sched({"squeue": RunResult(1, "", "Invalid job id"), "sacct": RunResult(0, "")}).status(H)
    assert st.state is JobState.LOST and "gone" in st.detail


def test_a_completed_job_without_a_final_status_file_is_lost(monkeypatch):
    monkeypatch.setattr(slurm, "_pause", lambda s: None)
    st = sched({"squeue": RunResult(0, "COMPLETED|None\n")}).status(H)
    assert st.state is JobState.LOST and "completed" in st.detail


def test_a_final_status_file_wins_and_slurm_adds_its_state():
    files = {"status.json": FINAL % ("failed", 137)}
    st = sched({"squeue": RunResult(0, "OUT_OF_MEMORY|None\n")}, files).status(H)
    assert (st.state, st.exit_code, st.scheduler_state) == (JobState.FAILED, 137, "OUT_OF_MEMORY") and "memory" in st.detail
    st = sched({"squeue": RunResult(0, "COMPLETED|None\n")}, {"status.json": FINAL % ("finished", 0)}).status(H)
    assert (st.state, st.exit_code, st.scheduler_state) == (JobState.FINISHED, 0, "COMPLETED")


def test_a_cancel_the_helper_saw_without_a_request_is_a_timeout_when_slurm_says_so():
    files = {"status.json": FINAL % ("cancelled", 143)}
    st = sched({"squeue": RunResult(0, "TIMEOUT|None\n")}, files).status(H)
    assert (st.state, st.timed_out, st.scheduler_state) == (JobState.FAILED, True, "TIMEOUT")
    st = sched({"squeue": RunResult(0, "NODE_FAIL|None\n")}, files).status(H)
    assert (st.state, st.timed_out) == (JobState.FAILED, False)
    # with a cancel request on record the cancel stands
    st = sched({"squeue": RunResult(0, "TIMEOUT|None\n")}, {**files, "cancel.requested": ""}).status(H)
    assert st.state is JobState.CANCELLED


def test_without_sacct_a_forgotten_job_is_lost():
    answers = {"squeue": RunResult(0, "")}  # no sacct on the host
    assert sched(answers).status(H).state is JobState.LOST


def test_the_sbatch_command_is_found_or_the_error_says_where_it_looked():
    with pytest.raises(JobError, match="sbatch was not found on the host"):
        sched({}).find("sbatch")
    assert sched({"sbatch": RunResult(0)}).find("sbatch") == "/usr/bin/sbatch"


def test_cancel_is_idempotent_for_an_ended_job_and_ignores_a_race():
    s = sched({"squeue": RunResult(0, "COMPLETED|None\n")}, {"status.json": FINAL % ("finished", 0)})
    s.cancel(H)
    assert not any(str(c[0]).endswith("scancel") for c in s.host.calls)
    s = sched({"squeue": RunResult(0, "RUNNING|None\n"), "scancel": RunResult(1, "", "scancel: error: Kill job error on job id 42: Job/step already completing or completed")})
    s.cancel(H)  # no error
    s = sched({"squeue": RunResult(0, "RUNNING|None\n"), "scancel": RunResult(1, "", "scancel: error: Access/permission denied")})
    with pytest.raises(JobError, match="permission"):
        s.cancel(H)


def test_checks_report_the_partition_account_time_and_gpus():
    sinfo = RunResult(0, "cpu*|12:00:00|(null)|up\ngpu|1-00:00:00|gpu:rtx4070:1|up\n")
    answers = {"sbatch": RunResult(0), "squeue": RunResult(0), "sacct": RunResult(0), "scancel": RunResult(0), "sinfo": sinfo, "sacctmgr": RunResult(0, "testbed\n")}
    checks = {c["check"]: c for c in sched(answers, partition="gpu", account="testbed", time="02:00:00", gpus=1).check()}
    assert all(c["status"] == "ok" for c in checks.values()), checks
    checks = {c["check"]: c for c in sched(answers, partition="cpu", account="other", time="13:00:00", gpus=1).check()}
    assert checks["time"]["status"] == "failed" and checks["account"]["status"] == "failed" and checks["gpus"]["status"] == "failed"
    checks = {c["check"]: c for c in sched(answers, partition="nope").check()}
    assert checks["partition"]["status"] == "failed" and "cpu" in checks["partition"]["message"]
    checks = {c["check"]: c for c in sched({"sinfo": sinfo}).check()}
    assert checks["sbatch"]["status"] == "failed"
