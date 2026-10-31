"""Declare a script's artifacts and record the run.

A script wraps its entry point in `run_context` and calls `figure` and `value` for what it
writes. When the entry point returns or raises, one run record goes to
`<project>/.acadus/runs/`. Outside a `run_context` the declarations do nothing.
"""
from __future__ import annotations

import functools
import hashlib
import inspect
import json
import os
import subprocess
import sys
import threading
from datetime import datetime, timezone

from .project import PROJECT_ROOT_ENV, find_root

_active_context = threading.local()


class _RunContext:
    def __init__(self, producer_id, script, inputs):
        self.producer_id = producer_id
        self.script = script
        self.inputs = list(inputs) if inputs else []
        self.artifacts = []
        self.exit_code = 0

    def add_artifact(self, artifact):
        self.artifacts.append(artifact)


def _exit_code_of(exc: SystemExit) -> int:
    """The process exit code a SystemExit stands for: None is 0, an int is itself, anything else is 1."""
    code = exc.code
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    return 1


def run_context(producer_id, inputs=None):
    """Decorator that establishes a run context for artifact declarations.

    The context belongs to the calling thread. A decorated function called from another
    decorated function writes its own record, and the outer context is active again when the
    inner one ends.
    """
    def decorator(func):
        @functools.wraps(func)
        def wrapper(*args, **kwargs):
            script_path = inspect.getfile(func)
            try:
                script_path = os.path.relpath(script_path, _project_root()).replace(os.sep, "/")
            except ValueError:
                pass

            ctx = _RunContext(producer_id, script_path, inputs)
            previous = getattr(_active_context, "current", None)
            _active_context.current = ctx
            try:
                result = func(*args, **kwargs)
                ctx.exit_code = 0
                return result
            except SystemExit as e:
                ctx.exit_code = _exit_code_of(e)
                raise
            except BaseException:
                ctx.exit_code = 1
                raise
            finally:
                try:
                    _write_run_record(ctx)
                finally:
                    _active_context.current = previous
        return wrapper
    return decorator


def figure(id, path):
    """Register a figure artifact on the active run context."""
    ctx = getattr(_active_context, "current", None)
    if ctx is None:
        return
    ctx.add_artifact({
        "id": id,
        "kind": "figure",
        "path": path,
    })


def value(id, path, selector=None, format=None):
    """Register a value artifact on the active run context."""
    ctx = getattr(_active_context, "current", None)
    if ctx is None:
        return
    artifact = {
        "id": id,
        "kind": "value",
        "path": path,
    }
    if selector is not None:
        artifact["selector"] = selector
    if format is not None:
        artifact["format"] = format
    ctx.add_artifact(artifact)


def _get_env_signature():
    sig = {
        "python_version": sys.version.split()[0],
        "interpreter_path": sys.executable,
    }
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pip", "freeze"],
            capture_output=True, text=True, timeout=10
        )
        if result.returncode == 0:
            sig["deps_hash"] = "sha256:" + hashlib.sha256(
                result.stdout.encode()
            ).hexdigest()[:16]
    except Exception:
        pass
    return sig


def _project_root():
    """The directory holding the project's .acadus/ folder.

    ACADUS_PROJECT_ROOT is set when the IDE runs the script. Otherwise the nearest ancestor of
    the working directory that has an .acadus/ folder, so a run from a subdirectory still
    records into the project, falling back to the working directory itself.
    """
    root = os.environ.get(PROJECT_ROOT_ENV)
    if root:
        return root
    cwd = os.getcwd()
    found = find_root(cwd)
    return str(found) if found else cwd


def _write_run_record(ctx):
    if os.environ.get("ACADUS_RUN_ID"):
        return  # `acadus-exp run` started this script and writes the run's record itself
    runs_dir = os.path.join(_project_root(), ".acadus", "runs")
    os.makedirs(runs_dir, exist_ok=True)
    now = datetime.now(timezone.utc)
    ts = now.strftime("%Y-%m-%dT%H:%M:%S")
    record = {
        "producer_id": ctx.producer_id,
        "script": ctx.script,
        "inputs": ctx.inputs,
        "artifacts": ctx.artifacts,
        "exit_code": ctx.exit_code,
        "env_signature": _get_env_signature(),
        "timestamp": ts,
    }
    # No colons (invalid in Windows file names) and millisecond resolution plus a counter, so
    # two runs in the same second don't overwrite each other's record.
    stem = f"{ctx.producer_id}-{now.strftime('%Y-%m-%dT%H-%M-%S')}-{now.microsecond // 1000:03d}"
    path = os.path.join(runs_dir, f"{stem}.json")
    n = 2
    while os.path.exists(path):
        path = os.path.join(runs_dir, f"{stem}-{n}.json")
        n += 1
    with open(path, "w") as f:
        json.dump(record, f, indent=2)
