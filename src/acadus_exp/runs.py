"""The run pipeline: start a producer on a target, track the job, and finalize its record.

`start_run` resolves the producer, parameters, and target, takes the producer's lock, claims a run
id, writes the record in `queued`, submits the job through the scheduler, and moves the record to
`running`. `reconcile` asks the scheduler for the job's state and, when the job has ended, writes
the final record: state, exit code, log hashes from `status.json`, copied logs, the outputs hash, and
the inputs hash. `status`, `runs`, and `wait_run` all go through it, so a detached run is finalized by
whichever command looks at it first. See `docs/running.md`.
"""
from __future__ import annotations

import inspect
import json
import os
import posixpath
import shutil
import tempfile
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import codeship, fingerprint, runformat, runstore
from .compute import IMPLICIT_TARGET, ComputeConfig, HostSpec, Target
from .errors import ExpError
from .interfaces import AcadusExpPluginError, Command, HostError, JobError, JobHandle, JobSpec, JobState
from .manifest import ParamError, Producer, resolve_params
from .problems import errors as error_problems

TERMINAL = runformat.TERMINAL
ACTIVE = ("queued", "running")
GRACE_ENV = "ACADUS_EXP_GRACE"


def grace_seconds() -> float | None:
    """The grace period between SIGTERM and SIGKILL, from `ACADUS_EXP_GRACE` (default: the helper's 10 s)."""
    raw = os.environ.get(GRACE_ENV)
    try:
        value = float(raw) if raw else None
    except ValueError:
        return None
    return value if value is not None and value >= 0 else None


# Backends ----------------------------------------------------------------------------------

@dataclass
class Backend:
    target: Target
    host: Any
    scheduler: Any
    env: Any
    code_dir: str


def _registry_get(reg, interface: str, kind: str):
    try:
        return reg.get(interface, kind)
    except KeyError as e:
        raise ExpError(f"{e.args[0]}. Built: {', '.join(reg.kinds(interface)) or 'none'}.", code="not-available") from e


_HOSTS: dict[tuple, Any] = {}  # one host object per remote host, so a process keeps one control connection


def _host_for(host_cls, spec: HostSpec):
    if spec.kind == "local":
        return host_cls(spec)
    key = (host_cls, json.dumps(spec.to_dict(), sort_keys=True, default=str))
    if key not in _HOSTS:
        _HOSTS[key] = host_cls(spec)
    return _HOSTS[key]


def _construct(cls, *args, **optional):
    """`cls(*args, **optional)` with the optional keywords the constructor accepts."""
    accepted = inspect.signature(cls).parameters
    return cls(*args, **{k: v for k, v in optional.items() if v is not None and k in accepted})


def host_error(e: HostError) -> ExpError:
    return ExpError(str(e), code=e.code or "host-error")


def build_backend(reg, target: Target, root: Path) -> Backend:
    host_cls = _registry_get(reg, "host", target.host.kind)
    sched_cls = _registry_get(reg, "scheduler", target.scheduler.kind)
    env_cls = _registry_get(reg, "environment", target.env.kind)
    host = _host_for(host_cls, target.host)
    scheduler = _construct(sched_cls, target.scheduler, host, grace=grace_seconds(), helper_python=target.helper_python)
    env = env_cls(target.env, host)
    code_dir = str(root)  # a remote target gets its own code directory when the run starts
    if target.host.kind != "local" and target.code == "shared" and target.shared_path:
        code_dir = target.shared_path
    env.code_dir = code_dir
    return Backend(target, host, scheduler, env, code_dir)


def ships_code(target: Target) -> bool:
    """True when the run gets its own copy of the code under the work directory (`sync` or `clone`)."""
    return target.code in ("sync", "clone")


def prepare_host(backend: Backend, root: Path) -> str | None:
    """Connects to a remote host and expands its path settings: returns the absolute work directory (None for a
    local host) and sets the code directory of a `shared` target."""
    target, host = backend.target, backend.host
    if target.host.kind == "local":
        return os.path.expanduser(target.workdir) if target.workdir else None
    try:
        workdir = host.resolve(target.workdir) if target.workdir else None
        if target.code == "shared":
            backend.code_dir = host.resolve(target.shared_path) if target.shared_path else str(root)
            backend.env.code_dir = backend.code_dir
    except HostError as e:
        raise host_error(e) from e
    return workdir


def _helper_source() -> Path:
    from .schedulers.direct import HELPER_SOURCE
    return HELPER_SOURCE


def _helper_python(backend: Backend) -> str:
    getter = getattr(backend.scheduler, "helper_python_exe", None)
    try:
        return getter() if getter else (backend.target.helper_python or "python3")
    except JobError as e:
        raise ExpError(str(e), code="helper-python") from e


def resolve_target(cfg: ComputeConfig, producer: Producer, name: str | None) -> Target:
    """`--target`, else the producer's `target`, else the configured `default`, else the implicit `local`
    target (host local, scheduler direct, environment bare with `python3`)."""
    chosen = name or producer.target or cfg.default
    if chosen is None:
        return IMPLICIT_TARGET
    entry = cfg.entry(chosen)
    if entry is None:
        raise ExpError(f"no target named '{chosen}' (defined: {cfg.defined()}); name one of these, or add '{chosen}' under `targets:` in .acadus/compute.yaml", code="unknown-target")
    if entry.target is None:
        problems = [p.message for p in error_problems(entry.problems)]
        raise ExpError(f"target '{chosen}' is invalid: {'; '.join(problems)}", code="invalid-target", problems=problems)
    return entry.target


