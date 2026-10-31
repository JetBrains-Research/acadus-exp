"""The `direct` scheduler: one detached process per job, through the host helper.

`submit` copies `acadus_helper.py` into the run directory and starts it with `--detach`, so the
job outlives this process. The helper runs the (already wrapped) command and writes
`<run_dir>/status.json`, which is the one source of the job's state, exit code, log hashes, and
output hashes, on every host. The job id is the helper's process id.

State from `status`:

| status.json | helper process | state |
|---|---|---|
| none yet | alive | `queued` |
| `running` | alive | `running` |
| `finished`, `failed`, `cancelled` | any | that state |
| none or `running` | gone | `lost` |

A helper counts as alive when `ps` shows its pid, the process is not a zombie, and its command
line names `acadus_helper.py` (a recycled pid does not count).

`cancel` sends SIGTERM to the helper, which stops the command's process group, waits the grace
period, sends SIGKILL, and records `cancelled`. `escalate` is the extra step for a helper that does
not answer: SIGKILL to the helper and to the command's group. It leaves no final status, so the
caller records the outcome.
"""
from __future__ import annotations

import json
import posixpath
import sys
import tempfile
import time
from collections.abc import Mapping
from pathlib import Path
from typing import ClassVar

from ..interfaces import API_VERSION, HostError, HostPath, JobError, JobHandle, JobSpec, JobState, JobStatus, LogChunk

HELPER_SOURCE = Path(__file__).resolve().parent.parent / "helper" / "acadus_helper.py"
HELPER_NAME = "acadus_helper.py"
DEFAULT_GRACE = 10.0
STREAMS = {"stdout": "stdout.log", "stderr": "stderr.log"}


