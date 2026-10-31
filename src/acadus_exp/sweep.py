"""Running an experiment: the plan, its state file, the driver loop, status, and cancel.

`prepare` expands an experiment into planned runs and resolves its target. `build_items` carries over
the runs that an earlier invocation finished at the same commit. `execute` is the driver: it starts runs
through `runs.start_run` within the concurrency and budget limits and follows them until the plan is
done or a limit stops it. The state lives in `.acadus/experiments/<id>.state.json` (git-ignored) and is
the picture that `status`, `compare`, `aggregate`, and `export` read, from any process. See
`docs/experiments.md`.
"""
from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from . import experiment as exp_mod
from . import fingerprint, runformat, runs, runstore
from .compute import ComputeConfig, Target
from .errors import ExpError
from .interfaces import AcadusExpPluginError, JobError
from .manifest import Manifest, Producer

STATE_FORMAT = "acadus-experiment-state/1"
ACTIVE = runs.ACTIVE
START_FAILURE_LIMIT = 3
DETACH_WAIT_SECONDS = 20.0
IGNORED = ("*.state.json", "*.state.json.*", "*.lock", "*.cancel", "*.log")


# Paths and files -----------------------------------------------------------------------------

def state_path(root: Path, experiment_id: str) -> Path:
    return exp_mod.experiments_dir(root) / f"{experiment_id}.state.json"


def lock_path(root: Path, experiment_id: str) -> Path:
    return exp_mod.experiments_dir(root) / f"{experiment_id}.lock"


def cancel_path(root: Path, experiment_id: str) -> Path:
    return exp_mod.experiments_dir(root) / f"{experiment_id}.cancel"


def log_path(root: Path, experiment_id: str) -> Path:
    return exp_mod.experiments_dir(root) / f"{experiment_id}.log"


def ensure_ignore(root: Path) -> None:
    """`.acadus/experiments/.gitignore` keeps the state, lock, cancel, and log files out of git."""
    directory = exp_mod.experiments_dir(root)
    directory.mkdir(parents=True, exist_ok=True)
    marker = directory / ".gitignore"
    have = marker.read_text(encoding="utf-8").splitlines() if marker.exists() else []
    missing = [p for p in IGNORED if p not in have]
    if missing:
        with contextlib.suppress(OSError):
            marker.write_text("\n".join([*have, *missing]) + "\n", encoding="utf-8")


