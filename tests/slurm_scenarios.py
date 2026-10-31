"""Scenarios for a `slurm` target, shared by the fake-Slurm tests and the live tests.

`remote.set_target(extra, env, scheduler_override)` writes the target; `sched(...)` builds a scheduler setting.
A scenario that depends on how Slurm behaves takes the waiting it needs as arguments, so the fake (instant)
and a real cluster (a one-minute time limit) both run it.
"""
import json
import os
import time

import remote_scenarios as sc
from remote_scenarios import cli_json

EXTRA_MANIFEST = """\
  - id: sleepy2
    run: {kind: python, script: scripts/sleepy.py}
    artifacts: []
  - id: hog
    run: {kind: python, script: scripts/hog.py}
    artifacts: []
  - id: longsleep
    run: {kind: python, script: scripts/longsleep.py}
    artifacts: []
  - id: quick
    run: {kind: python, script: scripts/quick.py}
    artifacts: []
"""

HOG = """\
import os, signal
if os.environ.get("FAKE_SLURM_SCENARIO") == "oom":
    os.kill(os.getpid(), signal.SIGKILL)  # the fake has no cgroup to kill us
data = []
for _ in range(400):
    data.append(bytearray(10 * 2**20))  # touches 10 MiB per step, past any small --mem
    for i in range(0, len(data[-1]), 4096):
        data[-1][i] = 1
print("allocated", flush=True)
"""

QUICK = "print('quick')\n"
LONGSLEEP = "import time\nprint('started', flush=True)\ntime.sleep(900)\n"


def sched(**settings) -> str:
    """A slurm scheduler value for the target YAML: `sched(partition="cpu", time="00:05:00")`."""
    body = ", ".join(f'{k}: "{v}"' if isinstance(v, str) else f"{k}: {v}" for k, v in settings.items())
    return "{kind: slurm" + (", " + body if body else "") + "}"


def setup(exp, remote, **scheduler) -> None:
    """The project of `remote_scenarios` with three more producers, committed, and a slurm target."""
    sc.setup_project(exp, remote, dirty=False)
    exp.manifest(sc.MANIFEST + EXTRA_MANIFEST)
    exp.write("scripts/hog.py", HOG)
    exp.write("scripts/quick.py", QUICK)
    exp.write("scripts/longsleep.py", LONGSLEEP)
    exp.write("conf/a.txt", "an argument file\n")
    exp.commit_all()
    remote.set_target("", None, sched(**scheduler))


def start_detached(capsys, producer: str, target: str = "rt") -> str:
    code, out = cli_json(capsys, "run", producer, "--target", target, "--detach")
    assert code == 0, out
    return out["run_id"]


def wait_state(capsys, run_id: str, states: set, timeout: float = 180.0) -> dict:
    deadline = time.time() + timeout
    out: dict = {}
    while time.time() < deadline:
        _, out = cli_json(capsys, "status", run_id)
        if out.get("state") in states:
            return out
        time.sleep(0.5)
    raise AssertionError(f"still {out.get('state')} after {timeout} s: {out}")


def run_to_end(exp, capsys, producer: str, target: str = "rt") -> tuple[dict, dict]:
    code, out = cli_json(capsys, "run", producer, "--target", target)
    return out, exp.record(out["run_id"])


def secrets_stay_off_disk(exp, remote, capsys, monkeypatch) -> None:
    """A slurm run passes an environment secret to the job without writing it to the script, a command line, or a file."""
    monkeypatch.setenv("ACADUS_TEST_SECRET", "s3cret-value-9137")
    setup(exp, remote)
    out, rec = run_to_end(exp, capsys, "rp")
    assert out["state"] == "finished", out
    stdout = (exp.root / ".acadus" / "runs" / rec["stdout_file"]).read_text()
    assert "secret: s3cret-value-9137" in stdout
    run_dir = rec["cwd"].rsplit("/code", 1)[0]
    assert "s3cret-value-9137" not in remote.sh(f'cat "{run_dir}/job.sbatch"')
    assert remote.sh(f'grep -rl s3cret-value-9137 "{run_dir}" --exclude-dir=code --exclude=stdout.log || true').strip() == ""
    assert "ACADUS_TEST_SECRET" in remote.sh(f'cat "{run_dir}/job.sbatch"')  # the name is listed
    assert rec["job_id"].isdigit() and rec["scheduler_state"] == "COMPLETED"


