"""`targets check`: what is wrong with a target on this machine, as a list of named checks.

Every check is `{"check": NAME, "status": "ok" | "warning" | "failed", "message": TEXT}`. A target that
cannot be resolved reports its configuration problems and stops there. The checks of a local target
are: the static problems of the configuration (`config`), whether the host, scheduler, and
environment kinds are built (`host`, `scheduler`, `environment`), the code mode (`code`), whether the
run directory can be written (`workdir`), `git` on `PATH`, and what the environment itself checks
(an interpreter and its version, `uv` and the lock, a virtual environment).
"""
from __future__ import annotations

import os
import shutil
import tempfile
from pathlib import Path

from .compute import Target, TargetEntry
from .errors import ExpError
from .problems import Problem
from .runs import build_backend


def _check(name: str, status: str, message: str) -> dict:
    return {"check": name, "status": status, "message": message}


def _problem_checks(problems: list[Problem]) -> list[dict]:
    return [_check("config", "failed" if p.is_error else "warning", p.message + (f" ({p.field})" if p.field else "")) for p in problems]


def _writable_dir(path: Path) -> str | None:
    """None when `path` (or the nearest folder above it that exists) accepts a new file, else the reason."""
    probe = path
    while not probe.exists():
        if probe.parent == probe:
            return f"{path} cannot be created"
        probe = probe.parent
    if not probe.is_dir():
        return f"{probe} is not a folder"
    try:
        with tempfile.NamedTemporaryFile(dir=probe):
            pass
    except OSError as e:
        return f"{probe} is not writable ({e.strerror})"
    return None


def check_target(root: Path, entry: TargetEntry, reg) -> list[dict]:
    out = _problem_checks(entry.problems)
    if entry.target is None:
        return out
    target: Target = entry.target
    for axis, kind in (("host", target.host.kind), ("scheduler", target.scheduler.kind), ("environment", target.env.kind)):
        name = "environment-kind" if axis == "environment" else axis
        try:
            reg.get(axis, kind)
            out.append(_check(name, "ok", f"{axis} '{kind}' is built"))
        except KeyError:
            out.append(_check(name, "failed", f"{axis} '{kind}' is not available in this version (built: {', '.join(reg.kinds(axis)) or 'none'})"))
    if target.code != "shared":
        out.append(_check("code", "failed", f"code: {target.code} is not built yet; use code: shared"))
    else:
        out.append(_check("code", "ok", "code: shared, the project folder is the working directory"))
    if target.host.kind != "local":
        return out
    workdir = Path(os.path.expanduser(target.workdir)) / root.name if target.workdir else root / ".acadus" / "work"
    problem = _writable_dir(workdir)
    out.append(_check("workdir", "failed", problem) if problem else _check("workdir", "ok", f"runs are written under {workdir}"))
    problem = _writable_dir(root / ".acadus" / "runs")
    out.append(_check("records", "failed", problem) if problem else _check("records", "ok", f"records are written to {root / '.acadus' / 'runs'}"))
    git = shutil.which("git")
    out.append(_check("git", "ok", f"git at {git}") if git else _check("git", "warning", "git is not on PATH; runs record in_git: false and no commit"))
    if not any(c["status"] == "failed" and c["check"] in ("host", "scheduler", "environment-kind", "code") for c in out):
        try:
            backend = build_backend(reg, target, root)
        except ExpError as e:
            out.append(_check("environment", "failed", str(e)))
            return out
        checker = getattr(backend.env, "check", None)
        if checker is not None:
            out.extend(checker())
    return out