# Small helpers -----------------------------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_ms(ms: int) -> str:
    return runformat.iso(datetime.fromtimestamp(ms / 1000.0, timezone.utc))


CONTAINER_KINDS = ("docker", "podman", "apptainer")


def identity_record(kind: str, ident: Mapping[str, str | None]) -> dict:
    """The record's `environment_identity` from an environment's `identity()` map.

    A container kind has the identity `image=<digest>` (the image's content pins the interpreter and
    the packages); its Python version stays in `details`. The other kinds have `python=<version>` and
    `lock=<hash>`."""
    if kind in CONTAINER_KINDS and ident.get("image_digest"):
        out: dict = {"kind": kind, "identity": fingerprint.identity_string({"image": str(ident["image_digest"])})}
        details = {k: v for k, v in ident.items() if k not in ("image_digest", "lockfile_hash") and v}
        if details:
            out["details"] = details
        return out
    pairs = {"python": ident.get("interpreter_version") or "unknown"}
    if ident.get("lockfile_hash"):
        pairs["lock"] = ident["lockfile_hash"]
    if kind == "modules":
        pairs["modules"] = str(ident.get("modules") or "none")
    out = {"kind": kind, "identity": fingerprint.identity_string(pairs)}
    details = {k: v for k, v in ident.items() if k not in ("interpreter_version", "lockfile_hash", "modules") and v}
    if not ident.get("interpreter_version") and "problem" not in details:
        details["problem"] = "the Python version could not be determined"
    if details:
        out["details"] = details
    return out


def _fp_artifacts(producer: Producer) -> list[fingerprint.ArtifactDecl]:
    return [fingerprint.ArtifactDecl(a.id, a.kind, a.path, a.selector, a.format) for a in producer.artifacts]


def target_record(target: Target) -> dict:
    d = target.to_dict()
    host = d["host"]
    if host.get("kind") == "ssh":
        host = {"kind": "ssh", "alias": host.get("ssh")}  # the account and port stay in ~/.ssh/config
    return {"name": target.name, "host": host, "scheduler": d["scheduler"], "environment": d["env"]}


def summary(record: runformat.RunRecord, root: Path | None = None) -> dict:
    """The fields of a record that every command prints, under the record's own names."""
    out: dict = {"run_id": record.run_id, "producer_id": record.producer_id, "state": record.state,
                 "runner": record.runner, "record_version": record.read_version}
    if record.exit_code is not None:
        out["exit_code"] = record.exit_code
    if record.target and record.target.get("name"):
        out["target"] = record.target["name"]
    for name in ("job_id", "timestamp", "started_at", "ended_at", "duration_ms", "params", "seed", "inputs_hash",
                 "produced_at_commit", "patch_hash", "stdout_file", "stderr_file"):
        value = getattr(record, name)
        if value not in (None, {}):
            out[name] = value
    if record.scheduler_state:
        out["scheduler_state"] = record.scheduler_state
    if root is not None and record.state in ACTIVE:
        job = runstore.load_job(root, record.run_id) or {}
        seen = job.get("last_status") or {}
        if seen.get("state"):
            out["scheduler_state"] = seen["state"]
        if seen.get("detail"):
            out["scheduler_detail"] = seen["detail"]
    out["timed_out"] = record.timed_out
    out["cancelled"] = record.cancelled
    out["outputs_hash"] = dict(record.outputs_hash)
    out["produced_dirty"] = record.produced_dirty
    out["in_git"] = record.in_git
    if root is not None:
        out["record"] = str(runstore.record_path(root, record.run_id))
    return out


# Starting a run ----------------------------------------------------------------------------

@dataclass
class Started:
    record: runformat.RunRecord
    warnings: list[str]


class _LocalView:
    """The project folder on this machine, standing in for the code directory a shipped run will have."""

    kind = "local"

    @staticmethod
    def exists(path: str) -> bool:
        return os.path.exists(path)


def _preflight(backend: Backend, producer: Producer, command: Command, *, local_view: Path | None = None) -> None:
    host, code_dir = (_LocalView, str(local_view)) if local_view is not None else (backend.host, backend.code_dir)
    cwd = posixpath.join(code_dir, command.cwd) if command.cwd else code_dir
    if not host.exists(cwd):
        raise ExpError(f"the working directory '{command.cwd}' of producer '{producer.id}' does not exist (looked for {cwd})", code="cwd-missing")
    if producer.run.kind == "python":
        script = producer.run.options["script"]
        full = script if posixpath.isabs(script) else posixpath.join(cwd, script)
        if not host.exists(full):
            raise ExpError(f"the script '{script}' of producer '{producer.id}' does not exist (looked for {full})", code="script-missing")
        interpreter = command.argv[0]
        own = getattr(backend.env, "project_python", None)
        if local_view is not None:
            return  # the interpreter is looked for in the code directory the run gets, once it exists
        if "/" in interpreter and not (own and interpreter == own()):  # the environment reports its own interpreter's absence
            path = interpreter if posixpath.isabs(interpreter) else posixpath.join(cwd, interpreter)
            if not host.exists(path):
                raise ExpError(f"the interpreter '{interpreter}' of producer '{producer.id}' does not exist (looked for {path})", code="interpreter-missing")


