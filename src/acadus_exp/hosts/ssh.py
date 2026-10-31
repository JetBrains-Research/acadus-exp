"""The `ssh` host: commands run on another machine through the system `ssh`, files move with `rsync`.

The host name is an alias from `~/.ssh/config`, so ProxyJump, keys, and the agent work unchanged. One
control connection (`ControlMaster=auto`, a socket in a private folder under `/tmp`, `ControlPersist`
five minutes) is shared by every call of this object, including the `ssh` that `rsync` starts. `BatchMode=yes`
means ssh never asks for a password or a host key question: a failure is reported with a code instead.

Failures of the connection are `HostError`s with a `code`: `host-unreachable`, `auth-failed`, `host-key`
(see `classify`), and the message holds the last lines of ssh's own words.

Quoting. A plain string in `argv` is one literal argument, quoted with `shlex.quote`. A `HostPath` in
`argv`, and every `cwd` and path argument of `put`, `get`, `exists`, `read_range` and `resolve`, is a
path: a leading `~/` and `$VAR`, `${VAR}`, `${VAR:-x}` references stay unquoted for the remote shell and
the rest is quoted, so spaces, quotes, and other characters in a path are safe.

Secrets. The value of an `env` entry never appears in the command line that `ssh` starts (which any local
user can see in `ps`, and the remote `ps` shows as the command of the login shell). With `env` set, the
remote command is a fixed loader that reads a script from standard input up to a NUL byte; the script
exports the variables, changes directory, and `exec`s the command, which then reads the rest of the
input as its own standard input.

Files. `put` of a folder and `get` use `rsync -a` over the same connection, with the remote directory set
through `--rsync-path` (so a name is never parsed by the remote shell) and file names sent as a file list.
When `rsync` is missing on either side, or `ACADUS_EXP_NO_RSYNC` is set, `scp` does the copy and the host
records a warning in `warnings`. A single file is put through the connection itself, with `cat`.
"""
from __future__ import annotations

import atexit
import os
import re
import shlex
import shutil
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import ClassVar

from ..interfaces import API_VERSION, HostError, HostPath, HostTimeout, RunResult
from .local import _walk

CONNECT_TIMEOUT = 20
CONTROL_PERSIST = 300
ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_REFERENCE = re.compile(r"\$(\{[^}]*\}|[A-Za-z_][A-Za-z0-9_]*)")
LOADER = 'IFS= read -r -d "" s; eval "$s"'  # reads the script up to NUL; leaves the rest of stdin to the command


# Quoting -----------------------------------------------------------------------------------

def quote_path(path: str) -> str:
    """`path` as shell words: `~/` and `$VAR` references expand, everything else is literal."""
    path = str(path)
    out = ""
    if path == "~":
        return "~"
    if path.startswith("~/"):
        out, path = "~/", path[2:]
    pos = 0
    for m in _REFERENCE.finditer(path):
        if m.start() > pos:
            out += shlex.quote(path[pos:m.start()])
        out += '"' + m.group(0) + '"'
        pos = m.end()
    if pos < len(path):
        out += shlex.quote(path[pos:])
    return out or "''"


def quote_arg(arg: str) -> str:
    """One argument: a `HostPath` is quoted as a path, any other string literally."""
    return quote_path(arg) if isinstance(arg, HostPath) else shlex.quote(str(arg))


def backslash_path(path: str) -> str:
    """`path` with every character the shell would split or expand escaped by a backslash, apart from a
    leading `~/` and `$VAR` references. This form survives the `--rsync-path` option on every rsync."""
    path = str(path)
    safe = re.compile(r"[A-Za-z0-9_@%+=:,./-]")

    def esc(text: str) -> str:
        return "".join(c if safe.match(c) else "\\" + c for c in text)

    out = ""
    if path == "~":
        return "~"
    if path.startswith("~/"):
        out, path = "~/", path[2:]
    pos = 0
    for m in _REFERENCE.finditer(path):
        out += esc(path[pos:m.start()]) + m.group(0)
        pos = m.end()
    return out + esc(path[pos:]) if (out or path) else "''"