class DirectScheduler:
    kind: ClassVar[str] = "direct"
    api_version: ClassVar[int] = API_VERSION

    def __init__(self, spec, host, grace: float | None = None, helper_python: str | None = None):
        self.spec = spec
        self.host = host
        self.grace = DEFAULT_GRACE if grace is None else float(grace)
        self.helper_python = helper_python

    def helper_python_exe(self) -> str:
        """The interpreter that runs the helper: this one on a local host, `helper_python` (default `python3`) on another.
        The helper needs Python 3.8 or later, which is checked on a remote host."""
        if self.host.kind == "local":
            return sys.executable
        python = self.helper_python or "python3"
        if python.startswith(("~", "$")):
            python = HostPath(python)
        probe = "import sys;print(sys.version_info[0]*100+sys.version_info[1])"
        try:
            res = self.host.run([python, "-c", probe], timeout=60)
        except HostError as e:
            raise JobError(f"cannot run '{python}' on the host: {e}") from e
        text = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else ""
        if res.returncode != 0 or not text.isdigit():
            raise JobError(f"'{python}' does not run on the host ({(res.stderr or res.stdout).strip()[-200:] or 'exit ' + str(res.returncode)}); set helper_python in the target to a Python 3.8 or later")
        if int(text) < 308:
            raise JobError(f"'{python}' on the host is Python {int(text) // 100}.{int(text) % 100}; the helper needs 3.8 or later (set helper_python in the target)")
        return python

    # Reading files through the host -----------------------------------------------------

    def read(self, path: str, offset: int = 0, limit: int | None = None) -> bytes | None:
        """Bytes of a host file from `offset`, or None when it does not exist."""
        fast = getattr(self.host, "read_range", None)
        if fast is not None:
            return fast(path, offset, limit)
        if not self.host.exists(path):
            return None
        with tempfile.TemporaryDirectory(prefix="acadus-read-") as tmp:
            target = Path(tmp) / "file"
            self.host.get(path, target)
            data = target.read_bytes()
        data = data[offset:]
        return data if limit is None else data[:limit]

    def read_status(self, run_dir: str) -> dict | None:
        """`status.json` of the run, or None when the helper has not written it."""
        raw = self.read(posixpath.join(run_dir, "status.json"))
        if not raw:
            return None
        try:
            data = json.loads(raw.decode("utf-8"))
        except ValueError:
            return None  # a half-copied file on a host that does not copy atomically; try again later
        return data if isinstance(data, dict) else None

    # Scheduler --------------------------------------------------------------------------

    def submit(self, job: JobSpec) -> JobHandle:
        run_dir = job.run_dir
        code_dir = job.code_dir or run_dir
        cwd = posixpath.join(code_dir, job.command.cwd) if job.command.cwd else code_dir
        argv = list(job.command.argv)
        if job.setup:
            script = "set -e\n" + "\n".join(job.setup) + '\nexec "$@"'
            argv = ["bash", "-c", script, "acadus", *argv]
        remote = self.host.kind != "local"
        path = HostPath if remote else str
        try:
            mk = self.host.run(["mkdir", "-p", path(run_dir)])
            if mk.returncode != 0:
                raise JobError(f"cannot create the run directory {run_dir}: {mk.stderr.strip()}")
            self.host.put(HELPER_SOURCE, posixpath.join(run_dir, HELPER_NAME))
            python = self.helper_python_exe()
            launch = [python, path(posixpath.join(run_dir, HELPER_NAME)), "--run-dir", path(run_dir), "--cwd", path(cwd), "--root", path(code_dir),
                      "--grace", f"{self.grace:g}", "--detach"]
            for art_id, path in job.artifacts:
                launch += ["--artifact", f"{art_id}={path}"]
            if job.timeout:
                launch += ["--timeout", f"{job.timeout:g}"]
            launch += ["--", *argv]
            res = self.host.run(launch, env=job.command.env, timeout=60)
        except HostError as e:
            raise JobError(f"cannot start the job: {e}") from e
        if res.returncode != 0:
            raise JobError(f"the host helper did not start (exit {res.returncode}): {(res.stderr or res.stdout).strip()[-500:]}")
        try:
            pid = int(json.loads(res.stdout.strip().splitlines()[-1])["helper_pid"])
        except (ValueError, KeyError, IndexError, TypeError) as e:
            raise JobError(f"the host helper printed no process id: {res.stdout.strip()[-200:]}") from e
        return JobHandle(self.kind, str(pid), run_dir, {"pid": str(pid), "grace": f"{self.grace:g}"})

    def _alive(self, handle: JobHandle) -> bool:
        pid = handle.data.get("pid") or handle.job_id
        try:
            res = self.host.run(["ps", "-o", "stat=,command=", "-p", str(pid)], timeout=30)
        except HostError as e:
            raise JobError(f"cannot ask the host about process {pid}: {e}") from e
        line = res.stdout.strip()
        if res.returncode != 0 or not line:
            return False
        stat, _, command = line.partition(" ")
        return not stat.startswith("Z") and HELPER_NAME in command

    def status(self, handle: JobHandle) -> JobStatus:
        data = self.read_status(handle.run_dir)
        if data is not None and data.get("state") in ("finished", "failed", "cancelled"):
            return self._final(data)
        alive = self._alive(handle)
        if not alive:
            data = self.read_status(handle.run_dir)  # the helper may have finished between the two reads
            if data is not None and data.get("state") in ("finished", "failed", "cancelled"):
                return self._final(data)
            return JobStatus(JobState.LOST, None, f"the helper process {handle.job_id} is gone and status.json has no final state")
        if data is not None and data.get("state") == "running":
            return JobStatus(JobState.RUNNING)
        return JobStatus(JobState.QUEUED)

    @staticmethod
    def _final(data: Mapping) -> JobStatus:
        detail = data.get("error")
        if data.get("timed_out"):
            detail = "the command exceeded its time limit"
        return JobStatus(JobState(data["state"]), data.get("exit_code"), detail)

    def cancel(self, handle: JobHandle) -> None:
        st = self.status(handle)
        if st.state.terminal:
            return
        if self.read_status(handle.run_dir) is None:
            for _ in range(20):  # the helper installs its signal handlers before it writes anything
                time.sleep(0.05)
                if self.read_status(handle.run_dir) is not None:
                    break
        pid = handle.data.get("pid") or handle.job_id
        try:
            self.host.run(["kill", "-s", "TERM", str(pid)], timeout=30)
        except HostError as e:
            raise JobError(f"cannot signal process {pid}: {e}") from e

    def escalate(self, handle: JobHandle) -> None:
        """SIGKILL the helper and the command's process group. Used when `cancel` was not enough."""
        if not self._alive(handle):
            return
        data = self.read_status(handle.run_dir) or {}
        try:
            if data.get("pid"):
                self.host.run(["kill", "-s", "KILL", "--", f"-{int(data['pid'])}"], timeout=30)
            self.host.run(["kill", "-s", "KILL", str(handle.data.get("pid") or handle.job_id)], timeout=30)
        except HostError as e:
            raise JobError(f"cannot kill the job: {e}") from e

    def logs(self, handle: JobHandle, *, stream: str = "stdout", offset: int = 0, limit: int | None = None) -> LogChunk:
        if stream not in STREAMS:
            raise JobError(f"unknown stream '{stream}' (stdout or stderr)")
        try:
            data = self.read(posixpath.join(handle.run_dir, STREAMS[stream]), offset, limit)
        except HostError as e:
            raise JobError(str(e)) from e
        if not data:
            return LogChunk(b"", offset)
        return LogChunk(data, offset + len(data))


__all__ = ["DirectScheduler", "HELPER_SOURCE", "DEFAULT_GRACE"]
