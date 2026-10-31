"""Code shipping: how a run's code gets onto a host that does not share the project folder.

`ship_code` is called once per run by the run pipeline, for a target with `code: sync` or `code: clone`.
It works through the `Host` interface only (`run`, `put`), so it runs unchanged over `ssh` and, in tests,
over `local`. See `docs/remote.md`.

Layout. Each run gets its own copy: `<workdir>/<project>/<run id>/code/`. The run's directory also holds
`code.json` (what was shipped, and the marker that the copy is complete), `dirty.patch`, and the job's
own files. A copy per run is the simplest way to keep a finished run reproducible: nothing a later run
does can change it.

`code: sync`.
1. The tree at the run's commit is taken from git, not from the working tree: `git archive HEAD` (of the
   project's folder) is unpacked into a temporary folder. `git archive` was chosen over a file list from
   `git ls-files` because a list names working-tree files, which may have uncommitted edits, while the
   archive holds the committed bytes whatever the working tree looks like and whatever changes while the
   copy runs. Its file times are the commit's time, so rsync's quick check works between runs.
   A project outside git, or in a repository without a commit, is copied from the working tree (the files
   git would not ignore when there is a repository), and the run records that it is not reproducible.
2. A lock directory `<workdir>/<project>/.acadus-sync.lock` is created with `mkdir`, which is atomic, so
   two runs never choose a link source and copy at the same time. A lock older than 15 minutes is stale
   and is taken over.
3. rsync copies the folder into the run's `code/`, with `--link-dest` to the `code/` of the most recent
   earlier run whose copy is complete, so unchanged files are hard links and cost no space or transfer.
   Files are compared by checksum.
4. Data mappings (`data:`) become symbolic links at the mapped project paths.
5. The dirty state is applied (see below), checked against the local files' hashes, and `code.json` is
   written.

The dirty state is what the run used that no commit holds, as in `docs/run-format.md`: changes to tracked
files, and the producer's own untracked or ignored files (script, inputs, arguments naming files). The
changes to tracked files are sent as `git diff --binary HEAD` and applied with `git apply` when the host
has git. Without git on the host, or when `git apply` fails, the changed files themselves are copied. Files
the run uses that are untracked are always copied. Files that the target's `sync.exclude`, the data
mappings, or the default exclusions leave out stay out of the patch too.

`code: clone` runs `git clone` of the project's `origin` on the host, checks out the commit, and applies
the dirty state the same way. The host needs access to the remote and the commit has to be pushed.
"""
from __future__ import annotations

import inspect
import json
import os
import posixpath
import shutil
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from . import fingerprint
from .errors import ExpError
from .hosts.local import _excluded
from .interfaces import HostError, HostPath

DEFAULT_EXCLUDES = (".acadus/", ".git/", "__pycache__/", "*.pyc", ".DS_Store")
LOCK_NAME = ".acadus-sync.lock"
MARKER = "code.json"
STALE_MINUTES = 15
LOCK_WAIT = 300.0
HASH_CHUNK = 100


@dataclass
class ShippedCode:
    code_dir: str
    method: str  # "sync" or "clone"
    commit: str | None = None
    source: str = "head"  # "head" (committed tree), "worktree" (no usable commit)
    dirty: str = "none"  # "none", "git-apply", or "files"
    dirty_files: list[str] = field(default_factory=list)
    linked_from: str | None = None
    warnings: list[str] = field(default_factory=list)

    def describe(self) -> str:
        what = f"{self.method} of commit {self.commit[:10]}" if self.commit and self.source == "head" else f"{self.method} of the working tree"
        if self.dirty == "none":
            return what
        how = "applied with git apply" if self.dirty == "git-apply" else "copied as files"
        return f"{what}, plus {len(self.dirty_files)} uncommitted file{'s' if len(self.dirty_files) != 1 else ''} ({how})"


def _escape_glob(path: str) -> str:
    return "".join("\\" + c if c in "*?[]\\" else c for c in path)


