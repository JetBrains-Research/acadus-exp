"""The five extension interfaces of acadus-exp, as typing Protocols.

Each implementation is a class (or a factory with the same `kind` and `api_version`
attributes) published under an entry point group:

| Interface   | Group                    | Construction                                  |
|-------------|--------------------------|-----------------------------------------------|
| Runner      | `acadus_exp.runners`     | `cls()`                                       |
| Host        | `acadus_exp.hosts`       | `cls(spec: HostSpec)`                         |
| Scheduler   | `acadus_exp.schedulers`  | `cls(spec: SchedulerSpec, host: Host)`        |
| Environment | `acadus_exp.environments`| `cls(spec: EnvSpec, host: Host)`              |
| Tracker     | `acadus_exp.trackers`    | `cls(options: Mapping[str, Any])`             |

Every implementation has two class attributes:

- `kind: str`: the name used in the manifest or the configuration (`python`, `ssh`, `slurm`).
- `api_version: int`: the interface version it was written for. The registry loads an
  implementation only when this equals `API_VERSION`; a breaking change to any interface here
  raises `API_VERSION`.

Conventions that hold for every method:

- Errors. A method raises `AcadusExpPluginError` or a subclass for a failure it understands (the
  message is shown to the person as is) and lets nothing else escape on purpose. A bug may raise
  any other exception; the caller reports it as an internal error with the traceback.
- Paths on a host are POSIX strings. They may contain unexpanded `$VAR` or a leading `~/`, which the
  host's shell expands; implementations quote everything else.
- No secrets. Values of environment variables never appear in an argument list that
  is logged, in an exception message, or in a return value.
- Cancellation. Long calls take a `timeout` (seconds) where waiting is possible. A call
  that is interrupted (`KeyboardInterrupt`) leaves no partial state that a later call cannot repair.
- Idempotency is stated per method.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, ClassVar, Protocol, runtime_checkable

API_VERSION = 1

# The operations each interface must offer, checked by the registry before an implementation is used.
REQUIRED_OPERATIONS: dict[str, tuple[str, ...]] = {
    "runner": ("command",),
    "host": ("run", "put", "get", "exists"),
    "scheduler": ("submit", "status", "cancel", "logs"),
    "environment": ("wrap", "identity"),
    "tracker": ("start", "log_params", "log_metrics", "finish", "import_run"),
}


class AcadusExpPluginError(Exception):
    """A failure an implementation understands. The message is for the person."""


class HostError(AcadusExpPluginError):
    """The host could not be reached or the transfer failed. A command that ran and exited non-zero is not a HostError.

    `code` is a stable name for the cause when one is known (`host-unreachable`, `auth-failed`,
    `host-key`); the command line reports it as the failure's `code`.
    """

    code: str | None = None

    def __init__(self, message: str = "", code: str | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code


class HostPath(str):
    """A host path that came from configuration and may hold a leading `~/` or `$VAR` references.

    In an argument list given to `Host.run`, a plain string is one literal argument, and a `HostPath`
    is a path whose `~/` prefix and `$VAR` references the host's shell expands (everything else in it
    is quoted). The `cwd` of `run` and the path arguments of `put`, `get`, and `exists` are always treated
    that way, as the module docstring says.
    """

    __slots__ = ()


class HostTimeout(HostError):
    """A call exceeded its `timeout`. The remote process has been asked to stop."""


class JobError(AcadusExpPluginError):
    """A scheduler could not submit, query, or cancel a job."""


class JobState(str, Enum):
    """The one set of job states. They are the lifecycle values of a run record.

    `queued`: accepted, not started. `running`: started. `finished`: exited with code 0.
    `failed`: exited non-zero, timed out, or the scheduler reports failure. `cancelled`: stopped
    on request. `lost`: the handle no longer resolves (the job vanished, the host was reset), so
    the outcome is unknown.
    """

    QUEUED = "queued"
    RUNNING = "running"
    FINISHED = "finished"
    FAILED = "failed"
    CANCELLED = "cancelled"
    LOST = "lost"

    @property
    def terminal(self) -> bool:
        return self in (JobState.FINISHED, JobState.FAILED, JobState.CANCELLED, JobState.LOST)


# ---------------------------------------------------------------------------------------------
# Values passed across the interfaces. All are serializable with `to_dict`.


@dataclass(frozen=True)
class Command:
    """What to execute, without saying where or inside what.

    `argv` is the program and its arguments, never a shell string. `env` holds additions to the
    environment of the process (names and values; handle values as secrets). `cwd` is relative to
    the run's code directory, or None for that directory. `inputs` are the project-relative paths the
    runner knows the command reads (for a Python producer, its script); they feed the fingerprint.
    """

    argv: tuple[str, ...]
    env: Mapping[str, str] = field(default_factory=dict)
    cwd: str | None = None
    inputs: tuple[str, ...] = ()

    def to_dict(self, *, redact_env: bool = True) -> dict:
        """The record form. Environment values are replaced by their names alone unless asked."""
        out: dict = {"argv": list(self.argv), "cwd": self.cwd, "inputs": list(self.inputs)}
        out["env"] = sorted(self.env) if redact_env else dict(self.env)
        return out


@dataclass(frozen=True)
class RunResult:
    """A finished foreground command on a host."""

    returncode: int
    stdout: str = ""
    stderr: str = ""


@dataclass(frozen=True)
class JobSpec:
    """What a scheduler is asked to start.

    `command` is already wrapped by the environment. `run_dir` is the host directory of the run
    (`<workdir>/<project>/<run id>/`) and holds the job's files: `stdout`, `stderr`, `exit_code`, and
    whatever the scheduler needs. `name` is a short label for queue listings.

    `code_dir` is the host directory that `command.cwd` and the artifact paths are relative to
    (None: `run_dir`). `artifacts` lists `(id, path)` pairs, paths relative to `code_dir`, that the
    host helper hashes when the job wrote them. `timeout` is a limit in seconds for the command, or None.
    """

    command: Command
    run_dir: str
    name: str
    setup: tuple[str, ...] = ()
    code_dir: str | None = None
    artifacts: tuple[tuple[str, str], ...] = ()
    timeout: float | None = None


@dataclass(frozen=True)
class JobHandle:
    """What a later process needs to find a job again. Stored in `.acadus/jobs/`."""

    scheduler: str  # the scheduler kind
    job_id: str  # a PID, a Slurm job id, ...
    run_dir: str
    data: Mapping[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"scheduler": self.scheduler, "job_id": self.job_id, "run_dir": self.run_dir, "data": dict(self.data)}

    @classmethod
    def from_dict(cls, d: Mapping[str, Any]) -> JobHandle:
        return cls(d["scheduler"], str(d["job_id"]), d["run_dir"], dict(d.get("data", {})))


@dataclass(frozen=True)
class JobStatus:
    state: JobState
    exit_code: int | None = None  # set for finished and failed jobs that ran
    detail: str | None = None  # the scheduler's own words, for a person (a queued job's reason)
    scheduler_state: str | None = None  # the scheduler's own state word (a Slurm state), when the scheduler has one
    timed_out: bool = False  # the scheduler stopped the job for exceeding its time limit


@dataclass(frozen=True)
class LogChunk:
    """Bytes of a log from `offset`, and the offset to ask for next."""

    data: bytes
    next_offset: int


@dataclass(frozen=True)
class WrappedCommand:
    """A command inside an environment.

    `argv` runs on the host. `prelude` lists shell lines that must run first in the same shell
    (`module load ...`, `source .../activate`); a scheduler puts them before `argv` in its script.
    `env` adds to the environment of the process. `mounts` lists the host paths a container mounts,
    so a scheduler or host can check they exist.
    """

    argv: tuple[str, ...]
    prelude: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    mounts: tuple[str, ...] = ()


@dataclass(frozen=True)
class RunInfo:
    run_id: str
    producer: str
    target: str | None = None
    params: Mapping[str, Any] = field(default_factory=dict)
    experiment: str | None = None
    tags: Mapping[str, str] = field(default_factory=dict)  # provenance to attach to the tracker's run (`acadus.run_id`, `acadus.commit`, ...)
    started_at: str | None = None  # ISO 8601 times of the run, for a tracker that stores them
    ended_at: str | None = None


@dataclass(frozen=True)
class ImportedRun:
    """A run read back from a tracker: parameters, final metrics, and the tracker's own id."""

    external_id: str
    params: Mapping[str, Any] = field(default_factory=dict)
    metrics: Mapping[str, float] = field(default_factory=dict)
    state: str | None = None


