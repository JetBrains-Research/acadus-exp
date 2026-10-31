"""The `local` host: commands run on this machine, files are copied with the standard library.

Paths follow the conventions of `acadus_exp.interfaces`: a leading `~` and `$VAR` references are
expanded here, since there is no remote shell to do it. `exclude` patterns are rsync-style: a
pattern without a slash matches a file or folder name at any depth, one with a slash matches the
path relative to the copied folder, a leading `/` anchors it, and a trailing `/` limits it to folders.

`read_range` is an extra that schedulers use when it exists: bytes of a file from an offset, which
spares a copy of a growing log on every poll.
"""
from __future__ import annotations

import fnmatch
import os
import shutil
import signal
import subprocess
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import ClassVar

from ..interfaces import API_VERSION, HostError, HostPath, HostTimeout, RunResult


def expand(path: str | os.PathLike | None) -> str | None:
    if path is None:
        return None
    return os.path.expanduser(os.path.expandvars(os.fspath(path)))


def _excluded(rel: str, is_dir: bool, patterns: Sequence[str]) -> bool:
    parts = rel.split("/")
    for raw in patterns:
        pat = raw
        dir_only = pat.endswith("/")
        pat = pat.rstrip("/")
        if not pat:
            continue
        dirs = parts if is_dir else parts[:-1]  # the components that are folders
        if pat.startswith("/"):
            anchored = pat[1:]
            if fnmatch.fnmatchcase(rel, anchored) or any(fnmatch.fnmatchcase("/".join(parts[:i]), anchored) for i in range(1, len(parts))):
                return True
        elif "/" in pat:
            if fnmatch.fnmatchcase(rel, pat) or any(fnmatch.fnmatchcase("/".join(parts[:i]), pat) for i in range(1, len(parts))):
                return True
        else:
            if any(fnmatch.fnmatchcase(n, pat) for n in (dirs if dir_only else parts)):
                return True
    return False


def _walk(root: Path, exclude: Sequence[str]) -> list[tuple[str, bool]]:
    """Relative POSIX paths under `root` with an is-folder flag, parents before children."""
    out: list[tuple[str, bool]] = []

    def visit(directory: Path, prefix: str) -> None:
        for entry in sorted(os.scandir(directory), key=lambda e: e.name):
            rel = f"{prefix}{entry.name}"
            is_dir = entry.is_dir(follow_symlinks=False)
            if _excluded(rel, is_dir, exclude):
                continue
            out.append((rel, is_dir))
            if is_dir:
                visit(Path(entry.path), rel + "/")

    visit(root, "")
    return out


def _kill_group(proc: subprocess.Popen, sig: int) -> None:
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


class LocalHost:
    kind: ClassVar[str] = "local"
    api_version: ClassVar[int] = API_VERSION

    def __init__(self, spec=None):
        self.spec = spec

    def run(self, argv: Sequence[str], *, cwd: str | None = None, env: Mapping[str, str] | None = None,
            timeout: float | None = None, stdin: str | None = None) -> RunResult:
        if not argv:
            raise HostError("no command to run")
        full_env = {**os.environ, **(env or {})}
        argv = [expand(a) if isinstance(a, HostPath) else a for a in argv]
        try:
            proc = subprocess.Popen(list(argv), cwd=expand(cwd), env=full_env,
                                    stdin=subprocess.PIPE if stdin is not None else subprocess.DEVNULL,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
        except OSError as e:
            raise HostError(f"cannot start '{argv[0]}': {e.strerror or e}") from e
        try:
            out, err = proc.communicate(stdin.encode("utf-8") if stdin is not None else None, timeout=timeout)
        except subprocess.TimeoutExpired as e:
            _kill_group(proc, signal.SIGTERM)
            try:
                proc.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                _kill_group(proc, signal.SIGKILL)
                proc.communicate()
            raise HostTimeout(f"'{argv[0]}' did not finish within {timeout:g} s and was stopped") from e
        except BaseException:
            _kill_group(proc, signal.SIGKILL)
            proc.communicate()
            raise
        return RunResult(proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))

    def put(self, local: Path, remote: str, *, exclude: Sequence[str] = (), delete: bool = False) -> None:
        src = Path(local)
        dst = Path(expand(remote))
        try:
            if not src.exists():
                raise HostError(f"{src} does not exist")
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.is_dir():
                    shutil.rmtree(dst)
                if not (dst.exists() and os.path.samefile(src, dst)):
                    shutil.copy2(src, dst)
                return
            self._copy_tree(src, dst, exclude, delete)
        except OSError as e:
            raise HostError(f"cannot copy {src} to {dst}: {e.strerror or e}") from e

    def get(self, remote: str, local: Path, *, exclude: Sequence[str] = ()) -> None:
        src = Path(expand(remote))
        dst = Path(local)
        try:
            if not src.exists():
                raise HostError(f"{src} does not exist")
            if src.is_file():
                dst.parent.mkdir(parents=True, exist_ok=True)
                if dst.is_dir():
                    shutil.rmtree(dst)
                if not (dst.exists() and os.path.samefile(src, dst)):
                    shutil.copy2(src, dst)
                return
            self._copy_tree(src, dst, exclude, False)
        except OSError as e:
            raise HostError(f"cannot copy {src} to {dst}: {e.strerror or e}") from e

    @staticmethod
    def _copy_tree(src: Path, dst: Path, exclude: Sequence[str], delete: bool) -> None:
        if dst.exists() and not dst.is_dir():
            dst.unlink()
        dst.mkdir(parents=True, exist_ok=True)
        entries = _walk(src, exclude)
        wanted = {rel for rel, _ in entries}
        for rel, is_dir in entries:
            target = dst / rel
            source = src / rel
            if is_dir and not source.is_symlink():
                if target.exists() and not target.is_dir():
                    target.unlink()
                target.mkdir(parents=True, exist_ok=True)
            else:
                if target.is_dir() and not target.is_symlink():
                    shutil.rmtree(target)
                elif target.exists() or target.is_symlink():
                    target.unlink()
                if source.is_symlink():
                    os.symlink(os.readlink(source), target)
                else:
                    shutil.copy2(source, target)
        if delete:
            for rel, is_dir in reversed(_walk(dst, ())):
                if rel in wanted or _excluded(rel, is_dir, exclude):
                    continue
                path = dst / rel
                if is_dir and not path.is_symlink():
                    shutil.rmtree(path, ignore_errors=True)
                else:
                    path.unlink(missing_ok=True)

    def exists(self, remote: str) -> bool:
        return os.path.exists(expand(remote))

    def read_range(self, remote: str, offset: int = 0, limit: int | None = None) -> bytes | None:
        """Bytes of the file from `offset` (at most `limit`), or None when it does not exist."""
        try:
            with open(expand(remote), "rb") as f:
                f.seek(offset)
                return f.read() if limit is None else f.read(limit)
        except FileNotFoundError:
            return None
        except OSError as e:
            raise HostError(f"cannot read {remote}: {e.strerror or e}") from e