def excludes_for(target_exclude: Sequence[str], data: Mapping[str, str], artifact_paths: Sequence[str] = ()) -> list[str]:
    """The rsync patterns of a sync: defaults, the target's `sync.exclude`, the data mappings, and the producer's own outputs."""
    out = list(DEFAULT_EXCLUDES) + list(target_exclude)
    out += ["/" + _escape_glob(p.strip("/")) for p in data]
    out += ["/" + _escape_glob(p.strip("/")) for p in artifact_paths]
    return out


# Git on this machine ----------------------------------------------------------------------

def _git(cwd: Path, *args: str, timeout: float = 120) -> bytes:
    p = subprocess.run(["git", "--no-optional-locks", *args], cwd=cwd, capture_output=True, timeout=timeout)
    if p.returncode != 0:
        raise ExpError(f"git {args[0]} failed: {p.stderr.decode('utf-8', 'replace').strip()[-300:]}", code="sync-failed")
    return p.stdout


def project_prefix(root: Path, repo: Path) -> str:
    rel = Path(root).resolve().relative_to(Path(repo).resolve()).as_posix()
    return "" if rel == "." else rel


def stage_head(repo: Path, prefix: str, stage: Path) -> None:
    """Unpacks the project's folder as committed at HEAD into `stage`."""
    tree = f"HEAD:{prefix}" if prefix else "HEAD"
    proc = subprocess.Popen(["git", "--no-optional-locks", "archive", "--format=tar", tree], cwd=repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    assert proc.stdout is not None and proc.stderr is not None
    try:
        with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
            tar.extractall(stage, filter="data")
    finally:
        err = proc.stderr.read()
        proc.stdout.close()
        proc.stderr.close()
        code = proc.wait()
    if code != 0:
        raise ExpError(f"git archive failed: {err.decode('utf-8', 'replace').strip()[-300:]}", code="sync-failed")


def stage_worktree(root: Path, stage: Path, in_git: bool) -> None:
    """Copies the working tree (the files git would not ignore, in a repository) into `stage`."""
    if in_git:
        raw = _git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
        names = [n for n in raw.decode("utf-8", "surrogateescape").split("\0") if n]
    else:
        names = list(fingerprint.walk_all(root))
    for rel in names:
        src = root / rel
        if not src.is_file() and not src.is_symlink():
            continue
        dst = stage / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        if src.is_symlink():
            os.symlink(os.readlink(src), dst)
        else:
            shutil.copy2(src, dst)


def dirty_state(root: Path, repo: Path, prefix: str, untracked: Sequence[str], exclude: Sequence[str]) -> tuple[bytes, list[str], list[str], list[str]]:
    """`(patch, changed, deleted, untracked)` of the project folder against HEAD.

    `changed` are tracked files whose content differs and still exist, `deleted` are tracked files that
    are gone, `untracked` are the producer's own files that no commit holds; all are project-relative and
    none matches `exclude`. `patch` is `git diff --binary HEAD` of the changed and deleted files."""
    raw = _git(root, "-c", "core.quotepath=false", "diff", "--name-only", "-z", "--no-renames", "--no-ext-diff", "--relative", "HEAD", "--", ".")
    names = [n for n in raw.decode("utf-8", "surrogateescape").split("\0") if n and not _excluded(n, False, exclude)]
    changed = [n for n in names if os.path.lexists(root / n)]
    deleted = [n for n in names if not os.path.lexists(root / n)]
    patch = b""
    if names:
        specs = [f":(literal){n}" for n in names]
        patch = _git(root, "-c", "core.quotepath=false", "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false", "-c", "diff.renames=false",
                     "diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv", "--no-color", "--no-renames", "--relative", "HEAD", "--", *specs)
    own: list[str] = []
    for rel in untracked:
        if prefix and not rel.startswith(prefix + "/"):
            continue  # outside the project folder: the host cannot see it at a project path
        inside = rel[len(prefix) + 1:] if prefix else rel
        if not _excluded(inside, False, exclude) and (root / inside).is_file():
            own.append(inside)
    return patch, changed, deleted, own


# Locks and helpers on the host ------------------------------------------------------------

def _fail(what: str, res) -> ExpError:
    tail = (res.stderr or res.stdout or "").strip().splitlines()
    return ExpError(f"{what}: {tail[-1] if tail else 'exit ' + str(res.returncode)}", code="sync-failed")


def acquire_lock(host, parent: str, owner: str, *, wait: float = LOCK_WAIT, sleep: Callable[[float], None] = time.sleep,
                 progress: Callable[[str], None] = lambda m: None, warnings: list[str] | None = None) -> str:
    """Creates `<parent>/.acadus-sync.lock` (a directory, so `mkdir` is the atomic test) and returns its path."""
    lock = posixpath.join(parent, LOCK_NAME)
    res = host.run(["mkdir", "-p", parent])
    if res.returncode != 0:
        raise _fail(f"cannot create {parent}", res)
    waited, announced, vanished = 0.0, False, 0
    while True:
        res = host.run(["mkdir", lock])
        if res.returncode == 0:
            host.run(["sh", "-c", 'printf "%s\\n" "$2" > "$1/owner"', "sh", lock, owner])
            return lock
        probe = host.run(["sh", "-c", '[ -d "$1" ] || exit 9; cat "$1/owner" 2>/dev/null | head -n 1; echo "--"; find "$1" -maxdepth 0 -mmin +"$2"', "sh", lock, str(STALE_MINUTES)])
        if probe.returncode == 9:  # the holder finished between our two commands; try again
            # Losing this race to another waiter is normal under contention, so only an unbroken streak of
            # vanished locks (mkdir failing for another reason, such as permissions) is an error.
            vanished += 1
            if vanished > 5:
                raise _fail(f"cannot create the sync lock {lock}", res)
            continue
        vanished = 0
        holder, _, old = probe.stdout.partition("--\n")
        if old.strip():
            # Re-test the age and move the lock aside in one shell, so a lock that another run created after our
            # probe is not removed. The rename is atomic, so two waiters never both take over the same lock.
            took = host.run(["sh", "-c", '[ -n "$(find "$1" -maxdepth 0 -mmin +"$2" 2>/dev/null)" ] && mv "$1" "$1.stale.$$" 2>/dev/null '
                                         '&& rm -rf "$1.stale.$$"', "sh", lock, str(STALE_MINUTES)])
            if took.returncode == 0:
                if warnings is not None:
                    warnings.append(f"took over a sync lock that had been held for more than {STALE_MINUTES} minutes ({holder.strip() or 'unknown holder'})")
                continue
        if waited >= wait:
            raise ExpError(f"another sync into {parent} has held the lock {LOCK_NAME} for {wait:g} s ({holder.strip() or 'unknown holder'}); try again, or remove the lock directory if no run is syncing", code="sync-lock-held")
        if not announced:
            progress(f"another run is syncing into {parent} ({holder.strip() or 'unknown holder'}); waiting for its turn")
            announced = True
        sleep(1.0)
        waited += 1.0


def release_lock(host, lock: str, owner: str | None = None) -> None:
    """Removes the lock. With `owner`, only a lock that still names that owner goes, so a release that comes after
    another run took the lock over leaves the new holder's lock alone."""
    try:
        if owner is None:
            host.run(["rm", "-rf", lock])
        else:
            host.run(["sh", "-c", '[ "$(head -n 1 "$1/owner" 2>/dev/null)" = "$2" ] && rm -rf "$1"', "sh", lock, owner])
    except HostError:
        pass


def previous_code(host, parent: str, run_id: str) -> str | None:
    """The name of the newest run folder in `parent` (other than `run_id`) whose code copy is complete."""
    script = ('cd "$1" 2>/dev/null || exit 0; ls -1dt -- */ 2>/dev/null | while IFS= read -r d; do d=${d%/}; '
              '[ "$d" != "$2" ] && [ -f "$d/code.json" ] && [ -d "$d/code" ] && { printf %s "$d"; break; }; done')
    res = host.run(["sh", "-c", script, "sh", parent, run_id])
    name = res.stdout.strip()
    return name or None


def remote_hashes(host, code_dir: str, helper: str, python: str, paths: Sequence[str]) -> dict[str, str | None]:
    out: dict[str, str | None] = {}
    for i in range(0, len(paths), HASH_CHUNK):
        chunk = list(paths[i:i + HASH_CHUNK])
        res = host.run([python, helper, "--hash-files", "--root", code_dir, *chunk])
        if res.returncode != 0:
            raise _fail("cannot hash the shipped files on the host", res)
        out.update(json.loads(res.stdout.strip().splitlines()[-1]))
    return out


# Shipping ---------------------------------------------------------------------------------

@dataclass
class ShipRequest:
    root: Path
    run_id: str
    run_dir: str  # absolute, on the host
    mode: str  # "sync" or "clone"
    git: fingerprint.GitState
    exclude: Sequence[str] = ()  # the target's sync.exclude
    data: Mapping[str, str] = field(default_factory=dict)
    artifact_paths: Sequence[str] = ()
    helper_source: Path | None = None
    helper_python: str = "python3"
    lock_wait: float = LOCK_WAIT


def ship_code(host, req: ShipRequest, *, progress: Callable[[str], None] = lambda m: None,
              sleep: Callable[[float], None] = time.sleep) -> ShippedCode:
    """Puts the run's code in `<run_dir>/code` on `host` and returns where the job should run."""
    root = Path(req.root)
    repo = fingerprint.repository_root(root)
    use_head = bool(req.git.in_git and req.git.commit and repo is not None and req.git.root is not None and repo == req.git.root.resolve())
    prefix = project_prefix(root, repo) if use_head and repo else ""
    warnings: list[str] = []
    patterns = excludes_for(req.exclude, req.data, req.artifact_paths)
    code_root = posixpath.join(req.run_dir, "code")
    out = ShippedCode(code_root, req.mode, req.git.commit if use_head else None, "head" if use_head else "worktree", warnings=warnings)

    if req.helper_source is not None:
        host.put(req.helper_source, posixpath.join(req.run_dir, "acadus_helper.py"))
    if req.mode == "clone":
        if not use_head or repo is None:
            raise ExpError("code: clone needs the project in a git repository with a commit", code="sync-failed")
        out.code_dir = _clone(host, root, repo, prefix, req, code_root)
    else:
        parent = posixpath.dirname(req.run_dir)
        owner = f"{req.run_id} on {os.uname().nodename}"
        lock = acquire_lock(host, parent, owner, wait=req.lock_wait, sleep=sleep, progress=progress, warnings=warnings)
        try:
            previous = previous_code(host, parent, req.run_id)
            with tempfile.TemporaryDirectory(prefix="acadus-stage-") as tmp:
                stage = Path(tmp) / "tree"
                stage.mkdir()
                if use_head and repo is not None:
                    stage_head(repo, prefix, stage)
                else:
                    stage_worktree(root, stage, req.git.in_git)
                    warnings.append("the project has no commit to ship, so the working tree was copied; the run cannot be reproduced from a commit")
                link = f"../../{previous}/code" if previous else None
                kwargs: dict = {"exclude": patterns}
                if link and "link_dest" in inspect.signature(host.put).parameters:
                    kwargs.update(link_dest=link, checksum=True)  # a host without link support copies everything
                try:
                    host.put(stage, code_root, **kwargs)
                except HostError as e:
                    raise ExpError(f"cannot copy the code to the host: {e}", code=getattr(e, "code", None) or "sync-failed") from e
            out.linked_from = previous
        finally:
            release_lock(host, lock, owner)

    _link_data(host, out.code_dir, req.data, warnings)
    folders = sorted({posixpath.dirname(posixpath.normpath(a)) for a in req.artifact_paths if not posixpath.isabs(a)} - {"", "."})
    if folders:  # git keeps no empty folders, and a script may expect the folder of its output to exist
        host.run(["mkdir", "-p", "--", *folders], cwd=out.code_dir)
    if use_head and repo is not None and (req.git.dirty or req.git.untracked):
        _apply_dirty(host, req, out, root, repo, prefix, code_root, patterns)
    _write_marker(host, req, out)
    return out


def _clone(host, root: Path, repo: Path, prefix: str, req: ShipRequest, code_root: str) -> str:
    url_raw = subprocess.run(["git", "remote", "get-url", "origin"], cwd=repo, capture_output=True, text=True)
    url = url_raw.stdout.strip()
    if url_raw.returncode != 0 or not url:
        raise ExpError("code: clone needs a git remote named 'origin' to clone from on the host; add one, or use code: sync", code="clone-failed")
    host.run(["mkdir", "-p", req.run_dir])
    # The URL goes through the environment, never the argument list: it may hold a token.
    res = host.run(["sh", "-c", 'git clone --quiet --no-checkout "$ACADUS_CLONE_URL" "$1"', "sh", code_root],
                   env={"ACADUS_CLONE_URL": url, "GIT_TERMINAL_PROMPT": "0"}, timeout=1800)
    if res.returncode != 0:
        tail = (res.stderr or res.stdout).replace(url, "<origin>").strip().splitlines()
        raise ExpError(f"git clone of origin failed on the host ({tail[-1] if tail else 'exit ' + str(res.returncode)}); the host needs access to the remote, or use code: sync", code="clone-failed")
    res = host.run(["git", "-C", code_root, "checkout", "--quiet", "--detach", req.git.commit or ""])
    if res.returncode != 0:
        tail = (res.stderr or res.stdout).strip().splitlines()
        raise ExpError(f"commit {(req.git.commit or '')[:10]} is not on origin ({tail[-1] if tail else 'checkout failed'}); push it, or use code: sync", code="clone-failed")
    return posixpath.join(code_root, prefix) if prefix else code_root


def _link_data(host, code_dir: str, data: Mapping[str, str], warnings: list[str]) -> None:
    script = '[ -L "$1" ] || rm -rf -- "$1"; mkdir -p -- "$(dirname -- "$1")" && ln -sfn -- "$2" "$1"'
    for rel, target in data.items():
        link = posixpath.join(code_dir, rel)
        res = host.run(["sh", "-c", script, "sh", link, HostPath(target)])
        if res.returncode != 0:
            raise _fail(f"cannot link the data path {rel}", res)
        if not host.exists(target):
            warnings.append(f"the data path {rel} maps to {target}, which does not exist on the host")


def _break_links(host, code_dir: str, files: Sequence[str]) -> None:
    """Replaces each file by a private copy, so a patch cannot change a file that an earlier run shares through a hard link."""
    script = 'while IFS= read -r f; do if [ -f "$f" ]; then cp -p -- "$f" "$f.acadus-tmp" && mv -f -- "$f.acadus-tmp" "$f"; fi; done'
    host.run(["sh", "-c", script], cwd=code_dir, stdin="\n".join(files) + "\n")


def _copy_files(host, root: Path, code_dir: str, files: Sequence[str]) -> None:
    with tempfile.TemporaryDirectory(prefix="acadus-dirty-") as tmp:
        stage = Path(tmp) / "files"
        for rel in files:
            dst = stage / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if (root / rel).is_symlink():
                os.symlink(os.readlink(root / rel), dst)
            else:
                shutil.copy2(root / rel, dst)
        stage.mkdir(exist_ok=True)
        host.put(stage, code_dir)


def _apply_dirty(host, req: ShipRequest, out: ShippedCode, root: Path, repo: Path, prefix: str, code_root: str, patterns: Sequence[str]) -> None:
    patch, changed, deleted, untracked = dirty_state(root, repo, prefix, req.git.untracked, patterns)
    if not (patch or untracked):
        return
    code_dir = out.code_dir
    method = "none"
    copy_files: list[str] = list(untracked)
    host_has_git = bool(getattr(host, "has_git", lambda: host.run(["sh", "-c", "command -v git >/dev/null 2>&1"]).returncode == 0)())
    if patch:
        applied = False
        if host_has_git:
            patch_path = posixpath.join(req.run_dir, "dirty.patch")
            with tempfile.NamedTemporaryFile(prefix="acadus-patch-", suffix=".patch", delete=False) as f:
                f.write(patch)
            try:
                host.put(Path(f.name), patch_path)
            finally:
                os.unlink(f.name)
            _break_links(host, code_dir, changed + deleted)
            # Outside a repository `git apply` works on the files under the working directory. In a clone it
            # runs at the repository root, and the project's folder is named with --directory.
            if req.mode == "clone":
                argv = ["git", "apply", "--whitespace=nowarn", *([f"--directory={prefix}"] if prefix else []), patch_path]
                res = host.run(argv, cwd=code_root)
            else:
                res = host.run(["git", "apply", "--whitespace=nowarn", patch_path], cwd=code_dir, env={"GIT_CEILING_DIRECTORIES": req.run_dir})
            applied = res.returncode == 0
            if not applied:
                tail = (res.stderr or res.stdout).strip().splitlines()
                out.warnings.append(f"git apply failed on the host ({tail[-1] if tail else 'exit ' + str(res.returncode)}); the changed files were copied instead")
        if applied:
            method = "git-apply"
        else:
            method = "files"
            copy_files += changed
            if deleted:
                host.run(["rm", "-f", "--", *deleted], cwd=code_dir)
    if copy_files:
        _copy_files(host, root, code_dir, copy_files)
    if method == "none":
        method = "files"  # only untracked own files
    out.dirty = method
    out.dirty_files = sorted(set(changed + deleted + untracked))

    # Check: every shipped file must hash as it does here, and a deleted file must be gone.
    helper = posixpath.join(req.run_dir, "acadus_helper.py")
    expected = {rel: fingerprint.hash_file(root / rel) for rel in changed + untracked}
    bad = _mismatches(host, code_dir, helper, req.helper_python, expected, deleted)
    if bad and method == "git-apply":
        again = [b for b in bad if b in expected]
        if again:
            _copy_files(host, root, code_dir, again)
        bad = _mismatches(host, code_dir, helper, req.helper_python, expected, deleted)
        if not bad:
            out.warnings.append("git apply left some files different from the local ones; they were copied as files")
    if bad:
        raise ExpError(f"the code on the host differs from the local files after the sync: {', '.join(bad[:5])}", code="sync-failed")


def _mismatches(host, code_dir: str, helper: str, python: str, expected: Mapping[str, str], deleted: Sequence[str]) -> list[str]:
    bad: list[str] = []
    if expected:
        got = remote_hashes(host, code_dir, helper, python, list(expected))
        bad += [rel for rel, digest in expected.items() if got.get(rel) != digest]
    for rel in deleted:
        if host.exists(posixpath.join(code_dir, rel)):
            bad.append(rel)
    return bad


def _write_marker(host, req: ShipRequest, out: ShippedCode) -> None:
    info = {"mode": out.method, "commit": out.commit, "source": out.source, "dirty": out.dirty, "dirty_files": out.dirty_files,
            "linked_from": out.linked_from, "patch_hash": req.git.patch_hash}
    with tempfile.NamedTemporaryFile("w", prefix="acadus-code-", suffix=".json", delete=False, encoding="utf-8") as f:
        json.dump(info, f, indent=2)
        f.write("\n")
    try:
        host.put(Path(f.name), posixpath.join(req.run_dir, MARKER))
    finally:
        os.unlink(f.name)
