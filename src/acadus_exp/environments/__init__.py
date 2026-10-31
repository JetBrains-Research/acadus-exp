"""Built-in environments: `bare`, `venv`, and `uv`.

Each reports `identity()` as a flat map with these keys, which the run pipeline turns into the
`environment_identity` of the record (`python=<interpreter_version>`, `lock=<lockfile_hash>`):

| Key | Meaning |
|---|---|
| `interpreter_version` | the Python version that runs the producer, or None |
| `lockfile_hash` | `sha256:` of the lockfile or of `pip freeze`, or None |
| `interpreter_path`, `tool_version`, `lock_source`, `problem` | informational, kept as `details` |
"""
from __future__ import annotations

import hashlib
import os
import posixpath
import tempfile
from pathlib import Path

from ..fingerprint import hash_file
from ..interfaces import HostError, HostPath

VERSION_PROBE = "import platform;print(platform.python_version())"


def code_path(code_dir: str | None, path: str, host=None) -> str:
    """`path` against the run's code directory (absolute and `~` paths stay as they are).

    On a remote host a `~/` or `$VAR` path is not expanded here: it becomes a `HostPath`, which the
    host's shell expands when a command uses it."""
    remote = host is not None and getattr(host, "kind", "local") != "local"
    if remote and path.startswith(("~", "$")):
        return HostPath(path)
    path = path if remote else os.path.expanduser(path)
    if posixpath.isabs(path) or not code_dir:
        return HostPath(path) if remote and posixpath.isabs(path) else path
    return posixpath.normpath(posixpath.join(code_dir, path))


def python_version(host, argv_prefix: list[str], *, cwd: str | None = None, env=None) -> tuple[str | None, str | None]:
    """The version printed by `<argv_prefix> -c <probe>` and a problem text when there is none."""
    try:
        res = host.run([*argv_prefix, "-c", VERSION_PROBE], cwd=cwd, env=env, timeout=300)
    except HostError as e:
        return None, str(e)
    if res.returncode != 0:
        tail = (res.stderr or res.stdout).strip().splitlines()
        return None, f"'{' '.join(argv_prefix)}' failed: {tail[-1] if tail else 'exit ' + str(res.returncode)}"
    version = res.stdout.strip().splitlines()[-1] if res.stdout.strip() else ""
    return (version, None) if version else (None, "the interpreter printed no version")


def file_hash_on_host(host, path: str) -> str | None:
    """`sha256:` of a host file's bytes (fetched through the host), or None when it is missing."""
    try:
        if not host.exists(path):
            return None
        with tempfile.TemporaryDirectory(prefix="acadus-hash-") as tmp:
            target = Path(tmp) / "file"
            host.get(path, target)
            return hash_file(target)
    except HostError:
        return None


def freeze_hash(text: str) -> str:
    lines = sorted(line.strip() for line in text.splitlines() if line.strip())
    return "sha256:" + hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()
