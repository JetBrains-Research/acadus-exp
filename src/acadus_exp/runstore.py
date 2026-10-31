"""Files of the run pipeline under `.acadus/`: records, job files, and per-producer locks.

| Path | Holds | In git |
|---|---|---|
| `.acadus/runs/<run id>.json`, `.out`, `.err` | the run record and the copied logs | no (the plugin's rule) |
| `.acadus/jobs/<run id>.json` | the job file: the scheduler's handle and what finalizing needs, while the run is in flight | no |
| `.acadus/jobs/<producer id>.lock` | the lock of a producer: the run that holds it and the process that took it | no |
| `.acadus/work/<run id>/` | the run directory of a local target without a `workdir` | no |

`jobs/` and `work/` are created with a `.gitignore` that holds `*`, so they stay out of git whatever
the project's own ignore rules say.
"""
from __future__ import annotations

import contextlib
import json
import os
import time
from collections.abc import Iterator
from pathlib import Path

from . import runformat

try:  # POSIX only; without it finalizing is not serialized between processes
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore[assignment]


def acadus_dir(root: Path) -> Path:
    return Path(root) / ".acadus"


def runs_dir(root: Path) -> Path:
    return acadus_dir(root) / "runs"


def private_dir(path: Path) -> Path:
    """Creates `path` with a `.gitignore` of `*` when it does not have one."""
    path.mkdir(parents=True, exist_ok=True)
    marker = path / ".gitignore"
    if not marker.exists():
        try:
            marker.write_text("*\n", encoding="utf-8")
        except OSError:
            pass
    return path


def jobs_dir(root: Path) -> Path:
    return private_dir(acadus_dir(root) / "jobs")


def work_dir(root: Path) -> Path:
    return private_dir(acadus_dir(root) / "work")


# Records -----------------------------------------------------------------------------------

def record_path(root: Path, run_id: str) -> Path:
    return runs_dir(root) / f"{run_id}.json"


def read_run(root: Path, run_id: str) -> runformat.RunRecord | None:
    """The record of `run_id`, or None when there is no such file or it is only a claim (empty)."""
    path = record_path(root, run_id)
    try:
        if path.stat().st_size == 0:
            return None
    except FileNotFoundError:
        return None
    return runformat.read_record(path)


def save_run(root: Path, record: runformat.RunRecord) -> None:
    runformat.write_record(record_path(root, record.run_id), record)


def all_records(root: Path) -> tuple[list[runformat.RunRecord], int]:
    """Every readable record in `.acadus/runs/` (version 1 and 2) and the number skipped."""
    out: list[runformat.RunRecord] = []
    skipped = 0
    directory = runs_dir(root)
    if not directory.is_dir():
        return out, 0
    for path in sorted(directory.glob("*.json")):
        try:
            if path.stat().st_size == 0:
                continue  # a claim on a run id, not a record yet
            out.append(runformat.read_record(path))
        except (runformat.RecordError, OSError):
            skipped += 1
    return out, skipped


# Job files ---------------------------------------------------------------------------------

def job_path(root: Path, run_id: str) -> Path:
    return acadus_dir(root) / "jobs" / f"{run_id}.json"


def load_job(root: Path, run_id: str) -> dict | None:
    try:
        return json.loads(job_path(root, run_id).read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        return None


def save_job(root: Path, run_id: str, data: dict) -> None:
    jobs_dir(root)
    runformat.atomic_write(job_path(root, run_id), json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def delete_job(root: Path, run_id: str) -> None:
    job_path(root, run_id).unlink(missing_ok=True)


def job_run_ids(root: Path) -> list[str]:
    directory = acadus_dir(root) / "jobs"
    return sorted(p.stem for p in directory.glob("*.json")) if directory.is_dir() else []


@contextlib.contextmanager
def finalize_lock(root: Path, run_id: str) -> Iterator[None]:
    """Serializes the finalizing of one run between processes (two `status` calls at once)."""
    if fcntl is None:  # pragma: no cover
        yield
        return
    path = jobs_dir(root) / f".{run_id}.final"
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


# Producer locks ----------------------------------------------------------------------------

def lock_path(root: Path, producer_id: str) -> Path:
    return acadus_dir(root) / "jobs" / f"{producer_id}.lock"


def pid_alive(pid: int | None) -> bool:
    if not pid or pid < 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def try_lock(root: Path, producer_id: str) -> bool:
    """Takes the producer's lock for this process; False when it exists."""
    jobs_dir(root)
    try:
        fd = os.open(lock_path(root, producer_id), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump({"run_id": None, "pid": os.getpid(), "at": runformat.iso()}, f)
    return True


def read_lock(root: Path, producer_id: str) -> dict | None:
    """The lock's content, `{}` when the file exists but is empty or unreadable, None when there is no lock."""
    path = lock_path(root, producer_id)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if not data:
        with contextlib.suppress(OSError):
            data["_age"] = time.time() - path.stat().st_mtime
    return data


def set_lock_run(root: Path, producer_id: str, run_id: str) -> None:
    runformat.atomic_write(lock_path(root, producer_id), json.dumps({"run_id": run_id, "pid": os.getpid(), "at": runformat.iso()}))


def release_lock(root: Path, producer_id: str, run_id: str | None = None) -> None:
    """Removes the lock if it belongs to `run_id` (or, with no run id, to this process)."""
    info = read_lock(root, producer_id)
    if info is None:
        return
    mine = info.get("run_id") == run_id if run_id is not None else info.get("pid") == os.getpid()
    if mine:
        lock_path(root, producer_id).unlink(missing_ok=True)


def remove_lock(root: Path, producer_id: str) -> None:
    lock_path(root, producer_id).unlink(missing_ok=True)