def _acquire_lock(root: Path, producer_id: str, reg, *, wait: bool, progress: Callable[[str], None], sleep: Callable[[float], None]) -> None:
    announced = False
    while True:
        if runstore.try_lock(root, producer_id):
            return
        info = runstore.read_lock(root, producer_id)
        if info is None:
            continue
        if _lock_is_stale(root, producer_id, info, reg):
            runstore.remove_lock(root, producer_id)
            continue
        holder = info.get("run_id")
        if not wait:
            who = f"run {holder}" if holder else "another acadus-exp command that is starting a run"
            raise ExpError(f"producer '{producer_id}' is busy: {who} holds its lock (runs of one producer take turns)", code="lock-held", holder=holder)
        if not announced:
            progress(f"producer '{producer_id}' is busy ({holder or 'starting'}); waiting for its turn")
            announced = True
        sleep(0.5)


def _lock_is_stale(root: Path, producer_id: str, info: dict, reg) -> bool:
    """A lock is stale when the run it names has ended (finalizing it as a side effect) or its owner died before submitting."""
    holder = info.get("run_id")
    if not info or (holder is None and "pid" not in info):
        return info.get("_age", 0) > 5  # created and never filled in
    if holder is None:
        return not runstore.pid_alive(info.get("pid"))
    try:
        rec = reconcile(root, holder, reg)
    except (ExpError, JobError, AcadusExpPluginError):
        return False  # cannot tell; do not steal the lock
    if rec is None:
        return not runstore.pid_alive(info.get("pid"))
    if runstore.load_job(root, holder) is None:
        if rec.state in ACTIVE:
            return not runstore.pid_alive(info.get("pid"))
        return True
    return rec.state not in ACTIVE


@dataclass
class PreparedJob:
    """A run that is ready except for its submission: its record is `queued` and its job file has no handle yet."""

    run_id: str
    record: runformat.RunRecord
    job: dict
    spec: JobSpec
    backend: Backend


class ArrayBatch:
    """Collects the runs that `start_run(..., batch=)` prepares, for one `submit_batch` call (one job array)."""

    def __init__(self) -> None:
        self.jobs: list[PreparedJob] = []


def submit_batch(root: Path, batch: ArrayBatch, *, concurrency: int | None = None) -> list[JobHandle]:
    """Submits the prepared runs as one job array and records each run's handle. Raises `ExpError` (`submit-failed`, `not-available`
    for a scheduler without arrays) after failing every run of the batch."""
    root = Path(root)
    if not batch.jobs:
        return []
    scheduler = batch.jobs[0].backend.scheduler
    try:
        submit = getattr(scheduler, "submit_array", None)
        if submit is None:
            raise ExpError(f"the {batch.jobs[0].backend.target.scheduler.kind} scheduler cannot submit job arrays", code="not-available")
        handles = submit([j.spec for j in batch.jobs], concurrency=concurrency)
    except (JobError, AcadusExpPluginError, ExpError) as e:
        reason = str(e) if isinstance(e, ExpError) else f"the job array did not start: {e}"
        for j in batch.jobs:
            _fail_unstarted(root, j.run_id, reason)
        if isinstance(e, ExpError):
            raise
        raise ExpError(reason, code="submit-failed") from e
    now_ms = int(_now().timestamp() * 1000)
    for j, handle in zip(batch.jobs, handles, strict=True):
        j.job["handle"] = handle.to_dict()
        j.job["started_ms"] = now_ms
        runstore.save_job(root, j.run_id, j.job)
        j.record.job_id = handle.job_id
        runstore.save_run(root, j.record)
    batch.jobs = []
    return list(handles)


def cancel_arrays(root: Path, run_ids: list[str], reg) -> None:
    """Cancels, with one request each, the job arrays that these runs belong to (the runs of other kinds are left to `cancel_run`)."""
    root = Path(root)
    groups: dict[str, list[JobHandle]] = {}
    backends: dict[str, Backend] = {}
    for run_id in run_ids:
        job = runstore.load_job(root, run_id)
        if job is None or not job.get("handle"):
            continue
        handle = JobHandle.from_dict(job["handle"])
        array = handle.data.get("array_job")
        if array:
            groups.setdefault(array, []).append(handle)
            backends.setdefault(array, _backend_for(job, reg, root))
            job["cancel_requested_at"] = job.get("cancel_requested_at") or runformat.iso()
            runstore.save_job(root, run_id, job)
    for array, handles in groups.items():
        backends[array].scheduler.cancel_array(handles)


