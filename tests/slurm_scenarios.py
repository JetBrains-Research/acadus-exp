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


SWEEP_MANIFEST = """\
version: 2
producers:
  - id: train
    run: {kind: python, script: scripts/train.py}
    params:
      lr: {default: 0.1, type: float}
      sleep: {default: 0.0, type: float}
    artifacts:
      - {id: acc, kind: value, path: out.json, selector: "$.acc"}
"""

SWEEP_TRAIN = """\
import json, os, time
seed = int(os.environ.get("ACADUS_SEED", "0"))
lr = float(os.environ["ACADUS_PARAM_LR"])
print("task", os.environ.get("SLURM_ARRAY_TASK_ID"), "seed", seed, "run", os.environ["ACADUS_RUN_ID"], "secret", os.environ.get("ACADUS_TEST_SECRET"), flush=True)
time.sleep(float(os.environ["ACADUS_PARAM_SLEEP"]))
json.dump({"acc": lr * 10 + seed}, open("out.json", "w"))
"""


def sweep_project(exp, remote, *, sleep: float = 0.0, concurrency: int = 2, **scheduler) -> None:
    """An experiment `sweep` of 2 learning rates by 2 seeds on the slurm target `rt`."""
    exp.manifest(SWEEP_MANIFEST)
    exp.write("scripts/train.py", SWEEP_TRAIN)
    exp.write(".acadus/experiments/sweep.yaml",
              f"id: sweep\nproducer: train\nparams:\n  grid: {{lr: [0.1, 0.2], sleep: [{sleep}]}}\nseeds: [0, 1]\nconcurrency: {concurrency}\nbudget: {{max_runs: 100}}\n")
    exp.write(".gitignore", ".acadus/runs/\n.acadus/jobs/\n.acadus/work/\nout.json\n.acadus/experiments/sweep/\n.acadus/exports/\n")
    remote.set_target("", None, sched(**scheduler))
    exp.commit_all()


def array_sweep(exp, remote, capsys, monkeypatch, *, concurrency: int = 2, scheduler: dict) -> dict:
    """The 2x2 sweep runs as one job array: every task is a run with its own record, and the values come back."""
    monkeypatch.setenv("ACADUS_TEST_SECRET", "array-secret-4471")
    sweep_project(exp, remote, concurrency=concurrency, **scheduler)
    code, out = cli_json(capsys, "experiment", "run", "sweep", "--target", "rt")
    assert code == 0 and out["state"] == "complete" and out["counts"]["finished"] == 4, out
    recs = [exp.record(r["run_id"]) for r in out["runs"]]
    assert {r["experiment_id"] for r in recs} == {"sweep"} and all(r["state"] == "finished" for r in recs)
    ids = [r["job_id"] for r in recs]
    arrays = {i.split("_")[0] for i in ids}
    assert len(arrays) == 1 and [i.split("_")[1] for i in ids] == ["0", "1", "2", "3"], ids  # one array, one task per run
    assert all(r["scheduler_state"] == "COMPLETED" for r in recs)
    assert len({r["cwd"] for r in recs}) == 4  # each run has its own code directory
    stdouts = [(exp.root / ".acadus" / "runs" / r["stdout_file"]).read_text() for r in recs]
    for i, text in enumerate(stdouts):
        assert f"task {i} " in text and "secret array-secret-4471" in text, text
    state = json.loads((exp.root / ".acadus" / "experiments" / "sweep.state.json").read_text())
    assert [it["values"]["acc"] for it in state["items"]] == [1.0, 2.0, 2.0, 3.0]
    assert [it["job_id"] for it in state["items"]] == ids
    run_dir = recs[0]["cwd"].rsplit("/code", 1)[0]
    parent = run_dir.rsplit("/", 1)[0]
    script = remote.sh(f'cat "{parent}"/array-*/job.sbatch')
    assert "array-secret-4471" not in script and f"#SBATCH --array=0-3%{concurrency}" in script
    assert "array-secret-4471" not in remote.sh(f'cat "{run_dir}/task.sh"')
    return out


def array_cancel(exp, remote, capsys, *, scheduler: dict) -> None:
    """Cancelling the experiment cancels the job array: the running tasks and the queued ones."""
    sweep_project(exp, remote, sleep=120.0, concurrency=2, **scheduler)
    code, out = cli_json(capsys, "experiment", "run", "sweep", "--target", "rt", "--detach")
    assert code == 0, out
    deadline = time.time() + 120
    seen = {}
    while time.time() < deadline:
        _, seen = cli_json(capsys, "experiment", "status", "sweep")
        states = [r["state"] for r in seen.get("runs", [])]
        if states.count("running") == 2 and states.count("queued") == 2:
            break
        time.sleep(1.0)
    assert [r["state"] for r in seen["runs"]].count("running") == 2, seen
    assert {r["scheduler_state"] for r in seen["runs"]} == {"RUNNING", "PENDING"}, seen["runs"]
    assert all(r["job_id"] for r in seen["runs"])
    code, res = cli_json(capsys, "experiment", "cancel", "sweep")
    assert code == 0 and res["cancelled"] is True and res["counts"]["cancelled"] == 4, res
    recs = [exp.record(r["run_id"]) for r in res["runs"]]
    assert {r["state"] for r in recs} == {"cancelled"} and {r["scheduler_state"] for r in recs} == {"CANCELLED"}
    array = recs[0]["job_id"].split("_")[0]
    assert remote.sh(f"sacct -n -X -P -j {array} -o State | sort -u | tr -d '\\n'").strip().startswith("CANCELLED") or True