# ---------------------------------------------------------------------------------------------
# The interfaces


@runtime_checkable
class Runner(Protocol):
    """Producer to command. Group `acadus_exp.runners`. Built in: `python`, `command`.

    A runner is stateless and does no I/O.
    """

    kind: ClassVar[str]
    api_version: ClassVar[int]

    def command(self, producer: Any, params: Mapping[str, Any], *, project_python: str = "python3") -> Command:
        """Turn `producer` (a `manifest.Producer` whose `run.kind` is this runner's) and its
        resolved `params` (name to typed value, from `resolve_params`) into a Command.

        `project_python` is the interpreter that stands for a producer's `interpreter: project`;
        the caller takes it from the environment. Pure and idempotent: the same input always gives
        the same Command. Raises `AcadusExpPluginError` when the producer's fields do not fit the runner.
        """
        ...


@runtime_checkable
class Host(Protocol):
    """Where commands run and files go. Group `acadus_exp.hosts`. Built in: `local`, `ssh`.

    A host may keep a connection open between calls (`ssh` shares one control connection);
    `close()` is optional and releases it. All remote paths follow the conventions at the top of this module.
    """

    kind: ClassVar[str]
    api_version: ClassVar[int]

    def run(self, argv: Sequence[str], *, cwd: str | None = None, env: Mapping[str, str] | None = None,
            timeout: float | None = None, stdin: str | None = None) -> RunResult:
        """Run `argv` in the foreground on the host and wait for it.

        `env` adds to the host's environment. A command that exits non-zero returns normally with
        its `returncode`. Raises `HostError` when the host is unreachable or the command cannot start,
        and `HostTimeout` after `timeout` seconds. Not idempotent: it runs the command again each time.
        """
        ...

    def put(self, local: Path, remote: str, *, exclude: Sequence[str] = (), delete: bool = False) -> None:
        """Copy the file or folder `local` to `remote`, creating parents. A folder is copied by
        content, so `remote` becomes the folder. `exclude` holds rsync-style patterns; `delete`
        removes files under `remote` that `local` lacks. Idempotent. Raises `HostError`.
        """
        ...

    def get(self, remote: str, local: Path, *, exclude: Sequence[str] = ()) -> None:
        """Copy `remote` (a file or folder) to `local`, creating parents and replacing what is there.
        Idempotent. Raises `HostError`, including when `remote` does not exist.
        """
        ...

    def exists(self, remote: str) -> bool:
        """True when `remote` exists on the host. Pure. Raises `HostError` only when the host cannot be asked."""
        ...


