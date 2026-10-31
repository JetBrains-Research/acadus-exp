#!/usr/bin/env python3
"""A stand-in for Slurm's commands, for tests: `sbatch`, `squeue`, `sacct`, `scancel`, `sinfo`, `sacctmgr`.

`tests/conftest.py` (`fake_slurm`) puts one tiny wrapper per command in a folder, and each wrapper runs
`fakeslurm.py COMMAND ARGS`. State lives in the folder named by `FAKE_SLURM_DIR`, one `<id>.json` per job.

`sbatch` stores the job and starts a detached runner that plays a scenario, chosen by `FAKE_SLURM_SCENARIO`
in the environment of `sbatch` (which is also the job's environment, like the real thing):

| Scenario | What the runner does |
|---|---|
| `ok` | runs the script; COMPLETED, or FAILED with the script's exit code |
| `timeout` | stops the script with SIGTERM after 0.6 s; TIMEOUT |
| `oom` | runs the script; OUT_OF_MEMORY |
| `nodefail` | kills the script and the helper's command at once (SIGKILL); NODE_FAIL |
| `lostnode` | like `nodefail`, and the job is then unknown to squeue and sacct |

While the file `hold` exists in the folder the job stays PENDING (reason `Resources`). `forget` makes
squeue forget ended jobs (sacct still knows them), `nosacct` turns accounting off, and
`FAKE_SLURM_FAIL_SBATCH` makes sbatch refuse.
"""
import fcntl
import glob
import json
import re
import os
import signal
import subprocess
import sys
import time

D = os.environ.get("FAKE_SLURM_DIR", "")


def path(i):
    return os.path.join(D, "%s.json" % i)


def load(i):
    try:
        with open(path(i)) as f:
            return json.load(f)
    except (IOError, ValueError):
        return None


def save(i, data):
    tmp = path(i) + ".tmp%d" % os.getpid()
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, path(i))


def update(i, **kw):
    data = load(i)
    if data is None:
        return None
    data.update(kw)
    save(i, data)
    return data


def next_id():
    with open(os.path.join(D, "counter"), "a+") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        f.seek(0)
        n = int(f.read().strip() or 100) + 1
        f.seek(0)
        f.truncate()
        f.write(str(n))
    return str(n)


def flag(name):
    return os.path.exists(os.path.join(D, name))


def opt(args, *names):
    for i, a in enumerate(args):
        for n in names:
            if a == n and i + 1 < len(args):
                return args[i + 1]
            if a.startswith(n + "="):
                return a[len(n) + 1:]
    return None