def read_state(root: Path, experiment_id: str) -> dict | None:
    try:
        data = json.loads(state_path(root, experiment_id).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("format") == STATE_FORMAT else None


def write_state(root: Path, state: dict) -> None:
    ensure_ignore(root)
    runformat.atomic_write(state_path(root, state["experiment_id"]), json.dumps(state, indent=2, ensure_ascii=False) + "\n")


# The driver's lock ---------------------------------------------------------------------------

def driver_pid(root: Path, experiment_id: str) -> int | None:
    """The process id of the live driver of the experiment, or None."""
    try:
        data = json.loads(lock_path(root, experiment_id).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None
    pid = data.get("pid") if isinstance(data, dict) else None
    return pid if isinstance(pid, int) and runstore.pid_alive(pid) else None


def take_driver(root: Path, experiment_id: str) -> None:
    """Becomes the driver of the experiment. Raises `experiment-busy` when another live process is."""
    ensure_ignore(root)
    path = lock_path(root, experiment_id)
    for _ in range(3):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            pid = driver_pid(root, experiment_id)
            if pid is not None:
                raise ExpError(f"experiment '{experiment_id}' is already running (process {pid}); follow it with `experiment status` or stop it with `experiment cancel`",
                               code="experiment-busy", pid=pid) from None
            path.unlink(missing_ok=True)  # a driver that died
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump({"pid": os.getpid(), "at": runformat.iso()}, f)
        return
    raise ExpError(f"could not take the lock of experiment '{experiment_id}'", code="experiment-busy")


def drop_driver(root: Path, experiment_id: str) -> None:
    try:
        data = json.loads(lock_path(root, experiment_id).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return
    if isinstance(data, dict) and data.get("pid") == os.getpid():
        lock_path(root, experiment_id).unlink(missing_ok=True)


# The plan ------------------------------------------------------------------------------------

def isolated(target: Target) -> bool:
    """True when every run of this target works in its own code directory (`code: sync` or `clone`), so
    runs of one producer can overlap. With `code: shared` all runs share the project folder."""
    return runs.ships_code(target)


@dataclass
class Plan:
    experiment: exp_mod.Experiment
    producer: Producer
    configs: list[exp_mod.Configuration]
    runs: list[exp_mod.PlannedRun]
    target: Target
    target_name: str | None  # as requested (None: the producer's or the default target)
    git: fingerprint.GitState
    parallel: bool
    warnings: list[str]


def current_git(root: Path, producer: Producer) -> fingerprint.GitState:
    """The git state a run of `producer` would record (the same call `runs.start_run` makes)."""
    script = producer.script
    own = ([script] if script else []) + list(producer.inputs) + [a for a in producer.args if not a.startswith("-") and (root / a).exists()]
    base = root / script if script and not os.path.isabs(script) else (Path(script) if script else root)
    return fingerprint.inspect_git(base, own, root)


def prepare(root: Path, experiment_id: str, *, manifest: Manifest, cfg: ComputeConfig, target_name: str | None = None) -> Plan:
    """Reads and checks the experiment and resolves its target. Raises `ExpError` with the problems."""
    if not runformat.NAME.match(experiment_id):
        raise ExpError(f"'{experiment_id}' is not an experiment id", code="invalid-experiment")
    loaded = exp_mod.load_experiment(root, experiment_id, manifest)
    if not loaded.exists:
        known = ", ".join(exp_mod.list_experiment_ids(root)) or "none"
        raise ExpError(f"no experiment '{experiment_id}' (looked for {loaded.path}; experiments: {known})", code="experiment-not-found")
    if not loaded.usable:
        messages = [p.message for p in loaded.errors]
        raise ExpError(f"experiment '{experiment_id}' is invalid: {'; '.join(messages)}", code="invalid-experiment",
                       problems=[p.to_dict() for p in loaded.problems])
    exp = loaded.experiment
    assert exp is not None
    producer = manifest.producer(exp.producer)
    assert producer is not None
    configs = exp_mod.expand(exp, producer)
    planned = exp_mod.planned_runs(exp, configs)
    requested = target_name or exp.target
    target = runs.resolve_target(cfg, producer, requested)
    parallel = exp.concurrency > 1
    if parallel and not isolated(target):
        raise ExpError(
            f"experiment '{exp.id}' has concurrency {exp.concurrency}, but target '{target.name}' uses code: {target.code}, where every run "
            f"works in the same folder and outputs at the declared paths would overwrite each other. Use a target with code: sync or "
            f"clone (each run gets its own code directory), or set concurrency to 1", code="concurrency-needs-isolation",
            concurrency=exp.concurrency, target=target.name)
    git = current_git(root, producer)
    warnings = [p.message for p in loaded.problems if not p.is_error]
    if git.in_git and git.dirty:
        warnings.append("the working tree has changes that no commit holds; runs of an earlier invocation are matched on the commit only")
    if not git.in_git:
        warnings.append("the project is not in a git repository; runs of an earlier invocation always match")
    return Plan(exp, producer, configs, planned, target, requested, git, parallel, warnings)


# Items and state -----------------------------------------------------------------------------

def _new_item(run: exp_mod.PlannedRun) -> dict:
    return {"index": run.index, "configuration": run.config.key, "config_id": run.config.id, "params": dict(run.config.params),
            "seed": run.seed, "run_id": None, "state": "pending", "reused": False, "values": {}}


def value_artifacts(producer: Producer) -> list:
    return [a for a in producer.artifacts if a.kind == "value"]


def capture_values(root: Path, rec: runformat.RunRecord, producer: Producer | None = None) -> dict[str, float]:
    """The numbers of the producer's value artifacts for a finished run, read from the project folder.

    A value counts only when its file still hashes as the record says (`outputs_hash`): the file may
    have been rewritten by a later run. A value that is not a finite number is left out. Without a
    `producer` the value artifacts are those the record declares."""
    out: dict[str, float] = {}
    for art in (value_artifacts(producer) if producer is not None else [a for a in rec.artifacts if a.kind == "value"]):
        expected = rec.outputs_hash.get(art.id)
        full = root / art.path
        if not expected or not full.is_file():
            continue
        fp_art = fingerprint.ArtifactDecl(art.id, art.kind, art.path, art.selector, art.format)
        try:
            if fingerprint.output_hash(root, fp_art) != expected:
                continue
            text = full.read_bytes().decode("utf-8", errors="replace")
        except OSError:
            continue
        raw = fingerprint.extract_value(text, art.selector) if art.selector else text.strip()
        try:
            number = float(raw) if raw is not None else None
        except ValueError:
            number = None
        if number is not None and number == number and number not in (float("inf"), float("-inf")):
            out[art.id] = number
    return out


def build_items(root: Path, plan: Plan, previous: dict | None, rerun: bool) -> list[dict]:
    """One item per planned run. An item reuses the newest finished run of this experiment with the same
    parameters, seed, target, and commit, unless `rerun`. Its values come from the previous state, else from the files."""
    items = [_new_item(r) for r in plan.runs]
    if rerun:
        return items
    records, _ = runstore.all_records(root)
    finished = [r for r in records if r.experiment_id == plan.experiment.id and r.producer_id == plan.producer.id and r.state == "finished"
                and (r.target or {}).get("name") == plan.target.name and r.produced_at_commit == plan.git.commit]
    finished.sort(key=lambda r: (r.timestamp or "", r.run_id), reverse=True)
    known = {i.get("run_id"): i.get("values") or {} for i in (previous or {}).get("items", []) if i.get("run_id")}
    for item, run in zip(items, plan.runs, strict=True):
        for rec in finished:
            if rec.seed == run.seed and (rec.params or {}) == dict(run.config.params):
                item.update(run_id=rec.run_id, state="finished", reused=True,
                            values=known.get(rec.run_id) or capture_values(root, rec, plan.producer))
                break
        else:
            continue
        finished = [r for r in finished if r.run_id != item["run_id"]]
    return items


def new_state(plan: Plan, items: list[dict], *, rerun: bool) -> dict:
    exp = plan.experiment
    return {
        "format": STATE_FORMAT, "experiment_id": exp.id, "producer": exp.producer, "description": exp.description,
        "target": plan.target.name, "tests": [t.to_dict() for t in exp.tests], "commit": plan.git.commit,
        "dirty": plan.git.dirty, "patch_hash": plan.git.patch_hash, "concurrency": exp.concurrency,
        "budget": exp.budget.to_dict(), "seeds": list(exp.seeds) if exp.seeds is not None else None,
        "invocation": {"pid": os.getpid(), "started_at": runformat.iso(), "ended_at": None, "state": "running", "stopped": None,
                       "rerun": rerun, "started_runs": 0, "deadline": None},
        "items": items,
    }


def counts(items: list[dict]) -> dict[str, int]:
    out = {"planned": len(items), "pending": 0, "queued": 0, "running": 0, "finished": 0, "failed": 0, "cancelled": 0, "lost": 0}
    for item in items:
        out[item["state"]] = out.get(item["state"], 0) + 1
    return out


# Following the runs --------------------------------------------------------------------------

def refresh(root: Path, reg, state: dict, producer: Producer | None, *, capture: bool = True, warnings: list[str] | None = None,
            finalize: bool = True) -> bool:
    """Brings each active item up to date with its run record (finalizing runs whose job ended, unless `finalize`
    is False, which only reads the records) and, with `capture`, reads the values of runs that just finished.

    Finalizing places a run's artifacts in the project at their declared paths, where the next run's files replace
    them, so the driver is the one process that finalizes a sweep's runs and reads each run's values right after.
    Returns True when the state changed."""
    changed = False
    for item in state["items"]:
        run_id = item.get("run_id")
        if not run_id or item["state"] not in (*ACTIVE, "lost"):
            continue
        try:
            rec = runs.reconcile(root, run_id, reg, warnings) if finalize else runstore.read_run(root, run_id)
        except (ExpError, JobError, AcadusExpPluginError) as e:
            if warnings is not None:
                warnings.append(f"{run_id}: {e}")
            continue
        if rec is None:
            continue
        if rec.state != item["state"]:
            item["state"] = rec.state
            changed = True
        seen = {"job_id": rec.job_id, "scheduler_state": rec.scheduler_state, "scheduler_detail": None} if runs._scheduler_kind(rec) != "direct" else {}
        if seen and rec.state in ACTIVE:  # a queued or running job: what the scheduler last said (Slurm's state and a pending job's reason)
            live = (runstore.load_job(root, run_id) or {}).get("last_status") or {}
            seen["scheduler_state"], seen["scheduler_detail"] = live.get("state") or seen["scheduler_state"], live.get("detail")
        for key, value in seen.items():
            if value != item.get(key) and (value is not None or key in item):
                item[key] = value
                changed = True
        if capture and producer is not None and rec.state == "finished" and not item.get("values"):
            values = capture_values(root, rec, producer)
            if values:
                item["values"] = values
                changed = True
    return changed


def _active(items: list[dict]) -> list[dict]:
    return [i for i in items if i.get("run_id") and i["state"] in ACTIVE]


def _cancel_active(root: Path, reg, state: dict, warnings: list[str], hurry: Callable[[], bool] = lambda: False) -> None:
    try:
        runs.cancel_arrays(root, [i["run_id"] for i in _active(state["items"])], reg)  # one request per job array, before the runs are finalized one by one
    except (ExpError, JobError, AcadusExpPluginError) as e:
        warnings.append(f"cancelling the job array: {e}")
    for item in _active(state["items"]):
        try:
            result = runs.cancel_run(root, item["run_id"], reg, hurry=hurry)
            item["state"] = result.record.state
        except (ExpError, JobError, AcadusExpPluginError) as e:
            warnings.append(f"{item['run_id']}: {e}")


def submit_one(root: Path, plan: Plan, item: dict, *, reg, manifest: Manifest, cfg: ComputeConfig) -> runs.Started:
    """Starts the run of one item through `runs.start_run`. This is the seam of the driver: `execute` calls
    `submit(root, plan, item, reg=, manifest=, cfg=)` for each item it starts, and a scheduler that submits
    runs in bulk (a job array) supplies its own function, which must return the `runs.Started` of the run it
    started for that item (a record in `queued` or `running` whose `experiment_id` and `tests` are set)."""
    exp = plan.experiment
    return runs.start_run(root, plan.producer.id, reg=reg, manifest=manifest, cfg=cfg, target_name=plan.target_name,
                          overrides=item["params"], seed=item["seed"], wait_lock=False, experiment_id=exp.id,
                          tests=[t.to_dict() for t in exp.tests] or None, parallel=plan.parallel)


def uses_arrays(plan: Plan) -> bool:
    """True when the experiment's runs go to the scheduler as one job array: a `slurm` target and more than one run."""
    return plan.target.scheduler.kind == "slurm" and len(plan.runs) > 1


def submit_array(root: Path, plan: Plan, items: list[dict], *, reg, manifest: Manifest, cfg: ComputeConfig,
                 progress: Callable[[str], None] = lambda m: None) -> tuple[list[tuple[dict, runs.Started]], list[tuple[dict, ExpError]]]:
    """The batch variant of `submit_one`: prepares the run of each item (code shipped, record `queued`) and submits them
    all as one job array (`sbatch --array=...%concurrency`). Returns the items that were submitted with their `Started`, and
    the items that could not be prepared or submitted with the reason. A scheduler without arrays raises `not-available`."""
    exp = plan.experiment
    batch = runs.ArrayBatch()
    prepared: list[tuple[dict, runs.Started]] = []
    failed: list[tuple[dict, ExpError]] = []
    tests = [t.to_dict() for t in exp.tests] or None
    for item in items:
        try:
            res = runs.start_run(root, plan.producer.id, reg=reg, manifest=manifest, cfg=cfg, target_name=plan.target_name, overrides=item["params"],
                                 seed=item["seed"], wait_lock=False, experiment_id=exp.id, tests=tests, parallel=True, batch=batch, progress=progress)
        except ExpError as e:
            failed.append((item, e))
            continue
        prepared.append((item, res))
    if batch.jobs:
        try:
            runs.submit_batch(root, batch, concurrency=exp.concurrency)
        except ExpError as e:
            failed += [(item, e) for item, _ in prepared]
            prepared = []
    return prepared, failed


def execute(root: Path, plan: Plan, state: dict, reg, manifest: Manifest, cfg: ComputeConfig, *,
            progress: Callable[[str], None] = lambda m: None, sleep: Callable[[float], None] | None = None,
            poll: float = 0.2, submit: Callable[..., runs.Started] = submit_one) -> list[str]:
    """The driver loop. Starts the pending items in order, at most `concurrency` at a time and at most
    `budget.max_runs` in this invocation, and follows them. Returns the warnings. Ends with the invocation
    marked in `state` (`stopped` says why when the plan is not done)."""
    exp = plan.experiment
    sleep = sleep or (lambda s: time.sleep(s))
    inv = state["invocation"]
    items = state["items"]
    warnings: list[str] = list(plan.warnings)
    started = 0
    failures = 0
    began = time.time()
    array_tried = False
    if plan.target.scheduler.kind == "slurm":
        poll = max(poll, 2.0)  # every poll is a few ssh calls
    deadline = began + exp.budget.max_hours * 3600 if exp.budget.max_hours else None
    inv["deadline"] = runformat.iso(_dt(deadline)) if deadline else None
    stopped: str | None = None
    last = ""

    def save() -> None:
        nonlocal last
        text = json.dumps(state, sort_keys=True)
        if text != last:
            write_state(root, state)
            last = text

    save()
    try:
        while True:
            refresh(root, reg, state, plan.producer, warnings=warnings)
            save()
            if cancel_path(root, exp.id).exists():
                stopped = "cancelled"
                break
            if deadline is not None and time.time() >= deadline:
                stopped = "budget-hours"
                break
            active = _active(items)
            todo = next((i for i in items if i["state"] == "pending"), None)
            if todo is None and not active:
                break
            if todo is not None and started >= exp.budget.max_runs:
                if not active:
                    stopped = "budget-runs"
                    break
                sleep(poll)
                continue
            if todo is not None and not array_tried and uses_arrays(plan):
                # One sbatch for every pending run; Slurm holds `concurrency` of them at a time (`%N`).
                array_tried = True
                room = exp.budget.max_runs - started
                batch_items = [i for i in items if i["state"] == "pending"][:room]
                progress(f"submitting {len(batch_items)} run(s) as one job array (at most {exp.concurrency} at a time)")
                prepared, failed_items = submit_array(root, plan, batch_items, reg=reg, manifest=manifest, cfg=cfg, progress=progress)
                for item, res in prepared:
                    item.update(run_id=res.record.run_id, state=res.record.state)
                    for w in res.warnings:
                        if w not in warnings:
                            warnings.append(w)
                    progress(f"run {item['index'] + 1}/{len(items)} queued: {res.record.run_id} ({item['configuration']}, seed {item['seed']}, job {res.record.job_id})")
                for item, err in failed_items:
                    item["state"], item["error"] = "failed", str(err)
                    progress(f"run {item['index'] + 1}/{len(items)} did not start: {err}")
                started += len(prepared)
                inv["started_runs"] = started
                if failed_items and not prepared:
                    stopped = "start-failures"
                    save()
                    break
                save()
                continue
            if todo is not None and len(active) < exp.concurrency:
                try:
                    res = submit(root, plan, todo, reg=reg, manifest=manifest, cfg=cfg)
                except ExpError as e:
                    if e.extra.get("code") == "lock-held":
                        sleep(poll)
                        continue
                    todo["state"], todo["error"] = "failed", str(e)
                    failures += 1
                    progress(f"run {todo['index'] + 1}/{len(items)} did not start: {e}")
                    if failures >= START_FAILURE_LIMIT:
                        stopped = "start-failures"
                        break
                    save()
                    continue
                failures = 0
                started += 1
                inv["started_runs"] = started
                todo.update(run_id=res.record.run_id, state=res.record.state)
                for w in res.warnings:
                    if w not in warnings:
                        warnings.append(w)
                progress(f"run {todo['index'] + 1}/{len(items)} started: {res.record.run_id} ({todo['configuration']}, seed {todo['seed']})")
                save()
                continue
            sleep(poll)
    except KeyboardInterrupt:
        stopped = "interrupted"
    if stopped in ("cancelled", "budget-hours", "interrupted", "start-failures") and _active(items):
        progress(f"stopping: cancelling {len(_active(items))} run(s) in progress ({stopped})")
        try:
            _cancel_active(root, reg, state, warnings)
        except KeyboardInterrupt:
            _cancel_active(root, reg, state, warnings, hurry=lambda: True)
    refresh(root, reg, state, plan.producer, warnings=warnings)
    inv.update(ended_at=runformat.iso(), stopped=stopped)
    inv["state"] = "stopped" if stopped else "done"
    cancel_path(root, exp.id).unlink(missing_ok=True)
    save()
    return warnings


def _dt(epoch: float):
    from datetime import datetime, timezone
    return datetime.fromtimestamp(epoch, timezone.utc)


# Views ---------------------------------------------------------------------------------------

def overall_state(state: dict | None, alive: bool) -> str:
    if state is None:
        return "not-started"
    if alive:
        return "running"
    c = counts(state["items"])
    if c["finished"] == c["planned"]:
        return "complete"
    return "incomplete"


def view(root: Path, state: dict, alive_pid: int | None) -> dict:
    """The JSON of `experiment status`: counts, the driver, and each planned run."""
    inv = state.get("invocation") or {}
    out: dict = {
        "experiment_id": state["experiment_id"], "producer": state["producer"], "state": overall_state(state, alive_pid is not None),
        "driver": {"alive": alive_pid is not None, "pid": alive_pid}, "stopped": inv.get("stopped"),
        "target": state.get("target"), "commit": state.get("commit"), "concurrency": state.get("concurrency"),
        "budget": state.get("budget"), "tests": state.get("tests") or [],
        "started_at": inv.get("started_at"), "ended_at": inv.get("ended_at"), "started_runs": inv.get("started_runs", 0),
        "counts": counts(state["items"]),
        "runs": [{k: v for k, v in item.items() if k in ("index", "configuration", "params", "seed", "run_id", "state", "reused", "error", "job_id", "scheduler_state", "scheduler_detail")}
                 for item in state["items"]],
    }
    return out


def observe(root: Path, reg, state: dict, producer: Producer | None, warnings: list[str]) -> int | None:
    """Refreshes a state for reading. The state file is written only when no driver is alive (a live
    driver is the one writer). Returns the live driver's pid."""
    pid = driver_pid(root, state["experiment_id"])
    changed = refresh(root, reg, state, producer, capture=pid is None, warnings=warnings, finalize=pid is None)
    if pid is None:
        inv = state.get("invocation") or {}
        if inv.get("state") == "running":  # the driver died without ending its invocation
            inv.update(state="stopped", ended_at=inv.get("ended_at") or runformat.iso(), stopped=inv.get("stopped") or "driver-lost")
            changed = True
        if changed:
            write_state(root, state)
    return pid


def cancel_experiment(root: Path, experiment_id: str, reg, producer: Producer | None, *, wait: float = 60.0,
                      sleep: Callable[[float], None] = time.sleep) -> tuple[dict, list[str], bool]:
    """Stops an experiment: no new runs start and the runs in progress are cancelled. With a live driver the
    request goes through a marker file and the driver does the work; without one the runs are cancelled here.
    Returns the state, the warnings, and whether anything was in progress or pending."""
    state = read_state(root, experiment_id)
    if state is None:
        raise ExpError(f"experiment '{experiment_id}' has not been run (no state file)", code="experiment-not-run")
    warnings: list[str] = []
    pid = driver_pid(root, experiment_id)
    busy = bool(_active(state["items"])) or any(i["state"] == "pending" for i in state["items"])
    if pid is not None:
        cancel_path(root, experiment_id).write_text(runformat.iso(), encoding="utf-8")
        deadline = time.monotonic() + wait
        while driver_pid(root, experiment_id) is not None and time.monotonic() < deadline:
            sleep(0.1)
        if driver_pid(root, experiment_id) is not None:
            warnings.append(f"the driver (process {pid}) is still stopping; run `experiment status` to follow")
        state = read_state(root, experiment_id) or state
        return state, warnings, busy
    _cancel_active(root, reg, state, warnings)
    refresh(root, reg, state, producer, warnings=warnings)
    inv = state.get("invocation") or {}
    if inv.get("state") != "done":
        inv.update(state="stopped", ended_at=inv.get("ended_at") or runformat.iso(), stopped="cancelled")
    write_state(root, state)
    cancel_path(root, experiment_id).unlink(missing_ok=True)
    return state, warnings, busy


# Detaching -----------------------------------------------------------------------------------

def spawn_driver(root: Path, experiment_id: str, extra: list[str]) -> int:
    """Starts `acadus-exp experiment run` as a detached process (own session, output in
    `.acadus/experiments/<id>.log`) and waits until its state file names it. Returns its process id."""
    ensure_ignore(root)
    log = log_path(root, experiment_id)
    cmd = [sys.executable, "-m", "acadus_exp", "--project", str(root), "-q", "experiment", "run", experiment_id, *extra]
    with open(log, "ab") as out:
        proc = subprocess.Popen(cmd, cwd=root, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, start_new_session=True)
    threading.Thread(target=proc.wait, daemon=True).start()  # reaps the driver when it ends, so it never lingers as a zombie
    deadline = time.monotonic() + DETACH_WAIT_SECONDS
    while time.monotonic() < deadline:
        state = read_state(root, experiment_id)
        if state and (state.get("invocation") or {}).get("pid") == proc.pid:
            return proc.pid
        if proc.poll() is not None:
            try:
                tail = log.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1]
            except (OSError, IndexError):
                tail = ""
            reason = tail
            with contextlib.suppress(ValueError):
                reason = json.loads(tail).get("reason", tail)
            raise ExpError(f"the experiment driver ended at once: {reason or 'no output (see ' + str(log) + ')'}", code="driver-failed")
        time.sleep(0.05)
    raise ExpError(f"the experiment driver did not report within {int(DETACH_WAIT_SECONDS)} s (see {log})", code="driver-timeout")