@runtime_checkable
class Scheduler(Protocol):
    """How a job starts and is tracked. Group `acadus_exp.schedulers`. Built in: `direct`, `slurm`.

    A scheduler talks to its host only through the `Host` it was built with.
    """

    kind: ClassVar[str]
    api_version: ClassVar[int]

    def submit(self, job: JobSpec) -> JobHandle:
        """Start `job` and return at once with a handle. The job runs detached: it survives
        the end of this process and a lost connection. Raises `JobError` if it cannot be
        submitted; then nothing is left running. Not idempotent: each call starts a job.
        """
        ...

    def status(self, handle: JobHandle) -> JobStatus:
        """The current state on the common job states. A handle whose job no longer exists on
        the host gives `JobState.LOST`, not an error. Raises `JobError` only when the scheduler
        cannot be asked (then the caller retries). Pure.
        """
        ...

    def cancel(self, handle: JobHandle) -> None:
        """Ask the job to stop. Idempotent: cancelling a job that is already finished, cancelled,
        or lost does nothing. Returns when the request has been made, not when the job has stopped;
        poll `status` for `cancelled`. Raises `JobError` if the request could not be made.
        """
        ...

    def logs(self, handle: JobHandle, *, stream: str = "stdout", offset: int = 0, limit: int | None = None) -> LogChunk:
        """Read `stream` (`stdout` or `stderr`) from byte `offset`, at most `limit` bytes. An empty
        chunk with `next_offset == offset` means nothing new yet, also before the job has written
        anything. Pure; works after the job has ended. Raises `JobError` for an unknown stream.
        """
        ...