def start_run(root: Path, producer_id: str, *, reg, manifest, cfg: ComputeConfig, target_name: str | None = None,
              overrides: Mapping[str, Any] | None = None, seed: int | None = None, timeout: float | None = None,
              wait_lock: bool = True, progress: Callable[[str], None] = lambda m: None,
              sleep: Callable[[float], None] = time.sleep, experiment_id: str | None = None,
              tests: list[dict] | None = None, parallel: bool = False, batch: ArrayBatch | None = None) -> Started:
    """Starts a run. `experiment_id` and `tests` (when not None) replace the record's fields of those names.
    `parallel` skips the producer's lock; the caller guarantees that runs do not share a working directory
    (see `docs/experiments.md`). With `batch`, the run is prepared (code shipped, record `queued`, job file written) and
    not submitted: `submit_batch` submits everything the batch collected as one job array. A batch run skips the lock."""
    root = Path(root)
    if batch is not None:
        parallel = True
    producer = manifest.producer(producer_id)
    if producer is None:
        known = ", ".join(p.id for p in manifest.producers) or "none"
        raise ExpError(f"no producer '{producer_id}' in the manifest (producers: {known}); declare it in .acadus/manifest.yaml, and `acadus-exp manifest check` lists the manifest's problems", code="unknown-producer")
    if not runformat.NAME.match(producer.id):
        raise ExpError(f"producer id '{producer.id}' cannot name a run (letters, digits, and . _ : + -, starting with a letter or digit)", code="invalid-producer")
    try:
        runner = _registry_get(reg, "runner", producer.run.kind)()
    except ExpError:
        raise
    try:
        params = dict(resolve_params(producer, overrides).values)
    except ParamError as e:
        raise ExpError("; ".join(e.problems), code="invalid-params", problems=list(e.problems)) from e
    if timeout is not None and timeout <= 0:
        raise ExpError("--timeout must be a positive number of seconds", code="invalid-timeout")
    target = resolve_target(cfg, producer, target_name)
    backend = build_backend(reg, target, root)
    ship = ships_code(target)
    workdir = prepare_host(backend, root)

    def make_command() -> Command:
        python = backend.env.project_python() if hasattr(backend.env, "project_python") else "python3"
        try:
            return runner.command(producer, params, project_python=python)
        except AcadusExpPluginError as e:
            raise ExpError(str(e), code="runner-error") from e

    command = make_command()
    _preflight(backend, producer, command, local_view=root if ship else None)

    if not parallel:
        _acquire_lock(root, producer.id, reg, wait=wait_lock, progress=progress, sleep=sleep)
    run_id: str | None = None
    submitted = False
    try:
        def probe_environment() -> dict:
            try:
                ident = backend.env.identity()
            except AcadusExpPluginError as e:
                raise ExpError(str(e), code=getattr(e, "code", None) or "environment-error") from e
            if producer.run.kind == "python" and not ident.get("interpreter_version"):
                raise ExpError(f"cannot run producer '{producer.id}': {ident.get('problem') or 'the interpreter does not run'}", code="interpreter-missing")
            return ident

        if not ship:
            ident = probe_environment()
            identity = identity_record(target.env.kind, ident)

        script = producer.script
        own = ([script] if script else []) + list(producer.inputs) + [a for a in producer.args if not a.startswith("-") and (root / a).exists()]
        git = fingerprint.inspect_git(root / script if script and not os.path.isabs(script) else (Path(script) if script else root), own, root)
        warnings: list[str] = []
        if not git.in_git:
            warnings.append("the project is not in a git repository; the run records no commit")
        elif git.dirty:
            warnings.append("the working tree has changes that no commit holds; the run records a patch hash")

        run_id = runformat.reserve_run_id(runstore.runs_dir(root), producer.id, _now())
        if not parallel:
            runstore.set_lock_run(root, producer.id, run_id)
        remote_host = target.host.kind != "local"
        run_dir = (posixpath.join(workdir, root.name, run_id) if target.workdir and remote_host
                   else posixpath.join(os.path.expanduser(target.workdir), root.name, run_id) if target.workdir
                   else str(runstore.work_dir(root) / run_id))
        shipped = None
        if ship:
            progress(f"copying the code to the host ({target.code})")
            try:
                shipped = codeship.ship_code(backend.host, codeship.ShipRequest(
                    root, run_id, run_dir, target.code, git, target.sync_exclude, target.data,
                    [a.path for a in producer.artifacts if a.path not in producer.inputs],
                    _helper_source(),
                    _helper_python(backend), codeship.LOCK_WAIT), progress=progress, sleep=sleep)
            except HostError as e:
                raise host_error(e) from e
            backend.code_dir = shipped.code_dir
            backend.env.code_dir = shipped.code_dir
            warnings += shipped.warnings
            if shipped.dirty != "none":
                warnings.append(f"the code on the host is the {shipped.describe()}")
            command = make_command()  # the interpreter of an environment may depend on the code directory
            ident = probe_environment()
            identity = identity_record(target.env.kind, ident)
        warnings += list(getattr(backend.host, "warnings", ()))
        if ship and target.data and hasattr(backend.env, "data_mounts"):
            # The code directory holds links to the mapped host paths. A container sees a link's target only
            # when that path is mounted at the same place, so each mapped path is mounted read-only as it is.
            try:
                resolved = [backend.host.resolve(p) if hasattr(backend.host, "resolve") else os.path.expanduser(p) for p in target.data.values()]
            except HostError as e:
                raise host_error(e) from e
            backend.env.data_mounts = tuple(f"{p}:{p}:ro" for p in resolved)

        project_root = backend.code_dir if remote_host or ship else str(root)  # where the job sees the project
        extra_env = {"ACADUS_PROJECT_ROOT": project_root, "ACADUS_RUN_ID": run_id, "ACADUS_PRODUCER_ID": producer.id}
        if seed is not None:
            extra_env["ACADUS_SEED"] = str(seed)
        forwarded = {n: os.environ[n] for n in target.env_vars if n in os.environ}  # the target's `env_vars`: names in the configuration, values from this process
        try:
            wrapped = backend.env.wrap(Command(command.argv, {**forwarded, **command.env}, command.cwd, command.inputs), run_dir=run_dir)
        except AcadusExpPluginError as e:
            raise ExpError(str(e), code="environment-error") from e
        job_command = Command(tuple(wrapped.argv), {**forwarded, **command.env, **extra_env, **wrapped.env}, command.cwd, command.inputs)

        record = runformat.RunRecord.new(run_id, producer.id, "acadus-exp", at=runformat._time_from_run_id(run_id))
        record.script = script
        record.inputs = list(producer.inputs)
        record.artifacts = _fp_artifacts(producer)
        record.tests = [dict(t) for t in tests] if tests is not None else [t.to_dict() for t in producer.tests]
        record.experiment_id = experiment_id
        record.params = params or None
        record.seed = seed
        record.target = target_record(target)
        record.environment_identity = identity
        sig = {}
        if ident.get("interpreter_version"):
            sig["python_version"] = ident["interpreter_version"]
        if ident.get("lockfile_hash"):
            sig["deps_hash"] = ident["lockfile_hash"]
        record.env_signature = sig or None
        record.in_git = git.in_git
        record.produced_at_commit = git.commit
        record.produced_dirty = git.dirty
        record.patch_hash = git.patch_hash
        if git.in_git and git.root is not None:
            project_repo = fingerprint.repository_root(root)
            if project_repo is None or project_repo != git.root:
                rel = os.path.relpath(git.root, root.resolve()).replace(os.sep, "/")
                record.repo_root = rel or "."
        record.command = list(wrapped.argv)
        cwd = posixpath.join(backend.code_dir, command.cwd) if command.cwd else backend.code_dir
        record.cwd = cwd
        try:
            hostname = backend.host.run(["hostname"], timeout=30)
            record.host_name = hostname.stdout.strip() or None if hostname.returncode == 0 else None
        except Exception:
            record.host_name = None
        runstore.save_run(root, record)

        job: dict[str, Any] = {
            "run_id": run_id, "producer_id": producer.id, "owner_pid": os.getpid(), "created_at": record.timestamp,
            "target": target.to_dict(), "run_dir": run_dir, "code_dir": backend.code_dir, "handle": None,
            "timeout": timeout, "started_ms": None, "cancel_requested_at": None, "remote_code": ship,
            "code": ({"mode": shipped.method, "commit": shipped.commit, "source": shipped.source, "dirty": shipped.dirty,
                      "dirty_files": len(shipped.dirty_files), "linked_from": shipped.linked_from} if shipped else None),
            "producer_decl": {"id": producer.id, "script": script or "", "inputs": list(producer.inputs),
                              "args": list(producer.args), "env": dict(producer.env)},
        }
        runstore.save_job(root, run_id, job)
        spec = JobSpec(job_command, run_dir, run_id, (*target.setup, *wrapped.prelude), backend.code_dir,
                       tuple((a.id, a.path) for a in producer.artifacts), timeout)
        if batch is not None:
            batch.jobs.append(PreparedJob(run_id, record, job, spec, backend))
            submitted = True  # from here the batch owns the run: `submit_batch` submits it or fails it
            return Started(record, warnings)
        try:
            handle = backend.scheduler.submit(spec)
        except (JobError, AcadusExpPluginError) as e:
            raise ExpError(f"the job did not start: {e}", code="submit-failed") from e
        submitted = True
        job["handle"] = handle.to_dict()
        runstore.save_job(root, run_id, job)
        record.job_id = handle.job_id

        started_at, started_ms = None, None
        reader = getattr(backend.scheduler, "read_status", None)
        if getattr(backend.scheduler, "queues", False):
            # A queue can hold the job for hours: the record stays `queued` until the scheduler says it runs.
            job["started_ms"] = int(_now().timestamp() * 1000)
            runstore.save_job(root, run_id, job)
            runstore.save_run(root, record)
            return Started(record, warnings)
        for _ in range(60):
            data = reader(run_dir) if reader else None
            if data and (data.get("started_at") or data.get("started_at_ms")):
                started_ms = data.get("started_at_ms")
                started_at = data.get("started_at") or (_iso_ms(started_ms) if started_ms else None)
                break
            sleep(0.05)
        record.transition("running", at=started_at or runformat.iso(_now()))
        runstore.save_run(root, record)
        job["started_ms"] = started_ms or int(runformat.parse_iso(record.started_at).timestamp() * 1000)
        runstore.save_job(root, run_id, job)
        return Started(record, warnings)
    except HostError as e:
        if not submitted:
            _abort_start(root, producer.id, run_id, str(e), parallel)
        raise host_error(e) from e
    except BaseException as e:
        if not submitted:
            _abort_start(root, producer.id, run_id, str(e) if isinstance(e, ExpError) else f"{type(e).__name__}: {e}", parallel)
        raise


