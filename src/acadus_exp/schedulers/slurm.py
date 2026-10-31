"""The `slurm` scheduler: one `sbatch` script per job, which runs the host helper.

`submit` writes `<run_dir>/job.sbatch`, copies `acadus_helper.py` next to it, and runs
`sbatch --parsable --export=ALL job.sbatch` on the host. The script holds the `#SBATCH` directives of
the target's settings and one line that `exec`s the helper, so `status.json`, the logs, and the
hashes are those of every other run. The job id is Slurm's.

Settings (`scheduler:` in the target): `partition`, `account`, `qos`, `time`, `nodes`, `cpus`
(`--cpus-per-task`), `mem`, `gpus` (`--gres=gpu:N`, or `--gpus=N` with `gpu_flag: gpus`; `a100:2`
gives `gpu:a100:2`), `extra` (raw directives), and `bin_dir` (where the Slurm commands live).

Secrets. Values of environment variables are never written to the script, to the command line of
`sbatch`, or to a file. They reach `sbatch` through its own environment, which the host's `run` fills
over standard input, and `--export=ALL` carries them into the job (the way `export X=1; sbatch job.sh`
does). The script lists the names in a comment. Slurm keeps a job's environment in the controller's
state directory, which only the Slurm user can read.

Commands. `sbatch`, `squeue`, `sacct`, `scancel`, and `sinfo` are looked for on the host, not assumed:
`bin_dir`, then `command -v` in a non-login shell, then the usual install folders, then a login shell.

State, from `status.json` and Slurm:

| Slurm state | run state |
|---|---|
| PENDING, CONFIGURING, REQUEUED, REQUEUE_HOLD, REQUEUE_FED, RESV_DEL_HOLD, SPECIAL_EXIT | `queued`, with Slurm's reason as detail |
| RUNNING, COMPLETING, SUSPENDED, RESIZING, SIGNALING, STAGE_OUT, STOPPED | `running` |
| COMPLETED | `finished` |
| CANCELLED | `cancelled` |
| FAILED, TIMEOUT, OUT_OF_MEMORY, NODE_FAIL, BOOT_FAIL, PREEMPTED, DEADLINE, REVOKED | `failed` (TIMEOUT also sets `timed_out`) |
| unknown to `squeue` and `sacct`, no final `status.json` | `lost` |

A final `status.json` wins for the exit code and the logs. Slurm adds what the helper cannot know: a
job over its `--time` is stopped with SIGTERM, which the helper records as `cancelled`, so a
`cancelled` file without a cancel request and with Slurm state TIMEOUT (or NODE_FAIL, PREEMPTED,
DEADLINE) becomes `failed`; a command killed for memory gets `scheduler_state` OUT_OF_MEMORY next to
its exit code 137. `scheduler_state` is the final Slurm state in the record.

`cancel` writes `cancel.requested` into the run directory (so a later `status` can tell a requested
stop from a Slurm one) and runs `scancel`. `escalate` is `scancel --signal=KILL --full`.
"""
from __future__ import annotations

import math
import os
import posixpath
import re
import tempfile
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

from ..hosts.ssh import ENV_NAME, quote_arg, quote_path
from ..interfaces import API_VERSION, HostError, HostPath, JobError, JobHandle, JobSpec, JobState, JobStatus
from .direct import HELPER_NAME, HELPER_SOURCE, DirectScheduler

def _pause(seconds: float) -> None:
    time.sleep(seconds)


SCRIPT_NAME = "job.sbatch"
CANCEL_MARKER = "cancel.requested"
SLURM_STDOUT, SLURM_STDERR = "slurm.out", "slurm.err"
INSTALL_DIRS = ("/usr/bin", "/usr/local/bin", "/opt/slurm/bin", "/opt/slurm/current/bin", "/usr/local/slurm/bin",
                "/cm/shared/apps/slurm/current/bin", "/usr/lib/slurm/bin")