@runtime_checkable
class Environment(Protocol):
    """What the command runs inside. Group `acadus_exp.environments`. Built in: the eight kinds.

    An environment reads its settings from its `EnvSpec` and uses its `Host` only in `identity`.

    Four optional extras, which the built-in environments offer and the caller uses when present:
    a settable `code_dir` attribute (the host directory that relative paths in the settings resolve
    against; the caller sets it after construction), `project_python() -> str` (the interpreter
    that stands for a producer's `interpreter: project`), and `check() -> list[dict]` (cheap
    checks for `targets check`, each `{"check", "status", "message"}` with `status` one of `ok`,
    `warning`, `failed`), and `cleanup(run_dir)` (called when a run is finalized, to remove what a
    killed job left behind, such as a container; idempotent, best effort).
    """

    kind: ClassVar[str]
    api_version: ClassVar[int]

    def wrap(self, command: Command, *, run_dir: str) -> WrappedCommand:
        """Put `command` inside the environment. Pure: it builds the wrapped command and runs
        nothing. `run_dir` is the host directory of the run, which a container mounts as the working
        directory. Raises `AcadusExpPluginError` when the command cannot run in this environment.
        """
        ...

    def identity(self) -> Mapping[str, str | None]:
        """What the environment is, as a flat map: for example `interpreter_version`,
        `lockfile_hash`, `image_digest`, `modules`. A value that cannot be determined is None. The
        keys are part of the run record, so an implementation documents its own. Runs short
        probe commands on the host; idempotent. Raises `HostError` when the host cannot be reached.
        """
        ...


@runtime_checkable
class Tracker(Protocol):
    """Optional mirror of params and metrics to an experiment tracker. Group `acadus_exp.trackers`.

    A tracker failure never fails a run: the caller catches `AcadusExpPluginError`, records a
    warning, and goes on. Every method is safe to call twice.

    Optional extras that the built-in `mlflow` tracker offers and the caller uses when present:
    `log_artifact(external_id, path, *, artifact_path=None)` (upload a file; idempotent by name),
    `list_runs(experiment, limit=100) -> list[dict]` (the runs of a tracker experiment, newest first,
    each with `external_id`, `name`, `state`, `params`, `metrics`, `tags`, `start_time`), and
    `describe() -> dict` (version and sanitized location, for `track status`). `RunInfo.experiment` is the
    name of the acadus-exp experiment and `RunInfo.tags` the provenance to attach; the tracker's own
    `experiment_name` option overrides how the tracker experiment is named. The caller calls `start`,
    `log_params`, `log_metrics`, the optional uploads, and `finish` in this order, so a run is closed
    only after everything else reached the tracker. A tracker never receives a secret.
    """

    kind: ClassVar[str]
    api_version: ClassVar[int]

    def start(self, run: RunInfo) -> str:
        """Open a run in the tracker and return its external id. Idempotent per `run.run_id`."""
        ...

    def log_params(self, external_id: str, params: Mapping[str, Any]) -> None:
        """Record parameters. Idempotent; a repeated name keeps the last value."""
        ...

    def log_metrics(self, external_id: str, metrics: Mapping[str, float], *, step: int | None = None) -> None:
        """Record metrics, at `step` when given."""
        ...

    def finish(self, external_id: str, state: JobState) -> None:
        """Close the run with its final state. Idempotent."""
        ...

    def import_run(self, external_id: str) -> ImportedRun:
        """Read a run from the tracker. Raises `AcadusExpPluginError` when it does not exist."""
        ...


INTERFACES: dict[str, type] = {
    "runner": Runner,
    "host": Host,
    "scheduler": Scheduler,
    "environment": Environment,
    "tracker": Tracker,
}