def sbatch(args):
    if os.environ.get("FAKE_SLURM_FAIL_SBATCH"):
        sys.stderr.write("sbatch: error: Batch job submission failed: Invalid account or account/partition combination specified\n")
        return 1
    script = args[-1]
    job = next_id()
    span = re.search(r"^#SBATCH --array=(\d+)-(\d+)(?:%(\d+))?", open(script).read(), re.M)
    if span:
        first, last, conc = int(span.group(1)), int(span.group(2)), int(span.group(3) or 10**6)
        for i in range(first, last + 1):
            save("%s_%d" % (job, i), {"id": "%s_%d" % (job, i), "state": "PENDING", "reason": "Resources", "exit": "0:0", "script": script, "cancel": False,
                                      "scenario": os.environ.get("FAKE_SLURM_SCENARIO", "ok"), "pid": None, "args": args, "task": i, "array": job})
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "_array", job, str(first), str(last), str(conc)], env=dict(os.environ),
                         start_new_session=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        print(job)
        return 0
    save(job, {"id": job, "state": "PENDING", "reason": "Resources", "exit": "0:0", "script": script, "cancel": False,
               "scenario": os.environ.get("FAKE_SLURM_SCENARIO", "ok"), "pid": None, "args": args})
    subprocess.Popen([sys.executable, os.path.abspath(__file__), "_run", job], env=dict(os.environ), start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print(job + (";fake" if "--parsable" in args and flag("with-cluster") else ""))
    return 0


def array_runner(job, first, last, conc):
    """Starts the tasks of an array, at most `conc` alive at once."""
    alive = []
    for i in range(first, last + 1):
        while True:
            alive = [p for p in alive if p.poll() is None]
            if len(alive) < conc:
                break
            time.sleep(0.05)
        data = load("%s_%d" % (job, i))
        if data is None or data["state"] == "CANCELLED":
            continue
        alive.append(subprocess.Popen([sys.executable, os.path.abspath(__file__), "_run", "%s_%d" % (job, i)], env=dict(os.environ),
                                      stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
    for p in alive:
        p.wait()
    return 0


def run(job):
    while flag("hold"):
        data = load(job)
        if data is None or data["state"] == "CANCELLED":
            return 0
        time.sleep(0.05)
    data = load(job)
    if data is None or data["state"] == "CANCELLED":
        return 0
    env = dict(os.environ, SLURM_JOB_ID=job)
    if "task" in data:
        env.update(SLURM_ARRAY_TASK_ID=str(data["task"]), SLURM_ARRAY_JOB_ID=data["array"])
    workdir = os.path.dirname(data["script"])
    proc = subprocess.Popen(["bash", data["script"]], env=env, cwd=workdir, stdin=subprocess.DEVNULL,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    update(job, state="RUNNING", reason="None", pid=proc.pid)
    scenario = data["scenario"]
    if scenario == "timeout":
        time.sleep(0.6)
        update(job, timeout=True)
        proc.send_signal(signal.SIGTERM)
    elif scenario in ("nodefail", "lostnode"):
        time.sleep(0.6)
        status = os.path.join(workdir, "status.json")
        try:
            pid = json.load(open(status)).get("pid")
            if pid:
                os.killpg(int(pid), signal.SIGKILL)
        except (IOError, ValueError, OSError):
            pass
        proc.kill()
    try:
        code = proc.wait(timeout=60 if scenario == "timeout" else None)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = proc.wait()
    now = load(job)
    if now is None:
        return 0
    if now.get("timeout"):
        state, exit_text = "TIMEOUT", "0:15"
    elif scenario == "oom":
        state, exit_text = "OUT_OF_MEMORY", "0:125"
    elif scenario in ("nodefail", "lostnode"):
        state, exit_text = "NODE_FAIL", "0:0"
    elif now.get("cancel") or now["state"] == "CANCELLED":
        state, exit_text = "CANCELLED", "0:15"
    elif code == 0:
        state, exit_text = "COMPLETED", "0:0"
    else:
        state, exit_text = "FAILED", "%d:0" % (code if code > 0 else 1)
    update(job, state=state, reason="None", exit=exit_text)
    if scenario == "lostnode":
        os.unlink(path(job))
    return 0


def expand(job):
    """Job ids behind a `--jobs` value: the tasks of an array id, else the id itself when it exists."""
    if job and "_" not in job:
        tasks = sorted(glob.glob(os.path.join(D, "%s_*.json" % job)), key=lambda p: int(os.path.basename(p)[:-5].split("_")[1]))
        if tasks:
            return [os.path.basename(p)[:-5] for p in tasks]
    return [job] if job and load(job) is not None else []


def squeue(args):
    job = opt(args, "--jobs", "-j")
    fmt = opt(args, "-o") or ""
    if fmt.startswith("%i"):
        for jid in expand(job):
            data = load(jid)
            if data["state"] in ("PENDING", "RUNNING") or not flag("forget"):
                print("%s|%s|%s" % (jid, data["state"], "Resources" if data["state"] == "PENDING" else data["reason"]))
        return 0
    data = load(job) if job else None
    if data is None:
        sys.stderr.write("slurm_load_jobs error: Invalid job id specified\n")
        return 1
    ended = data["state"] not in ("PENDING", "RUNNING")
    if ended and flag("forget"):
        return 0
    reason = "Resources" if data["state"] == "PENDING" else data["reason"]
    print("%s|%s" % (data["state"], reason))
    return 0


def sacct(args):
    if flag("nosacct"):
        sys.stderr.write("sacct: error: Slurm accounting storage is disabled\n")
        return 1
    job = opt(args, "--jobs", "-j")
    with_id = (opt(args, "-o") or "").startswith("JobID")
    for jid in expand(job):
        data = load(jid)
        state = data["state"] + (" by 1000" if data["state"] == "CANCELLED" else "")
        print(("%s|" % jid if with_id else "") + "%s|%s|%s" % (state, data["exit"], data["reason"]))
    return 0


def scancel(args):
    job = args[-1]
    if "_" not in job and expand(job) != [job]:
        for jid in expand(job):
            data = load(jid)
            if data["state"] == "PENDING":
                update(jid, state="CANCELLED", reason="None", exit="0:0")
            elif data["state"] == "RUNNING":
                update(jid, cancel=True)
                if data["pid"]:
                    try:
                        os.kill(data["pid"], signal.SIGTERM)
                    except OSError:
                        pass
        return 0
    data = load(job)
    if data is None:
        sys.stderr.write("scancel: error: Kill job error on job id %s: Invalid job id specified\n" % job)
        return 1
    if data["state"] not in ("PENDING", "RUNNING"):
        sys.stderr.write("scancel: error: Kill job error on job id %s: Job/step already completing or completed\n" % job)
        return 1
    hard = opt(args, "--signal", "-s") == "KILL"
    if data["state"] == "PENDING":
        update(job, state="CANCELLED", reason="None", exit="0:0")
        return 0
    update(job, cancel=True)
    if data["pid"]:
        try:
            os.kill(data["pid"], signal.SIGKILL if hard else signal.SIGTERM)
        except OSError:
            pass
    return 0


def sinfo(args):
    print("cpu*|1:00:00|(null)|up")
    print("gpu|1:00:00|gpu:rtx4070:1|up")
    return 0


def sacctmgr(args):
    print("testbed")
    return 0


COMMANDS = {"sbatch": sbatch, "squeue": squeue, "sacct": sacct, "scancel": scancel, "sinfo": sinfo, "sacctmgr": sacctmgr}

if __name__ == "__main__":
    name, rest = sys.argv[1], sys.argv[2:]
    if name == "_array":
        sys.exit(array_runner(rest[0], int(rest[1]), int(rest[2]), int(rest[3])))
    if name == "_run":
        sys.exit(run(rest[0]))
    sys.exit(COMMANDS[name](rest))