SETTLE_SECONDS = 15.0

QUEUED_STATES = frozenset({"PENDING", "CONFIGURING", "REQUEUED", "REQUEUE_HOLD", "REQUEUE_FED", "RESV_DEL_HOLD", "SPECIAL_EXIT"})
RUNNING_STATES = frozenset({"RUNNING", "COMPLETING", "SUSPENDED", "RESIZING", "SIGNALING", "STAGE_OUT", "STOPPED"})
FAILED_STATES = frozenset({"FAILED", "TIMEOUT", "OUT_OF_MEMORY", "NODE_FAIL", "BOOT_FAIL", "PREEMPTED", "DEADLINE", "REVOKED"})
TERMINAL_STATES = FAILED_STATES | {"COMPLETED", "CANCELLED"}
STOPPED_BY_SLURM = frozenset({"TIMEOUT", "NODE_FAIL", "BOOT_FAIL", "PREEMPTED", "DEADLINE"})  # the helper may have seen SIGTERM and recorded `cancelled`
FINAL_FILE_STATES = ("finished", "failed", "cancelled")
EXPLANATIONS = {
    "TIMEOUT": "the job exceeded its Slurm time limit",
    "OUT_OF_MEMORY": "the job was killed for exceeding its memory limit",
    "NODE_FAIL": "the node failed while the job ran",
    "BOOT_FAIL": "the node failed to boot for the job",
    "PREEMPTED": "the job was preempted",
    "DEADLINE": "the job could not finish before its deadline",
    "REVOKED": "the job was revoked after another cluster started it",
}

_TIME = re.compile(r"(?:(\d+)-)?(\d+)(?::(\d+))?(?::(\d+))?\Z")


def parse_slurm_time(text: str) -> int | None:
    """Seconds of a Slurm time (`M`, `M:S`, `H:M:S`, `D-H`, `D-H:M`, `D-H:M:S`), None for `UNLIMITED` or `INFINITE` or text that is none."""
    text = text.strip()
    if text.upper() in ("UNLIMITED", "INFINITE", "NOT_SET", ""):
        return None
    m = _TIME.match(text)
    if not m:
        return None
    days, a, b, c = m.group(1), m.group(2), m.group(3), m.group(4)
    if days is not None:  # D-H, D-H:M, D-H:M:S
        return int(days) * 86400 + int(a) * 3600 + int(b or 0) * 60 + int(c or 0)
    if c is not None:
        return int(a) * 3600 + int(b) * 60 + int(c)
    if b is not None:
        return int(a) * 60 + int(b)
    return int(a) * 60


def format_slurm_time(seconds: float) -> str:
    """`H:MM:SS` rounded up to whole minutes, for a derived `--time`."""
    minutes = max(1, math.ceil(seconds / 60))
    return f"{minutes // 60}:{minutes % 60:02d}:00"


def state_word(text: str) -> str:
    """The state of a `sacct` or `squeue` field: its first word (`CANCELLED by 1001` is `CANCELLED`), upper case, `+` dropped."""
    parts = text.strip().split()
    return parts[0].rstrip("+").upper() if parts else ""


def map_state(word: str) -> JobState | None:
    """The run state for a Slurm state word, None for a word this table does not know."""
    word = state_word(word)
    if word in QUEUED_STATES:
        return JobState.QUEUED
    if word in RUNNING_STATES:
        return JobState.RUNNING
    if word == "COMPLETED":
        return JobState.FINISHED
    if word == "CANCELLED":
        return JobState.CANCELLED
    if word in FAILED_STATES:
        return JobState.FAILED
    return None


def gres_value(gpus) -> str | None:
    """`gpu:N` or `gpu:TYPE:N` for the `gpus` setting (a count or `TYPE:COUNT`), None for zero or unset."""
    if gpus is None or gpus is False:
        return None
    text = str(gpus)
    if text in ("0", ""):
        return None
    return "gpu:" + text