def split_path(path: str) -> tuple[str, str]:
    """`(folder, name)` of a path on the host, by the last `/`."""
    folder, _, name = str(path).rstrip("/").rpartition("/")
    return (folder or "/" if path.startswith("/") else folder or "."), name


# Connection errors -------------------------------------------------------------------------

_PATTERNS: tuple[tuple[str, re.Pattern], ...] = (
    ("host-key", re.compile(r"Host key verification failed|REMOTE HOST IDENTIFICATION HAS CHANGED|No (?:matching )?host key|Offending (?:\w+ )?key", re.I)),
    ("auth-failed", re.compile(r"Permission denied \((?:publickey|password|keyboard|gssapi|hostbased)|Too many authentication failures|No supported authentication methods|Authentication failed", re.I)),
    ("host-unreachable", re.compile(r"Could not resolve hostname|Connection refused|Connection timed out|Operation timed out|timed out|No route to host|Network is unreachable|Host is down|"
                                    r"Connection closed by|Connection reset|closed by remote host|Broken pipe|kex_exchange_identification|ssh_exchange_identification|"
                                    r"Name or service not known|Temporary failure in name resolution|Network is down|Bad configuration option|Could not read|ssh: connect to host", re.I)),
)


def summarise(text: str, lines: int = 3) -> str:
    kept = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.startswith("Warning: Permanently added")]
    return " / ".join(kept[-lines:])[:400]


def classify(stderr: str) -> tuple[str, str] | None:
    """`(code, hint)` when ssh's own message says the connection failed, else None."""
    for code, pattern in _PATTERNS:
        if pattern.search(stderr):
            return code, {
                "host-key": "check the host key by running `ssh` to it once, or set `StrictHostKeyChecking accept-new` for it in ~/.ssh/config",
                "auth-failed": "ssh runs with BatchMode, so it never asks for a password: load the key into ssh-agent (`ssh-add`) or set IdentityFile in ~/.ssh/config",
                "host-unreachable": "check the alias in ~/.ssh/config, the network, and the VPN",
            }[code]
    return None


