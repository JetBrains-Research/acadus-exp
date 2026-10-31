import json
import os
import signal
import sys
import time

import pytest

from acadus_exp.compute import HostSpec, SchedulerSpec
from acadus_exp.hosts.local import LocalHost
from acadus_exp.interfaces import Command, JobError, JobSpec, JobState, Scheduler
from acadus_exp.schedulers.direct import DirectScheduler


@pytest.fixture
def sched():
    return DirectScheduler(SchedulerSpec("direct"), LocalHost(HostSpec("local")), grace=1)


def job(tmp_path, code, **kw):
    return JobSpec(Command((sys.executable, "-c", code), kw.pop("env", {})), str(tmp_path / "run"), "j", code_dir=str(tmp_path), **kw)


def wait_for(sched, handle, states, timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        st = sched.status(handle)
        if st.state in states:
            return st
        time.sleep(0.05)
    raise AssertionError(f"still {sched.status(handle)}")


def test_it_is_a_scheduler(sched):
    assert isinstance(sched, Scheduler) and sched.kind == "direct"


def test_a_job_runs_detached_and_finishes(sched, tmp_path):
    h = sched.submit(job(tmp_path, "print('hi');open('out.txt','w').write('x')", artifacts=(("o", "out.txt"),)))
    assert h.scheduler == "direct" and h.job_id.isdigit() and h.run_dir == str(tmp_path / "run")
    st = wait_for(sched, h, {JobState.FINISHED})
    assert st.exit_code == 0
    data = sched.read_status(h.run_dir)
    assert data["state"] == "finished" and data["file_hashes"]["o"].startswith("sha256:")
    assert (tmp_path / "run" / "acadus_helper.py").is_file()
    chunk = sched.logs(h, stream="stdout")
    assert chunk.data == b"hi\n" and chunk.next_offset == 3
    assert sched.logs(h, stream="stdout", offset=3).data == b"" and sched.logs(h, offset=3).next_offset == 3
    assert sched.logs(h, stream="stdout", offset=1, limit=1).data == b"i"


def test_unknown_stream_is_a_job_error(sched, tmp_path):
    h = sched.submit(job(tmp_path, "pass"))
    with pytest.raises(JobError, match="unknown stream"):
        sched.logs(h, stream="stdin")
    wait_for(sched, h, {JobState.FINISHED})


def test_logs_before_the_job_wrote_anything_are_empty(sched, tmp_path):
    h = sched.submit(job(tmp_path, "import time;time.sleep(30)"))
    assert sched.logs(h).data == b""
    sched.cancel(h)
    wait_for(sched, h, {JobState.CANCELLED})


def test_env_reaches_the_command_without_appearing_in_arguments(sched, tmp_path):
    h = sched.submit(job(tmp_path, "import os;print(os.environ['SECRET_ACADUS'])", env={"SECRET_ACADUS": "s3cr3t"}))
    wait_for(sched, h, {JobState.FINISHED})
    assert sched.logs(h).data == b"s3cr3t\n"
    assert "s3cr3t" not in json.dumps(sched.read_status(h.run_dir)["command"]) and "s3cr3t" not in json.dumps(h.to_dict())


def test_setup_lines_run_first_in_the_same_shell(sched, tmp_path):
    h = sched.submit(job(tmp_path, "import os;print(os.environ['FROM_SETUP'])", setup=("export FROM_SETUP=yes",)))
    wait_for(sched, h, {JobState.FINISHED})
    assert sched.logs(h).data == b"yes\n"


def test_nonzero_exit_and_a_command_that_cannot_start_fail(sched, tmp_path):
    h = sched.submit(job(tmp_path, "import sys;sys.exit(4)"))
    assert wait_for(sched, h, {JobState.FAILED}).exit_code == 4
    spec = JobSpec(Command(("/no/such/program",)), str(tmp_path / "run2"), "j", code_dir=str(tmp_path))
    h = sched.submit(spec)
    st = wait_for(sched, h, {JobState.FAILED})
    assert st.exit_code == 127 and "No such file" in (st.detail or "")


def test_timeout(sched, tmp_path):
    h = sched.submit(job(tmp_path, "import time;time.sleep(30)", timeout=1))
    st = wait_for(sched, h, {JobState.FAILED})
    assert "time limit" in st.detail and sched.read_status(h.run_dir)["timed_out"] is True


def test_cancel_is_idempotent_and_a_no_op_after_the_end(sched, tmp_path):
    h = sched.submit(job(tmp_path, "import time;time.sleep(30)"))
    wait_for(sched, h, {JobState.RUNNING})
    sched.cancel(h)
    sched.cancel(h)
    wait_for(sched, h, {JobState.CANCELLED})
    sched.cancel(h)  # nothing to do
    assert sched.status(h).state is JobState.CANCELLED


def test_cancel_escalates_after_the_grace_period(sched, tmp_path):
    code = "import signal,time;signal.signal(signal.SIGTERM, signal.SIG_IGN);print('ready',flush=True);time.sleep(60)"
    h = sched.submit(job(tmp_path, code))
    deadline = time.time() + 20
    while time.time() < deadline and sched.logs(h).data != b"ready\n":
        time.sleep(0.05)
    sched.cancel(h)
    st = wait_for(sched, h, {JobState.CANCELLED}, timeout=60)  # the command ignores SIGTERM, so only the escalation ends it
    assert st.exit_code in (137, 143, 128 + 9)


def test_a_killed_command_is_failed_with_the_signal(sched, tmp_path):
    h = sched.submit(job(tmp_path, "import time;time.sleep(30)"))
    wait_for(sched, h, {JobState.RUNNING})
    os.kill(sched.read_status(h.run_dir)["pid"], signal.SIGKILL)
    st = wait_for(sched, h, {JobState.FAILED})
    assert st.exit_code == 137 and sched.read_status(h.run_dir)["signal"] == 9


def test_a_killed_helper_is_lost_and_leaves_the_command_running(sched, tmp_path):
    h = sched.submit(job(tmp_path, "import time;time.sleep(60)"))
    wait_for(sched, h, {JobState.RUNNING})
    command_pid = sched.read_status(h.run_dir)["pid"]
    os.kill(int(h.job_id), signal.SIGKILL)
    st = wait_for(sched, h, {JobState.LOST})
    assert "gone" in st.detail
    sched.cancel(h)  # nothing to signal: no error
    os.kill(command_pid, 0)  # the orphan still runs
    os.killpg(command_pid, signal.SIGKILL)


def test_submit_failure_leaves_nothing_running(sched, tmp_path):
    bad = JobSpec(Command(("x",)), str(tmp_path / "f" / "run"), "j", code_dir=str(tmp_path))
    (tmp_path / "f").write_text("a file where the run dir parent should be")
    with pytest.raises(JobError):
        sched.submit(bad)


def test_escalate_kills_a_helper_that_does_not_answer(sched, tmp_path):
    h = sched.submit(job(tmp_path, "import time;time.sleep(60)"))
    wait_for(sched, h, {JobState.RUNNING})
    command_pid = sched.read_status(h.run_dir)["pid"]
    os.kill(int(h.job_id), signal.SIGSTOP)  # a stopped helper cannot act on SIGTERM
    sched.cancel(h)
    assert sched.status(h).state is JobState.RUNNING  # nothing can end the run while the helper is stopped
    sched.escalate(h)
    wait_for(sched, h, {JobState.LOST})
    deadline = time.time() + 60
    while time.time() < deadline:
        try:
            os.kill(command_pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(command_pid, 0)