def _abort_start(root: Path, producer_id: str, run_id: str | None, reason: str, parallel: bool = False) -> None:
    """A run that never started: its record (if one was written) becomes `failed` with the reason in its `.err`, and the lock is released."""
    try:
        if run_id is not None:
            _fail_unstarted(root, run_id, reason)
    finally:
        if not parallel:
            runstore.release_lock(root, producer_id, run_id)
            if run_id is None:
                runstore.release_lock(root, producer_id)


def _fail_unstarted(root: Path, run_id: str, reason: str) -> None:
    rec = runstore.read_run(root, run_id)
    if rec is None:
        runstore.record_path(root, run_id).unlink(missing_ok=True)  # only the claim existed
    elif rec.state in ACTIVE:
        err = runstore.runs_dir(root) / f"{run_id}.err"
        err.write_text(f"acadus-exp: the run did not start: {reason}\n", encoding="utf-8")
        rec.stderr_file = err.name
        rec.transition("failed")
        runstore.save_run(root, rec)
    runstore.delete_job(root, run_id)


# Tracking and finalizing -------------------------------------------------------------------

def _backend_for(job: dict, reg, root: Path) -> Backend:
    backend = build_backend(reg, Target.from_dict(job["target"]), root)
    if job.get("code_dir"):
        backend.code_dir = backend.env.code_dir = job["code_dir"]
    return backend