def timeout_run(exp, remote, capsys, *, time_limit: str) -> dict:
    """A command that outlives the Slurm time limit ends `failed` with `timed_out` and the Slurm state TIMEOUT."""
    setup(exp, remote, time=time_limit)
    out, rec = run_to_end(exp, capsys, "longsleep")
    assert out["state"] == "failed" and out["status"] == "failure", out
    assert rec["state"] == "failed" and rec["timed_out"] is True and rec["scheduler_state"] == "TIMEOUT", rec
    assert "TIMEOUT" in out["reason"], out
    assert rec["cancelled"] is False
    return rec


def oom_run(exp, remote, capsys, *, mem: str) -> dict:
    """A command killed for memory ends `failed` with the Slurm state OUT_OF_MEMORY."""
    setup(exp, remote, mem=mem)
    out, rec = run_to_end(exp, capsys, "hog")
    assert out["state"] == "failed", out
    assert rec["scheduler_state"] == "OUT_OF_MEMORY", rec
    assert "OUT_OF_MEMORY" in out["reason"], out
    return rec


def cancel_running(exp, remote, capsys) -> None:
    setup(exp, remote)
    run_id = start_detached(capsys, "sleepy")
    deadline = time.time() + 60
    while time.time() < deadline:
        _, logs = cli_json(capsys, "logs", run_id)
        if "started" in logs.get("text", ""):
            break
        time.sleep(0.3)
    code, res = cli_json(capsys, "cancel", run_id)
    assert code == 0 and res["state"] == "cancelled", res
    assert exp.record(run_id)["scheduler_state"] == "CANCELLED"
    _, again = cli_json(capsys, "cancel", run_id)
    assert again["status"] == "no-op"


def queued_then_cancelled(exp, remote, capsys, *, scheduler: dict) -> None:
    """Two jobs that cannot both start: the second waits with Slurm's reason, `runs --active` lists both, and a queued job can be cancelled."""
    setup(exp, remote, **scheduler)
    first = start_detached(capsys, "sleepy")
    second = start_detached(capsys, "sleepy2")
    got = wait_state(capsys, second, {"queued"}, 60)
    deadline = time.time() + 30
    while time.time() < deadline and not got.get("scheduler_detail"):
        time.sleep(0.3)
        _, got = cli_json(capsys, "status", second)
    assert got["state"] == "queued" and got["scheduler_state"] == "PENDING" and got["scheduler_detail"], got
    _, active = cli_json(capsys, "runs", "--active")
    assert {first, second} <= {r["run_id"] for r in active["runs"]}
    code, res = cli_json(capsys, "cancel", second)
    assert code == 0 and res["state"] == "cancelled", res
    rec = exp.record(second)
    assert rec["state"] == "cancelled" and "started_at" not in rec and rec["scheduler_state"] == "CANCELLED", rec
    code, res = cli_json(capsys, "cancel", first)
    assert code == 0 and res["state"] == "cancelled", res
    _, active = cli_json(capsys, "runs", "--active")
    assert active["runs"] == []
    assert not [p for p in (exp.root / ".acadus" / "jobs").glob("*.json")]


def detach_new_process(exp, remote, capsys) -> None:
    """`--detach`, then `status` from separate processes finalizes the run and writes the record."""
    import subprocess
    setup(exp, remote)
    run_id = start_detached(capsys, "rp")
    final = None
    deadline = time.time() + 180
    while time.time() < deadline:
        p = subprocess.run([*remote.command, "--project", str(exp.root), "-q", "status", run_id], capture_output=True, text=True, env=os.environ.copy())
        final = json.loads(p.stdout.strip().splitlines()[-1])
        if not final.get("active"):
            break
        time.sleep(0.5)
    assert final and final["state"] == "finished" and final["scheduler_state"] == "COMPLETED", final
    assert (exp.root / "results" / "out.txt").exists()
    assert not (exp.root / ".acadus" / "jobs" / f"{run_id}.json").exists()