def _directive_value(value: str, what: str) -> str:
    if any(c in value for c in "\n\r\0"):
        raise JobError(f"the {what} holds a line break or NUL byte, which an #SBATCH line cannot carry")
    return value


def _quoted(path: str, what: str) -> str:
    """A path as an `#SBATCH` value: double-quoted, `%` doubled (Slurm reads `%j` and the like in file names)."""
    _directive_value(path, what)
    if '"' in path:
        raise JobError(f"the {what} {path!r} contains a double quote, which an #SBATCH line cannot carry")
    return '"' + path.replace("%", "%%") + '"'


def directives(options: Mapping, job: JobSpec, run_dir: str, grace: float, *, array: str | None = None) -> list[str]:
    """The `#SBATCH` lines for `job` under the scheduler's `options` (the target's `scheduler:` settings)."""
    d: list[str] = [f"--job-name={_directive_value(job.name, 'job name')}",
                    f"--output={_quoted(posixpath.join(run_dir, SLURM_STDOUT), 'run directory')}",
                    f"--error={_quoted(posixpath.join(run_dir, SLURM_STDERR), 'run directory')}",
                    "--open-mode=append",
                    f"--chdir={_quoted(run_dir, 'run directory')}"]
    for key, flag in (("partition", "--partition"), ("account", "--account"), ("qos", "--qos"), ("nodes", "--nodes"),
                      ("cpus", "--cpus-per-task"), ("mem", "--mem")):
        if options.get(key) is not None:
            d.append(f"{flag}={_directive_value(str(options[key]), key)}")
    time_limit = options.get("time")
    if time_limit is None and job.timeout:
        time_limit = format_slurm_time(job.timeout + grace + 60)  # leave the helper time to record a timeout before Slurm stops the job
    if time_limit is not None:
        d.append(f"--time={_directive_value(str(time_limit), 'time')}")
    gres = gres_value(options.get("gpus"))
    if gres:
        d.append(f"--gres={gres}" if options.get("gpu_flag", "gres") == "gres" else f"--gpus={gres[len('gpu:'):]}")
    if array:
        d.append(f"--array={_directive_value(array, 'array')}")
    lines = [f"#SBATCH {x}" for x in d]
    for raw in options.get("extra") or ():
        text = _directive_value(str(raw).strip(), "extra directive")
        if not text:
            continue
        lines.append(text if text.startswith("#SBATCH") else f"#SBATCH {text}")
    return lines


def build_script(options: Mapping, job: JobSpec, *, run_dir: str, code_dir: str, cwd: str, python: str, helper: str,
                 grace: float, array: str | None = None, pre: Sequence[str] = ()) -> str:
    """The text of `job.sbatch`. Environment values are not in it: only the names, in a comment. `pre` holds
    shell lines that run before the helper starts (the seam for job arrays)."""
    argv = list(job.command.argv)
    if job.setup:
        script = "set -e\n" + "\n".join(job.setup) + '\nexec "$@"'
        argv = ["bash", "-c", script, "acadus", *argv]
    helper_argv: list[str] = [python, HostPath(helper), "--run-dir", HostPath(run_dir), "--cwd", HostPath(cwd), "--root", HostPath(code_dir),
                              "--grace", f"{grace:g}"]
    for art_id, path in job.artifacts:
        helper_argv += ["--artifact", f"{art_id}={path}"]
    if job.timeout:
        helper_argv += ["--timeout", f"{job.timeout:g}"]
    helper_argv += ["--", *argv]
    names = sorted(n for n in job.command.env if ENV_NAME.match(n))
    lines = ["#!/bin/bash", *directives(options, job, run_dir, grace, array=array),
             "# Written by acadus-exp. Values of environment variables are never written to this file: sbatch carries them (--export=ALL).",
             "# Environment variables of the job: " + (" ".join(names) if names else "none"), *pre,
             "exec " + " ".join(quote_arg(a) for a in helper_argv)]
    return "\n".join(lines) + "\n"