def reconcile(root: Path, run_id: str, reg, warnings: list[str] | None = None) -> runformat.RunRecord | None:
    """Brings the record of `run_id` up to date with its job and returns it (None when there is no record).

    A run whose job ended is finalized here, and `warnings` (when given) collects what finalizing noticed.
    A run with no job file is returned as it is."""
    root = Path(root)
    rec = runstore.read_run(root, run_id)
    if rec is None or rec.state in TERMINAL:
        return rec
    job = runstore.load_job(root, run_id)
    if job is None:
        return rec
    with runstore.finalize_lock(root, run_id):
        rec = runstore.read_run(root, run_id)
        job = runstore.load_job(root, run_id)
        if rec is None or rec.state in TERMINAL or job is None:
            return rec
        if not job.get("handle"):
            if runstore.pid_alive(job.get("owner_pid")):
                return rec  # still being submitted by a live process
            _fail_unstarted(root, run_id, "the process that started it ended before the job was submitted")
            runstore.release_lock(root, job["producer_id"], run_id)
            return runstore.read_run(root, run_id)
        backend = _backend_for(job, reg, root)
        handle = JobHandle.from_dict(job["handle"])
        st = backend.scheduler.status(handle)
        data = backend.scheduler.read_status(handle.run_dir) if hasattr(backend.scheduler, "read_status") else None
        seen = {"state": st.scheduler_state, "detail": st.detail}
        if st.state in (JobState.QUEUED, JobState.RUNNING) and job.get("last_status") != seen:
            job["last_status"] = seen  # what `status` shows for a run in progress: Slurm's state and a queued job's reason
            runstore.save_job(root, run_id, job)
        if st.state in (JobState.QUEUED, JobState.RUNNING):
            if rec.state == "lost":
                return rec
            if st.state is JobState.RUNNING and rec.state == "queued":
                rec.transition("running", at=(data or {}).get("started_at"))
                runstore.save_run(root, rec)
            return rec
        if st.state is JobState.LOST and not job.get("cancel_requested_at"):
            if rec.state != "lost":
                rec.transition("lost")
                runstore.save_run(root, rec)
            runstore.release_lock(root, job["producer_id"], run_id)
            return rec
        final = _finalize(root, rec, job, backend, st, data, warnings)
    from . import tracking  # imported here: tracking reads sweep, which reads this module
    tracking.mirror_finalized(root, final, reg, warnings)  # outside the lock: it may wait for a tracker's server
    return final


def _finalize(root: Path, rec: runformat.RunRecord, job: dict, backend: Backend, st, data: dict | None,
              warnings: list[str] | None = None) -> runformat.RunRecord:
    run_id = rec.run_id
    data = data or {}
    state = st.state.value
    if st.state is JobState.LOST:  # the helper was killed after a cancel request: the request is the outcome
        state = "cancelled"
    if rec.state == "queued" and (data.get("started_at") or state == "finished"):
        rec.transition("running", at=data.get("started_at"))  # a job the scheduler stopped before it started goes from queued to its end state
    changes: dict[str, Any] = {}
    if data.get("exit_code") is not None:
        changes["exit_code"] = data["exit_code"]
    if data.get("duration_ms") is not None and state != "lost":
        changes["duration_ms"] = data["duration_ms"]
    changes["timed_out"] = bool(data.get("timed_out")) or bool(st.timed_out)
    if st.scheduler_state:
        changes["scheduler_state"] = st.scheduler_state
    if st.exit_code is not None and data.get("exit_code") is None and state != "finished":
        changes["exit_code"] = st.exit_code
    for key in ("stdout_hash", "stderr_hash"):
        if data.get(key):
            changes[key] = data[key]
    if state == "failed" and changes.get("exit_code") in (None, 0) and not changes["timed_out"]:
        changes.pop("exit_code", None)
    if state == "cancelled":
        changes["timed_out"] = False
    problems: list[str] = []
    unfetched: set[str] = set()
    runs = runstore.runs_dir(root)
    remote_code = bool(job.get("remote_code"))
    # Logs: copied next to the record, left out when empty.
    for stream, attr, suffix in (("stdout", "stdout_file", "out"), ("stderr", "stderr_file", "err")):
        target_file = runs / f"{run_id}.{suffix}"
        remote_log = posixpath.join(job["run_dir"], f"{stream}.log")
        try:
            backend.host.get(remote_log, target_file)
        except HostError:
            if remote_code and backend.host.exists(remote_log):
                raise  # the host answered badly; finalize again later
            continue
        except Exception:
            continue
        expected = data.get(f"{stream}_hash")
        if remote_code and expected and fingerprint.hash_file(target_file) != expected:
            problems.append(f"the fetched {stream}.log has another hash than the one the helper wrote ({expected})")
        if target_file.stat().st_size == 0:
            target_file.unlink()
        else:
            setattr(rec, attr, target_file.name)
    if remote_code:
        problems += _fetch_artifacts(root, rec, job, backend, data, unfetched)
    if problems and state == "finished":
        state = "failed"
        changes.pop("exit_code", None)
    rec.transition(state, at=data.get("ended_at"), **changes)
    cleanup = getattr(backend.env, "cleanup", None)
    if cleanup is not None:  # a container whose `run` process was killed may still be running
        try:
            cleanup(job["run_dir"])
        except Exception:
            pass
    if problems:
        err = runs / f"{run_id}.err"
        with open(err, "a", encoding="utf-8") as f:
            f.write("".join(f"acadus-exp: the run could not be finalized: {p}\n" for p in problems))
        rec.stderr_file = err.name

    noticed = _fingerprint_into(root, rec, job, data, backend, unfetched)
    if warnings is not None:
        warnings.extend(noticed)
    rec.produced_at = runformat.iso()
    runstore.save_run(root, rec)
    runstore.delete_job(root, run_id)
    runstore.release_lock(root, job["producer_id"], run_id)
    (runstore.acadus_dir(root) / "jobs" / f".{run_id}.final").unlink(missing_ok=True)
    return rec