def _run_process(cmd: list[str], stdin: bytes | None, timeout: float | None) -> tuple[int, bytes, bytes]:
    """Runs a local process to the end. A seam for tests."""
    try:
        p = subprocess.run(cmd, input=stdin, stdin=None if stdin is not None else subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except FileNotFoundError as e:
        raise HostError(f"cannot start '{cmd[0]}': it is not installed or not on PATH", code="ssh-missing") from e
    except subprocess.TimeoutExpired as e:
        raise HostTimeout(f"'{cmd[0]}' did not finish within {timeout:g} s and was stopped") from e
    return p.returncode, p.stdout, p.stderr


class SshHost:
    kind: ClassVar[str] = "ssh"
    api_version: ClassVar[int] = API_VERSION

    def __init__(self, spec):
        self.spec = spec
        self.alias = spec.ssh
        if not self.alias:
            raise HostError("an ssh host needs an alias from ~/.ssh/config")
        self.warnings: list[str] = []
        self._dir: str | None = None
        self._remote_rsync: bool | None = None
        self._remote_git: bool | None = None
        atexit.register(self.close)

    # Connection ----------------------------------------------------------------------------

    def _control_dir(self) -> str:
        if self._dir is None:
            base = "/tmp" if os.path.isdir("/tmp") else None
            self._dir = tempfile.mkdtemp(prefix="acx-", dir=base)
        return self._dir

    def ssh_options(self) -> list[str]:
        opts = ["-o", "BatchMode=yes", "-o", f"ConnectTimeout={CONNECT_TIMEOUT}", "-o", "ControlMaster=auto",
                "-o", f"ControlPath={self._control_dir()}/c", "-o", f"ControlPersist={CONTROL_PERSIST}",
                "-o", "ServerAliveInterval=15", "-o", "ServerAliveCountMax=4"]
        if self.spec.user:
            opts += ["-l", str(self.spec.user)]
        if self.spec.port:
            opts += ["-p", str(self.spec.port)]
        return opts

    def _ssh_argv(self, *, extra: Sequence[str] = ()) -> list[str]:
        return ["ssh", *self.ssh_options(), *extra]

    def close(self) -> None:
        """Ends the control connection and removes its folder."""
        if self._dir is None:
            return
        directory, self._dir = self._dir, None
        try:
            if os.path.exists(os.path.join(directory, "c")):
                subprocess.run(["ssh", "-O", "exit", "-o", f"ControlPath={directory}/c", self.alias],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        except (OSError, subprocess.SubprocessError):
            pass
        shutil.rmtree(directory, ignore_errors=True)

    def _connection_error(self, stderr: str) -> HostError | None:
        found = classify(stderr)
        if found is None:
            return None
        code, hint = found
        what = {"host-key": "the host key of", "auth-failed": "authentication to", "host-unreachable": "the connection to"}[code]
        return HostError(f"{what} '{self.alias}' failed ({summarise(stderr)}); {hint}", code=code)

    def _exec(self, command: str, *, stdin: bytes | None = None, timeout: float | None = None) -> tuple[int, bytes, bytes]:
        """Runs one remote command string. A failure of ssh itself (exit 255 with a connection message) is a HostError."""
        rc, out, err = _run_process([*self._ssh_argv(), self.alias, command], stdin, timeout)
        if rc == 255:
            problem = self._connection_error(err.decode("utf-8", "replace"))
            if problem is not None:
                raise problem
        return rc, out, err

    # run -----------------------------------------------------------------------------------

    @staticmethod
    def command_line(argv: Sequence[str], cwd: str | None) -> str:
        line = " ".join(quote_arg(a) for a in argv)
        return f"cd {quote_path(cwd)} && {line}" if cwd else line

    @staticmethod
    def script(argv: Sequence[str], cwd: str | None, env: Mapping[str, str]) -> bytes:
        lines = []
        for name, value in env.items():
            if not ENV_NAME.match(name):
                raise HostError(f"'{name}' is not a valid environment variable name")
            if "\0" in value:
                raise HostError(f"the value of {name} holds a NUL byte")
            lines.append(f"export {name}={shlex.quote(value)}")
        if cwd:
            lines.append(f"cd {quote_path(cwd)} || exit 1")
        lines.append("exec " + " ".join(quote_arg(a) for a in argv))
        return ("\n".join(lines) + "\n").encode("utf-8") + b"\0"

    def run(self, argv: Sequence[str], *, cwd: str | None = None, env: Mapping[str, str] | None = None,
            timeout: float | None = None, stdin: str | None = None) -> RunResult:
        if not argv:
            raise HostError("no command to run")
        if env:
            payload = self.script(argv, cwd, env) + (stdin.encode("utf-8") if stdin is not None else b"")
            rc, out, err = self._exec(f"bash -c {shlex.quote(LOADER)}", stdin=payload, timeout=timeout)
        else:
            rc, out, err = self._exec(self.command_line(argv, cwd), stdin=stdin.encode("utf-8") if stdin is not None else None, timeout=timeout)
        return RunResult(rc, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))

    def _sh(self, command: str, *, timeout: float | None = 60) -> RunResult:
        rc, out, err = self._exec(command, timeout=timeout)
        return RunResult(rc, out.decode("utf-8", "replace"), err.decode("utf-8", "replace"))

    def resolve(self, path: str) -> str:
        """`path` as the remote shell expands it (`~/`, `$HOME`, ...), an absolute path."""
        res = self._sh(f"printf '%s\\n' {quote_path(path)}")
        text = res.stdout.rstrip("\n")
        if res.returncode != 0 or not text.startswith("/"):
            raise HostError(f"the path '{path}' does not expand to an absolute path on '{self.alias}' (got '{text or res.stderr.strip()}')")
        return text

    def makedirs(self, path: str) -> None:
        res = self._sh(f"mkdir -p {quote_path(path)}")
        if res.returncode != 0:
            raise HostError(f"cannot create {path} on '{self.alias}': {res.stderr.strip()}")

    def exists(self, remote: str) -> bool:
        res = self._sh(f"test -e {quote_path(remote)}")
        if res.returncode in (0, 1):
            return res.returncode == 0
        raise HostError(f"cannot look for {remote} on '{self.alias}': {summarise(res.stderr) or 'exit ' + str(res.returncode)}")

    def read_range(self, remote: str, offset: int = 0, limit: int | None = None) -> bytes | None:
        """Bytes of the file from `offset` (at most `limit`), or None when it does not exist."""
        q = quote_path(remote)
        body = f"cat {q}" if offset == 0 else f"tail -c +{int(offset) + 1} {q}"
        if limit is not None:
            body += f" | head -c {int(limit)}"
        rc, out, err = self._exec(f"[ -f {q} ] || exit 3; {body}", timeout=120)
        if rc == 3:
            return None
        if rc not in (0, 141):
            raise HostError(f"cannot read {remote} on '{self.alias}': {summarise(err.decode('utf-8', 'replace')) or 'exit ' + str(rc)}")
        return out

    def has_git(self) -> bool:
        if self._remote_git is None:
            self._remote_git = self._sh("command -v git >/dev/null 2>&1").returncode == 0
        return self._remote_git

    # Files ---------------------------------------------------------------------------------

    def _use_rsync(self) -> bool:
        if os.environ.get("ACADUS_EXP_NO_RSYNC"):
            reason = "ACADUS_EXP_NO_RSYNC is set"
        elif shutil.which("rsync") is None:
            reason = "rsync is not installed on this machine"
        else:
            if self._remote_rsync is None:
                self._remote_rsync = self._sh("command -v rsync >/dev/null 2>&1").returncode == 0
            if self._remote_rsync:
                return True
            reason = f"rsync is not installed on '{self.alias}'"
        note = f"{reason}; copying with scp, which is slower and cannot link unchanged files"
        if note not in self.warnings:
            self.warnings.append(note)
        return False

    def _rsync(self, source: str, dest: str, remote_dir: str, *, exclude: Sequence[str] = (), delete: bool = False,
               link_dest: str | None = None, checksum: bool = False, make_remote: bool = False,
               files: Sequence[str] | None = None, timeout: float | None = None) -> None:
        d = backslash_path(remote_dir)
        server = f"mkdir -p {d} && cd {d} && rsync" if make_remote else f"cd {d} && rsync"
        cmd = ["rsync", "-a"]
        if delete:
            cmd.append("--delete")
        if checksum:
            cmd.append("--checksum")
        if link_dest:
            cmd.append(f"--link-dest={link_dest}")
        cmd += [f"--exclude={pattern}" for pattern in exclude]
        cmd += ["-e", " ".join(["ssh", *self.ssh_options()]), f"--rsync-path={server}"]
        stdin = None
        if files is not None:
            cmd += ["--from0", "--files-from=-"]
            stdin = b"".join(f.encode("utf-8") + b"\0" for f in files)
        cmd += [source, dest]
        rc, _, err = _run_process(cmd, stdin, timeout)
        if rc != 0:
            text = err.decode("utf-8", "replace")
            problem = self._connection_error(text)
            if problem is not None:
                raise problem
            raise HostError(f"rsync with '{self.alias}' failed (exit {rc}): {summarise(text)}")

    def _scp(self, source: str, dest: str, *, recursive: bool = False, timeout: float | None = None) -> None:
        cmd = ["scp", "-q", *(["-r"] if recursive else []), *self.ssh_options(), source, dest]
        rc, _, err = _run_process(cmd, None, timeout)
        if rc != 0:
            text = err.decode("utf-8", "replace")
            problem = self._connection_error(text)
            if problem is not None:
                raise problem
            raise HostError(f"scp with '{self.alias}' failed (exit {rc}): {summarise(text)}")

    def put(self, local: Path, remote: str, *, exclude: Sequence[str] = (), delete: bool = False,
            link_dest: str | None = None, checksum: bool = False) -> None:
        """Copy `local` to `remote`. `link_dest` (rsync only) is a folder, relative to `remote`, whose unchanged
        files are hard-linked; `checksum` decides by content instead of size and time."""
        src = Path(local)
        if not src.exists():
            raise HostError(f"{src} does not exist")
        if src.is_file():
            data = src.read_bytes()
            q = quote_path(remote)
            folder, _ = split_path(remote)
            tmp = q + ".acadus-tmp"
            command = (f"mkdir -p {quote_path(folder)} && cat > {tmp} && chmod {src.stat().st_mode & 0o7777:o} {tmp} && mv -f {tmp} {q}")
            rc, _, err = self._exec(command, stdin=data, timeout=300)
            if rc != 0:
                raise HostError(f"cannot copy {src} to {remote} on '{self.alias}': {summarise(err.decode('utf-8', 'replace'))}")
            return
        if self._use_rsync():
            self._rsync(f"{src}/", f"{self.alias}:./", remote, exclude=exclude, delete=delete, link_dest=link_dest, checksum=checksum, make_remote=True)
            return
        self.makedirs(remote)
        resolved = self.resolve(remote)
        with tempfile.TemporaryDirectory(prefix="acadus-scp-") as tmp:
            stage = Path(tmp) / "stage"
            _copy_filtered(src, stage, exclude)
            if delete:
                res = self._sh(f"find {quote_path(remote)} -mindepth 1 -delete")
                if res.returncode != 0:
                    raise HostError(f"cannot empty {remote} on '{self.alias}': {summarise(res.stderr)}")
            self._scp(f"{stage}/.", f"{self.alias}:{resolved}/", recursive=True)

    def get(self, remote: str, local: Path, *, exclude: Sequence[str] = ()) -> None:
        local = Path(local)
        kind = self._sh(f"if [ -d {quote_path(remote)} ]; then echo d; elif [ -e {quote_path(remote)} ]; then echo f; else echo n; fi").stdout.strip()
        if kind not in ("d", "f"):
            raise HostError(f"{remote} does not exist on '{self.alias}'")
        local.parent.mkdir(parents=True, exist_ok=True)
        use_rsync = self._use_rsync()
        if kind == "f":
            folder, name = split_path(remote)
            with tempfile.TemporaryDirectory(prefix="acadus-get-", dir=local.parent) as tmp:
                if use_rsync:
                    self._rsync(f"{self.alias}:./", f"{tmp}/", folder, files=[name], timeout=None)
                else:
                    self._scp(f"{self.alias}:{self.resolve(remote)}", f"{tmp}/{name}")
                if local.is_dir() and not local.is_symlink():
                    shutil.rmtree(local)
                os.replace(Path(tmp) / name, local)
            return
        if local.exists() and not local.is_dir():
            local.unlink()
        local.mkdir(parents=True, exist_ok=True)
        if use_rsync:
            self._rsync(f"{self.alias}:./", f"{local}/", remote, exclude=exclude)
        else:
            self._scp(f"{self.alias}:{self.resolve(remote)}/.", f"{local}/", recursive=True)


def _copy_filtered(src: Path, dst: Path, exclude: Sequence[str]) -> None:
    dst.mkdir(parents=True)
    for rel, is_dir in _walk(src, exclude):
        source, target = src / rel, dst / rel
        if is_dir and not source.is_symlink():
            target.mkdir(exist_ok=True)
        elif source.is_symlink():
            os.symlink(os.readlink(source), target)
        else:
            shutil.copy2(source, target)