@dataclass(frozen=True)
class SlurmInfo:
    """What `squeue` or `sacct` says about one job."""

    state: str  # a Slurm state word
    reason: str | None = None
    exit_code: str | None = None  # `sacct`'s `EXIT:SIGNAL`
    live: bool = False  # `squeue` lists the job as pending or running

    @property
    def mapped(self) -> JobState | None:
        return map_state(self.state)


def exit_from_slurm(text: str | None, word: str) -> int | None:
    """An exit code from `sacct`'s `EXIT:SIGNAL`: the exit status when nonzero, else 128 plus the signal.
    None for zero, and for Slurm's own out-of-memory signal."""
    if not text or ":" not in text:
        return None
    try:
        code, sig = (int(x) for x in text.split(":", 1))
    except ValueError:
        return None
    if code:
        return code
    if sig and word != "OUT_OF_MEMORY":
        return 128 + sig
    return None


class SlurmScheduler(DirectScheduler):
    kind: ClassVar[str] = "slurm"
    api_version: ClassVar[int] = API_VERSION
    queues: ClassVar[bool] = True  # a job can wait in a queue: the run stays `queued` until Slurm starts it

    def __init__(self, spec, host, grace: float | None = None, helper_python: str | None = None):
        super().__init__(spec, host, grace=grace, helper_python=helper_python)
        self.options: Mapping = dict(getattr(spec, "options", {}) or {})
        self._bins: dict[str, str] = {}

    # Commands on the host -----------------------------------------------------------------

    @property
    def _remote(self) -> bool:
        return self.host.kind != "local"

    def _path(self, value: str) -> str:
        return HostPath(value) if self._remote and value.startswith(("~", "$")) else value

    def find(self, name: str, *, required: bool = True) -> str | None:
        """The program `name` on the host: `bin_dir`, `PATH`, the usual install folders, a login shell. None (or a JobError) when absent."""
        if name in self._bins:
            return self._bins[name]
        found: str | None = None
        bin_dir = self.options.get("bin_dir")
        try:
            if bin_dir:
                candidate = posixpath.join(str(bin_dir), name)
                if self.host.run(["sh", "-c", 'test -x "$1"', "sh", self._path(candidate)], timeout=30).returncode == 0:
                    found = candidate
            if found is None:
                res = self.host.run(["sh", "-c", 'command -v "$1"', "sh", name], timeout=30)
                out = res.stdout.strip().splitlines()
                if res.returncode == 0 and out and out[-1].startswith("/"):
                    found = out[-1]
            if found is None:
                for base in INSTALL_DIRS:
                    candidate = posixpath.join(base, name)
                    if self.host.run(["sh", "-c", 'test -x "$1"', "sh", candidate], timeout=30).returncode == 0:
                        found = candidate
                        break
            if found is None:
                res = self.host.run(["bash", "-lc", 'command -v "$1"', "bash", name], timeout=60)
                out = res.stdout.strip().splitlines()
                if res.returncode == 0 and out and out[-1].startswith("/"):
                    found = out[-1]
        except HostError as e:
            raise JobError(f"cannot look for {name} on the host: {e}") from e
        if found is None:
            if required:
                raise JobError(f"{name} was not found on the host (not in bin_dir, on PATH, in the usual install folders, or in a login shell); "
                               f"is this a Slurm host? Set bin_dir in the scheduler settings when the commands live elsewhere")
            return None
        self._bins[name] = found
        return found

    def _call(self, name: str, *args: str, env: Mapping[str, str] | None = None, timeout: float = 60):
        exe = self.find(name)
        try:
            return self.host.run([self._path(exe), *args], env=env, timeout=timeout)
        except HostError as e:
            raise JobError(f"cannot run {name} on the host: {e}") from e

    def _absolute(self, path: str) -> str:
        """`path` as an absolute path, for an `#SBATCH` line, which no shell expands."""
        if path.startswith(("~", "$")):
            if hasattr(self.host, "resolve"):
                return self.host.resolve(path)
            return os.path.expanduser(os.path.expandvars(path))
        return path

    # submit ---------------------------------------------------------------------------------

    def submit(self, job: JobSpec) -> JobHandle:
        run_dir = self._absolute(job.run_dir)
        code_dir = self._absolute(job.code_dir or job.run_dir)
        cwd = posixpath.join(code_dir, job.command.cwd) if job.command.cwd else code_dir
        path = HostPath if self._remote else str
        helper = posixpath.join(run_dir, HELPER_NAME)
        script_path = posixpath.join(run_dir, SCRIPT_NAME)
        try:
            mk = self.host.run(["mkdir", "-p", path(run_dir)])
            if mk.returncode != 0:
                raise JobError(f"cannot create the run directory {run_dir}: {mk.stderr.strip()}")
            self.host.put(HELPER_SOURCE, helper)
            python = self.helper_python_exe()
            text = build_script(self.options, job, run_dir=run_dir, code_dir=code_dir, cwd=cwd, python=python, helper=helper, grace=self.grace)
            self._put_script(text, script_path)
            res = self._call("sbatch", "--parsable", "--export=ALL", path(script_path), env=job.command.env, timeout=120)
        except HostError as e:
            raise JobError(f"cannot start the job: {e}") from e
        if res.returncode != 0:
            raise JobError(f"sbatch refused the job (exit {res.returncode}): {(res.stderr or res.stdout).strip()[-500:]}")
        line = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else ""
        job_id, _, cluster = line.partition(";")
        if not re.fullmatch(r"\d+(_\d+)?", job_id):
            raise JobError(f"sbatch printed no job id: {(res.stdout or res.stderr).strip()[-200:]}")
        data = {"grace": f"{self.grace:g}", "script": SCRIPT_NAME}
        if cluster:
            data["cluster"] = cluster
        return JobHandle(self.kind, job_id, run_dir, data)

    def _put_script(self, text: str, remote_path: str) -> None:
        with tempfile.TemporaryDirectory(prefix="acadus-sbatch-") as tmp:
            local = Path(tmp) / SCRIPT_NAME
            local.write_text(text, encoding="utf-8")
            local.chmod(0o600)
            self.host.put(local, remote_path)

    # status ---------------------------------------------------------------------------------

    def _cluster_args(self, handle: JobHandle) -> list[str]:
        cluster = handle.data.get("cluster")
        return ["--clusters", cluster] if cluster else []

    def snapshot(self, handle: JobHandle) -> SlurmInfo | None:
        """What Slurm says about the job now: `squeue` for a job it still holds, else `sacct`. None when neither knows it."""
        jid = handle.job_id
        cluster = self._cluster_args(handle)
        res = self._call("squeue", "--noheader", "--states=all", *cluster, "--jobs", jid, "-o", "%T|%r")
        line = next((ln for ln in res.stdout.splitlines() if "|" in ln), None) if res.returncode == 0 else None
        live: SlurmInfo | None = None
        if line:
            word, _, reason = line.partition("|")
            info = SlurmInfo(state_word(word), reason.strip() or None, None, state_word(word) in QUEUED_STATES | RUNNING_STATES)
            if info.live:
                return info
            live = info
        if self.find("sacct", required=False) is None:
            return live
        sres = self._call("sacct", "--noheader", "--parsable2", "--allocations", *cluster, "--jobs", jid, "-o", "State,ExitCode,Reason")
        row = next((ln for ln in sres.stdout.splitlines() if "|" in ln), None) if sres.returncode == 0 else None
        if row:
            parts = row.split("|")
            word = state_word(parts[0])
            return SlurmInfo(word, (parts[2].strip() if len(parts) > 2 and parts[2].strip() not in ("", "None") else None), parts[1].strip() or None,
                             word in QUEUED_STATES | RUNNING_STATES)
        return live

    def _cancel_requested(self, run_dir: str) -> bool:
        try:
            return self.host.exists(posixpath.join(run_dir, CANCEL_MARKER))
        except HostError:
            return False

    def _tail(self, run_dir: str, name: str = SLURM_STDERR, size: int = 400) -> str:
        try:
            data = self.read(posixpath.join(run_dir, name)) or b""
        except HostError:
            return ""
        return data.decode("utf-8", "replace").strip()[-size:]

    def status(self, handle: JobHandle) -> JobStatus:
        run_dir = handle.run_dir
        data = self.read_status(run_dir)
        final = data if data is not None and data.get("state") in FINAL_FILE_STATES else None
        info = self.snapshot(handle)
        if final is not None and info is not None and info.live:
            info = self._settle(handle, info)  # the helper is done and Slurm is still closing the job; wait for its last word
            data = self.read_status(run_dir)
            final = data if data is not None and data.get("state") in FINAL_FILE_STATES else final
        if info is not None and info.live:
            return self._live(info, data)
        if final is not None:
            return self._final_with_slurm(final, info, run_dir)
        return self._gone(handle, info, run_dir)

    def _settle(self, handle: JobHandle, info: SlurmInfo) -> SlurmInfo | None:
        deadline = time.monotonic() + SETTLE_SECONDS
        while info is not None and info.live and time.monotonic() < deadline:
            _pause(1.0)
            info = self.snapshot(handle)
        return info

    @staticmethod
    def _live(info: SlurmInfo, data: Mapping | None) -> JobStatus:
        if info.mapped is JobState.QUEUED:
            return JobStatus(JobState.QUEUED, detail=info.reason or info.state.lower(), scheduler_state=info.state)
        return JobStatus(JobState.RUNNING, scheduler_state=info.state)

    def _final_with_slurm(self, final: Mapping, info: SlurmInfo | None, run_dir: str) -> JobStatus:
        base = self._final(final)
        word = info.state if info is not None and info.state in TERMINAL_STATES else None
        state, detail, timed_out = base.state, base.detail, bool(final.get("timed_out"))
        if state is JobState.CANCELLED and word in STOPPED_BY_SLURM and not self._cancel_requested(run_dir):
            state, timed_out = JobState.FAILED, word == "TIMEOUT"  # Slurm sent the SIGTERM that the helper recorded as a cancel
            detail = f"{EXPLANATIONS[word]} (Slurm {word})"
        elif state is JobState.FAILED and word in EXPLANATIONS and not detail:
            detail = f"{EXPLANATIONS[word]} (Slurm {word})"
        if word == "TIMEOUT" and state is JobState.FAILED:
            timed_out = True
        return JobStatus(state, base.exit_code, detail, word, timed_out)

    def _gone(self, handle: JobHandle, info: SlurmInfo | None, run_dir: str) -> JobStatus:
        """No final `status.json`, and Slurm no longer runs the job."""
        if info is None:
            return JobStatus(JobState.LOST, None, f"Slurm job {handle.job_id} is gone (squeue and sacct do not know it) and status.json has no final state")
        mapped = info.mapped
        word = info.state
        if mapped is JobState.FINISHED:
            for _ in range(3):  # a shared file system can show the file a moment after the job ended
                _pause(1.0)
                data = self.read_status(run_dir)
                if data is not None and data.get("state") in FINAL_FILE_STATES:
                    return self._final_with_slurm(data, info, run_dir)
            return JobStatus(JobState.LOST, None, f"Slurm job {handle.job_id} completed but status.json has no final state", word)
        if mapped is JobState.CANCELLED:
            return JobStatus(JobState.CANCELLED, None, "Slurm cancelled the job", word)
        if mapped is JobState.FAILED:
            reason = EXPLANATIONS.get(word, f"the job ended as {word}")
            tail = self._tail(run_dir)
            detail = f"{reason} (Slurm {word})" + (f"; slurm.err ends: {tail}" if tail else "")
            return JobStatus(JobState.FAILED, exit_from_slurm(info.exit_code, word), detail, word, word == "TIMEOUT")
        return JobStatus(JobState.LOST, None, f"Slurm reports the unknown state {word} for job {handle.job_id}", word)

    # cancel ---------------------------------------------------------------------------------

    def cancel(self, handle: JobHandle) -> None:
        if self.status(handle).state.terminal:
            return
        marker = posixpath.join(handle.run_dir, CANCEL_MARKER)
        try:
            self.host.run(["sh", "-c", 'touch "$1"', "sh", HostPath(marker) if self._remote else marker], timeout=30)
        except HostError as e:
            raise JobError(f"cannot write {marker}: {e}") from e
        res = self._call("scancel", *self._cluster_args(handle), handle.job_id)
        text = (res.stderr or res.stdout)
        if res.returncode != 0 and not re.search(r"already completing or completed|Invalid job id", text):
            raise JobError(f"scancel {handle.job_id} failed (exit {res.returncode}): {text.strip()[-300:]}")

    def escalate(self, handle: JobHandle) -> None:
        """`scancel --signal=KILL --full`: SIGKILL to every process of the job, the batch shell included."""
        if self.status(handle).state.terminal:
            return
        res = self._call("scancel", "--signal=KILL", "--full", *self._cluster_args(handle), handle.job_id)
        text = (res.stderr or res.stdout)
        if res.returncode != 0 and not re.search(r"already completing or completed|Invalid job id", text):
            raise JobError(f"scancel --signal=KILL {handle.job_id} failed (exit {res.returncode}): {text.strip()[-300:]}")

    # check ----------------------------------------------------------------------------------

    def check(self) -> list[dict]:
        """The checks of `targets check`: the Slurm commands, the partition, the account, the time limit, the GPUs."""
        out: list[dict] = []

        def add(name: str, status: str, message: str) -> None:
            out.append({"check": name, "status": status, "message": message})

        try:
            for name in ("sbatch", "squeue", "scancel"):
                found = self.find(name, required=False)
                if found:
                    add(name, "ok", found)
                else:
                    add(name, "failed", f"{name} was not found on the host (not in bin_dir, PATH, the usual install folders, or a login shell)")
            sacct = self.find("sacct", required=False)
            add("sacct", "ok" if sacct else "warning",
                sacct or "sacct was not found: a job that Slurm no longer lists will be `lost`, with no final Slurm state (TIMEOUT, OUT_OF_MEMORY)")
            if any(c["status"] == "failed" for c in out):
                return out
            sinfo = self.find("sinfo", required=False)
            if sinfo is None:
                add("sinfo", "warning", "sinfo was not found, so the partition, time limit, and GPUs are not checked")
            else:
                out.extend(self._partition_checks(sinfo))
            if self.options.get("account"):
                out.append(self._account_check(str(self.options["account"])))
        except JobError as e:
            add("slurm", "failed", str(e))
        return out

    def _sinfo(self, sinfo: str, fmt: str, partition: str | None = None) -> list[list[str]]:
        argv = [self._path(sinfo), "--noheader", "-o", fmt]
        if partition:
            argv += ["-p", partition]
        try:
            res = self.host.run(argv, timeout=60)
        except HostError as e:
            raise JobError(f"cannot run sinfo: {e}") from e
        if res.returncode != 0:
            raise JobError(f"sinfo failed: {(res.stderr or res.stdout).strip()[-200:]}")
        return [ln.split("|") for ln in res.stdout.splitlines() if ln.strip()]

    def _partition_checks(self, sinfo: str) -> list[dict]:
        out: list[dict] = []
        try:
            rows = self._sinfo(sinfo, "%P|%l|%G|%a")
        except JobError as e:
            return [{"check": "sinfo", "status": "warning", "message": str(e)}]
        partitions = {r[0].rstrip("*"): r for r in rows if len(r) >= 4}
        default = next((r[0].rstrip("*") for r in rows if r[0].endswith("*")), None)
        wanted = self.options.get("partition")
        if wanted and wanted not in partitions:
            out.append({"check": "partition", "status": "failed", "message": f"the partition '{wanted}' is not in sinfo (partitions: {', '.join(sorted(partitions)) or 'none'})"})
            return out
        name = wanted or default
        if wanted:
            out.append({"check": "partition", "status": "ok", "message": f"the partition '{wanted}' exists"})
        elif default:
            out.append({"check": "partition", "status": "ok", "message": f"no partition is set; Slurm's default is '{default}'"})
        row = partitions.get(name) if name else None
        if row is None:
            return out
        limit = parse_slurm_time(row[1])
        asked = self.options.get("time")
        if asked is not None:
            seconds = parse_slurm_time(str(asked))
            if limit is not None and seconds is not None and seconds > limit:
                out.append({"check": "time", "status": "failed", "message": f"time {asked} is longer than the {row[1]} that partition '{name}' allows"})
            else:
                out.append({"check": "time", "status": "ok", "message": f"time {asked} is within the limit of partition '{name}' ({row[1]})"})
        gpus = self.options.get("gpus")
        if gres_value(gpus):
            gres_text = row[2]
            count = re.search(r"gpu(?::[\w.-]+)?:(\d+)", gres_text)
            wanted_type = str(gpus).split(":")[0] if ":" in str(gpus) else None
            if "gpu" not in gres_text:
                out.append({"check": "gpus", "status": "failed", "message": f"gpus is set, and partition '{name}' lists no gpu gres (it lists '{gres_text}')"})
            elif wanted_type and wanted_type not in gres_text:
                out.append({"check": "gpus", "status": "failed", "message": f"the gpu type '{wanted_type}' is not in the gres of partition '{name}' ('{gres_text}')"})
            else:
                out.append({"check": "gpus", "status": "ok", "message": f"partition '{name}' has gres '{gres_text}'" + (f" ({count.group(1)} per node)" if count else "")})
        return out

    def _account_check(self, account: str) -> dict:
        sacctmgr = self.find("sacctmgr", required=False)
        if sacctmgr is None:
            return {"check": "account", "status": "warning", "message": "sacctmgr was not found, so the account is not checked"}
        try:
            res = self.host.run([self._path(sacctmgr), "-n", "-P", "show", "assoc", "user=" + self._user(), "format=account"], timeout=60)
        except HostError as e:
            return {"check": "account", "status": "warning", "message": f"cannot run sacctmgr: {e}"}
        accounts = sorted({ln.strip() for ln in res.stdout.splitlines() if ln.strip()})
        if res.returncode != 0 or not accounts:
            return {"check": "account", "status": "warning", "message": f"sacctmgr listed no accounts ({(res.stderr or '').strip()[-150:] or 'accounting may be off'}), so '{account}' is not confirmed"}
        if account in accounts:
            return {"check": "account", "status": "ok", "message": f"account '{account}' is one of yours ({', '.join(accounts)})"}
        return {"check": "account", "status": "failed", "message": f"account '{account}' is not among your accounts ({', '.join(accounts)})"}

    def _user(self) -> str:
        try:
            res = self.host.run(["id", "-un"], timeout=30)
            return res.stdout.strip() or os.environ.get("USER", "")
        except HostError:
            return os.environ.get("USER", "")


__all__ = ["SlurmScheduler", "build_script", "directives", "map_state", "parse_slurm_time", "format_slurm_time", "state_word", "quote_path"]