def _fetch_artifacts(root: Path, rec: runformat.RunRecord, job: dict, backend: Backend, data: dict, unfetched: set[str]) -> list[str]:
    """Copies the declared artifacts that the job wrote from the host into the project, at their declared paths.
    Only those files come back. Each one is hashed after the copy and has to equal the helper's hash; a file that
    does not is not placed, and the reason is returned. A failing connection raises, so finalizing is tried again."""
    problems: list[str] = []
    reported = data.get("file_hashes") or {}
    for art in rec.artifacts:
        want = reported.get(art.id)
        if not want:
            continue
        rel = posixpath.normpath(art.path)
        if posixpath.isabs(rel) or rel == ".." or rel.startswith("../"):
            unfetched.add(art.id)
            problems.append(f"artifact '{art.id}': the path {art.path} is outside the project, so it was not fetched")
            continue
        remote = posixpath.join(job["code_dir"], rel)
        if not backend.host.exists(remote):
            unfetched.add(art.id)
            continue
        destination = Path(root) / rel
        destination.parent.mkdir(parents=True, exist_ok=True)
        tmp = Path(tempfile.mkdtemp(prefix=".acadus-fetch-", dir=destination.parent))
        try:
            backend.host.get(remote, tmp / "file")
            got = fingerprint.hash_file(tmp / "file")
            if got != want:
                unfetched.add(art.id)
                problems.append(f"artifact '{art.id}': the fetched {art.path} has hash {got}, the helper reported {want}")
                continue
            os.replace(tmp / "file", destination)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return problems


def _under(path: str, keys) -> bool:
    return any(path == k or path.startswith(k + "/") for k in keys)


def _inputs_hash_remote(root: Path, rec: runformat.RunRecord, job: dict, backend: Backend, decl) -> str:
    """The inputs hash of a run whose files are on the host: the helper hashes them there, with the same rules."""
    data_keys = list(Target.from_dict(job["target"]).data)
    candidates = list(decl.inputs) + [a for a in decl.args if not a.startswith("-")]
    extra = [p for p in candidates if not fingerprint.is_glob(p) and _under(posixpath.normpath(p), data_keys)]
    paths = fingerprint.input_paths(root, decl, extra)
    helper = posixpath.join(job["run_dir"], "acadus_helper.py")
    hashes = codeship.remote_hashes(backend.host, job["code_dir"], helper, _helper_python(backend), paths)
    return fingerprint.inputs_hash(root, decl, rec.environment_identity, rec.params or None, rec.seed, hashes=hashes, extra_paths=extra)


def _fingerprint_into(root: Path, rec: runformat.RunRecord, job: dict, data: dict, backend: Backend | None = None,
                      unfetched: set[str] = frozenset()) -> list[str]:
    """Sets `outputs_hash` and `inputs_hash` of an ended run. A local run's files are those of its code directory. A run
    that was shipped has its outputs in the project by now and its inputs on the host, where the helper hashes them."""
    warnings: list[str] = []
    if rec.state == "lost":
        return warnings
    remote_code = bool(job.get("remote_code"))
    code_dir = Path(job["code_dir"])
    out_dir = Path(root) if remote_code else code_dir
    started_ms = data.get("started_at_ms") or job.get("started_ms")
    helper_hashes = data.get("file_hashes") or {}
    outputs: dict[str, str] = {}
    for art in rec.artifacts:
        reported = helper_hashes.get(art.id)
        if not reported or art.id in unfetched:
            continue
        full = out_dir / art.path
        try:
            actual = fingerprint.hash_file(full)
        except OSError:
            warnings.append(f"artifact '{art.id}': {art.path} is gone, so it has no hash")
            continue
        if actual != reported:
            warnings.append(f"artifact '{art.id}': {art.path} changed after the run ended, so it has no hash")
            continue
        value = fingerprint.output_hash(out_dir, art) if (art.kind == "value" and art.selector is not None) else reported
        if value:
            outputs[art.id] = value
    rec.outputs_hash = outputs
    if started_ms is None:
        return warnings
    if rec.state in TERMINAL:
        decl = fingerprint.ProducerDecl.from_dict({**job["producer_decl"], "artifacts": []})
        try:
            if remote_code and backend is not None:
                rec.inputs_hash = _inputs_hash_remote(root, rec, job, backend, decl)
            else:
                rec.inputs_hash = fingerprint.inputs_hash(code_dir, decl, rec.environment_identity, rec.params or None, rec.seed)
        except fingerprint.FingerprintError as e:
            warnings.append(f"no inputs hash: {e}")
    return warnings


# Waiting and cancelling --------------------------------------------------------------------

def _scheduler_kind(rec: runformat.RunRecord) -> str:
    return ((rec.target or {}).get("scheduler") or {}).get("kind") or "direct"


