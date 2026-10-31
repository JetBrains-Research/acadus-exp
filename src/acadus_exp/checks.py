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
import posixpath
import shutil
import subprocess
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


def _scheduler_checks(backend) -> list[dict]:
    """What the scheduler checks about itself (`slurm`: the commands, the partition, the account, the time limit, the GPUs)."""
    from .interfaces import AcadusExpPluginError
    checker = getattr(backend.scheduler, "check", None)
    if checker is None:
        return []
    try:
        return list(checker())
    except AcadusExpPluginError as e:
        return [_check("scheduler", "failed", str(e))]


def _check_remote(root: Path, target: Target, reg, so_far: list[dict]) -> list[dict]:
    """The checks against a remote host: connection, helper interpreter, rsync, git, work directory, data, environment."""
    from . import codeship
    from .interfaces import HostError, JobError
    from .runs import prepare_host
    out: list[dict] = []
    if any(c["status"] == "failed" and c["check"] in ("host", "scheduler", "environment-kind") for c in so_far):
        return out
    try:
        backend = build_backend(reg, target, root)
        host = backend.host
        res = host.run(["hostname"], timeout=60)
    except (ExpError, HostError) as e:
        code = getattr(e, "code", None) or getattr(e, "extra", {}).get("code")
        return [_check("connection", "failed", f"{e}" + (f" [{code}]" if code else ""))]
    out.append(_check("connection", "ok", f"connected to '{target.host.ssh}' (host name {res.stdout.strip() or 'unknown'})"))
    try:
        workdir = prepare_host(backend, root)
    except ExpError as e:
        return out + [_check("workdir", "failed", str(e))]
    getter = getattr(backend.scheduler, "helper_python_exe", None)
    if getter is not None:
        try:
            python = getter()
            v = host.run([python, "-c", "import platform;print(platform.python_version())"], timeout=60).stdout.strip()
            out.append(_check("helper-python", "ok", f"'{python}' is Python {v}; the helper needs 3.8 or later"))
        except (JobError, HostError) as e:
            out.append(_check("helper-python", "failed", str(e)))
    local_rsync = shutil.which("rsync") is not None
    remote_rsync = host.run(["sh", "-c", "command -v rsync"], timeout=60).returncode == 0
    if local_rsync and remote_rsync:
        out.append(_check("rsync", "ok", "rsync is installed here and on the host"))
    else:
        where = " and ".join(w for w, ok in (("this machine", local_rsync), ("the host", remote_rsync)) if not ok)
        out.append(_check("rsync", "warning", f"rsync is missing on {where}; files are copied with scp, which cannot link unchanged files between runs"))
    git = host.run(["sh", "-c", "command -v git"], timeout=60).returncode == 0
    if git:
        out.append(_check("git", "ok", "git is installed on the host"))
    elif target.code == "clone":
        out.append(_check("git", "failed", "git is not installed on the host, which code: clone needs"))
    else:
        out.append(_check("git", "warning", "git is not installed on the host; uncommitted changes are shipped as files instead of a patch"))
    if workdir is not None:
        probe = host.run(["sh", "-c", 'mkdir -p -- "$1" && t=$(mktemp "$1/.acadus-check.XXXXXX") && rm -f -- "$t"', "sh", workdir], timeout=60)
        if probe.returncode == 0:
            out.append(_check("workdir", "ok", f"runs are written under {workdir}/{root.name}"))
        else:
            out.append(_check("workdir", "failed", f"{workdir} is not writable on the host: {(probe.stderr or '').strip()[-200:]}"))
    if target.code == "clone":
        url = subprocess.run(["git", "remote", "get-url", "origin"], cwd=root, capture_output=True, text=True).stdout.strip()
        if not url:
            out.append(_check("clone", "failed", "the project has no remote named 'origin' to clone on the host"))
        else:
            res = host.run(["sh", "-c", 'git ls-remote --exit-code "$ACADUS_CLONE_URL" HEAD >/dev/null'], env={"ACADUS_CLONE_URL": url, "GIT_TERMINAL_PROMPT": "0"}, timeout=120)
            out.append(_check("clone", "ok", "the host can reach origin") if res.returncode == 0
                       else _check("clone", "failed", "the host cannot read origin (it needs access to the remote)"))
    for rel, hostpath in target.data.items():
        out.append(_check(f"data:{rel}", "ok", f"{hostpath} exists on the host") if host.exists(hostpath)
                   else _check(f"data:{rel}", "warning", f"{hostpath} does not exist on the host"))
    if workdir is not None and target.code in ("sync", "clone"):
        previous = codeship.previous_code(host, posixpath.join(workdir, root.name), "")
        if previous:
            backend.code_dir = backend.env.code_dir = posixpath.join(workdir, root.name, previous, "code")
        else:
            backend.code_dir = backend.env.code_dir = workdir
            out.append(_check("code-dir", "warning", "no earlier run to look at, so settings relative to the code directory (a venv path, a uv project) are checked against the work directory"))
    out.extend(_scheduler_checks(backend))
    checker = getattr(backend.env, "check", None)
    if checker is not None:
        try:
            out.extend(checker())
        except HostError as e:
            out.append(_check("environment", "failed", str(e)))
    return out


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
    remote = target.host.kind != "local"
    if target.code == "shared":
        out.append(_check("code", "ok", "code: shared, the project folder is the working directory" if not remote else "code: shared, the host sees the project at its shared path"))
    elif remote:
        out.append(_check("code", "ok", f"code: {target.code}, each run gets its own copy of the code under the work directory"))
    else:
        out.append(_check("code", "failed", f"code: {target.code} needs a remote host; a local target uses code: shared"))
    if remote:
        return out + _check_remote(root, target, reg, out)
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
        out.extend(_scheduler_checks(backend))
        checker = getattr(backend.env, "check", None)
        if checker is not None:
            out.extend(checker())
    return out