RECONNECT_PATIENCE = 600.0  # seconds a waiting `run` keeps trying to reach a host whose connection dropped


def wait_run(root: Path, run_id: str, reg, *, sleep: Callable[[float], None] = time.sleep,
             patience: float = RECONNECT_PATIENCE, clock: Callable[[], float] = time.monotonic) -> runformat.RunRecord:
    """Polls until the run is no longer queued or running, and returns its final record.

    A connection to the host that drops while the job runs is retried (with growing pauses) for `patience` seconds; the
    job itself is not affected. After that the failure is raised, and `status` picks the run up later."""
    delay = 0.1
    down_since: float | None = None
    while True:
        try:
            rec = reconcile(root, run_id, reg)
            down_since = None
        except (HostError, JobError, ExpError) as e:
            if not is_connection_problem(e):
                raise
            now = clock()
            down_since = now if down_since is None else down_since
            if now - down_since > patience:
                raise ExpError(f"lost the connection to the host while run {run_id} was in progress and could not restore it within {patience:g} s ({e}); "
                               f"the job keeps running there, and `acadus-exp status {run_id}` finalizes it later", code=getattr(e, "code", None) or "host-unreachable") from e
            sleep(min(30.0, 2.0 * max(1.0, now - down_since) ** 0.5))
            continue
        if rec is None:
            raise ExpError(f"run '{run_id}' has no record", code="run-not-found")
        if rec.state not in ACTIVE:
            return rec
        sleep(delay)
        delay = min(delay * 1.5, 3.0 if _scheduler_kind(rec) == "slurm" else 0.5)


def is_connection_problem(e: BaseException) -> bool:
    """True when `e` says the host could not be reached (the job is unaffected), as opposed to a fault of the run itself."""
    if isinstance(e, HostError):
        return True
    if isinstance(e, JobError):
        return isinstance(e.__cause__, HostError)
    return isinstance(e, ExpError) and (e.extra.get("code") in ("host-unreachable", "auth-failed", "host-key") if hasattr(e, "extra") else False)


@dataclass
class CancelResult:
    record: runformat.RunRecord
    requested: bool  # a stop request was sent now
    message: str


def cancel_run(root: Path, run_id: str, reg, *, sleep: Callable[[float], None] = time.sleep, patience: float = 5.0,
               hurry: Callable[[], bool] = lambda: False) -> CancelResult:
    """Asks the job to stop, waits for the grace period (then kills what is left), and finalizes the record.

    Cancelling a run that has ended does nothing and says so. `hurry()` returning True skips the
    wait for the grace period (a second Ctrl-C)."""
    root = Path(root)
    rec = reconcile(root, run_id, reg)
    if rec is None:
        raise ExpError(f"No run '{run_id}' in .acadus/runs; `acadus-exp runs` lists the ones that exist.", code="run-not-found")
    if rec.state in TERMINAL:
        return CancelResult(rec, False, f"run {run_id} already ended as {rec.state}; nothing to cancel")
    if rec.state == "lost":
        return CancelResult(rec, False, f"run {run_id} is lost (its job is gone); there is nothing to stop")
    job = runstore.load_job(root, run_id)
    if job is None or not job.get("handle"):
        raise ExpError(f"run {run_id} has no job to cancel (it is still starting, or its job file is gone)", code="no-job")
    backend = _backend_for(job, reg, root)
    handle = JobHandle.from_dict(job["handle"])
    st = backend.scheduler.status(handle)
    if st.state.terminal:
        rec = reconcile(root, run_id, reg) or rec
        return CancelResult(rec, False, f"run {run_id} ended as {rec.state} before the request; nothing to cancel")
    job["cancel_requested_at"] = job.get("cancel_requested_at") or runformat.iso()
    runstore.save_job(root, run_id, job)
    backend.scheduler.cancel(handle)
    grace = float(handle.data.get("grace") or 10)
    deadline = time.monotonic() + grace + patience
    delay = 0.05
    while time.monotonic() < deadline and not hurry():
        if backend.scheduler.status(handle).state.terminal:
            break
        sleep(delay)
        delay = min(delay * 1.5, 0.3)
    else:
        if not backend.scheduler.status(handle).state.terminal and hasattr(backend.scheduler, "escalate"):
            backend.scheduler.escalate(handle)
            sleep(0.5)
    rec = reconcile(root, run_id, reg) or rec
    return CancelResult(rec, True, f"run {run_id} is {rec.state}")


# Logs --------------------------------------------------------------------------------------

def read_log(root: Path, rec: runformat.RunRecord, reg, stream: str, offset: int = 0, limit: int | None = None) -> tuple[bytes, int]:
    """Bytes of a run's log from `offset` and the next offset. A live run reads through its scheduler, an ended one from the
    copy in `.acadus/runs/`."""
    root = Path(root)
    job = runstore.load_job(root, rec.run_id) if rec.state not in TERMINAL else None
    if job is not None and job.get("handle"):
        backend = _backend_for(job, reg, root)
        chunk = backend.scheduler.logs(JobHandle.from_dict(job["handle"]), stream=stream, offset=offset, limit=limit)
        return chunk.data, chunk.next_offset
    name = rec.stdout_file if stream == "stdout" else rec.stderr_file
    if not name:
        return b"", offset
    path = runstore.runs_dir(root) / name
    try:
        with open(path, "rb") as f:
            f.seek(offset)
            data = f.read() if limit is None else f.read(limit)
    except FileNotFoundError:
        return b"", offset
    return data, offset + len(data)
