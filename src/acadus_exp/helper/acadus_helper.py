#!/usr/bin/env python3
"""acadus-helper: runs one command on a host and records what happened.

A single file that uses only the standard library and runs on Python 3.8 or later.
acadus-exp copies it to a remote host (or into a container) and starts it there; it
never needs acadus-exp installed. See docs/run-format.md, "The host helper".

Run a command::

    acadus_helper.py --run-dir RUN_DIR [--cwd DIR] [--root DIR] [--env K=V ...]
                     [--artifact ID=PATH ...] [--timeout SECONDS] [--grace SECONDS]
                     [--detach] -- ARGV...

It writes RUN_DIR/status.json atomically at every state change (`running` with the
pid and start time, then `finished`, `failed`, or `cancelled` with the exit code and
end time), captures stdout and stderr into RUN_DIR/stdout.log and RUN_DIR/stderr.log,
and hashes both. SIGTERM and SIGINT stop the command's process group and record
`cancelled`. After the command ends it hashes each `--artifact` file (relative to
`--root`, default the working directory) that was modified at or after the start.

`--detach` first moves the helper into a new session (double fork, standard streams on
/dev/null) and prints `{"helper_pid": N}` before the original process exits, so the run survives
the end of the process that started it. The pid is printed once `status.json` records the
state `running` and the signal handlers are in place. It is not available on Windows.

Hash files on their own::

    acadus_helper.py --hash-files [--root DIR] [--since-ms N] PATH...

prints one JSON object that maps each path to `sha256:<hex>` or null (missing, a
folder, or older than `--since-ms`).

The hash of a file is the SHA-256 of its bytes, read in 1 MiB chunks, with the prefix
`sha256:`. It equals `acadus_exp.fingerprint.hash_file`.
"""
import argparse
import hashlib
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

HELPER = "acadus-helper/1"
CHUNK = 1 << 20
PREFIX = "sha256:"


def now_iso(ms=None):
    t = time.time() if ms is None else ms / 1000.0
    d = datetime.fromtimestamp(t, timezone.utc)
    return d.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (d.microsecond // 1000)


def hash_file(path, chunk=CHUNK):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return PREFIX + h.hexdigest()


def mtime_ms(path):
    return os.stat(path).st_mtime_ns // 1000000


def hash_files(paths, root=None, since_ms=None):
    """Maps each path to its hash. A path is null when it is not a file (a symbolic link to a file
    counts as a file), or when `since_ms` is given and the file was last modified before it."""
    out = {}
    for p in paths:
        full = os.path.join(root, p) if root else p
        if not os.path.isfile(full) or (since_ms is not None and mtime_ms(full) < since_ms):
            out[p] = None
        else:
            out[p] = hash_file(full)
    return out


def atomic_write_json(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp = tempfile.mkstemp(prefix=".status.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2, sort_keys=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


class Status(object):
    def __init__(self, run_dir):
        self.path = os.path.join(run_dir, "status.json")
        self.data = {"helper": HELPER, "state": "queued", "state_history": []}

    def move(self, state, **fields):
        at = fields.pop("at", None) or now_iso()
        self.data.update(fields)
        self.data["state"] = state
        self.data["state_history"].append({"state": state, "at": at})
        atomic_write_json(self.path, self.data)


class Cancel(object):
    requested = False
    signal = None


def _on_signal(signum, frame):
    Cancel.requested = True
    Cancel.signal = signum


def _kill_group(proc, sig):
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass


_ready_fd = None


def detach():
    """Becomes a daemon (new session, standard streams on /dev/null). In the process that was
    started, waits until the daemon calls `ready()` and returns its pid (0 if it ended first);
    in the daemon, returns None."""
    global _ready_fd
    r, w = os.pipe()
    pid = os.fork()
    if pid > 0:
        os.close(w)
        data = b""
        while True:
            chunk = os.read(r, 64)
            if not chunk:
                break
            data += chunk
        os.close(r)
        os.waitpid(pid, 0)
        return int(data) if data.strip() else 0
    os.close(r)
    os.setsid()
    if os.fork() > 0:
        os._exit(0)
    devnull = os.open(os.devnull, os.O_RDWR)
    for fd in (0, 1, 2):
        os.dup2(devnull, fd)
    if devnull > 2:
        os.close(devnull)
    _ready_fd = w
    return None


def ready():
    """In a detached daemon, tells the starter that the run is recorded (status.json exists and
    the signal handlers are in place), so the pid it prints can be used at once. Does nothing
    otherwise, and a second call does nothing."""
    global _ready_fd
    fd, _ready_fd = _ready_fd, None
    if fd is None:
        return
    try:
        os.write(fd, str(os.getpid()).encode("ascii"))
    finally:
        os.close(fd)


def run(args, argv):
    run_dir = args.run_dir
    os.makedirs(run_dir, exist_ok=True)
    status = Status(run_dir)
    env = dict(os.environ)
    for item in args.env or []:
        key, sep, value = item.partition("=")
        if not sep or not key:
            sys.stderr.write("acadus-helper: --env wants K=V, got %r\n" % item)
            return 2
        env[key] = value
    artifacts = []
    for item in args.artifact or []:
        art_id, sep, path = item.partition("=")
        if not sep or not art_id or not path:
            sys.stderr.write("acadus-helper: --artifact wants ID=PATH, got %r\n" % item)
            return 2
        artifacts.append((art_id, path))
    root = args.root or args.cwd or os.getcwd()

    stdout_path = os.path.join(run_dir, "stdout.log")
    stderr_path = os.path.join(run_dir, "stderr.log")
    status.data.update({"command": list(argv), "cwd": os.path.abspath(args.cwd) if args.cwd else os.getcwd(),
                        "stdout_file": "stdout.log", "stderr_file": "stderr.log"})
    signal.signal(signal.SIGTERM, _on_signal)
    signal.signal(signal.SIGINT, _on_signal)

    started_ms = int(time.time() * 1000)
    out = open(stdout_path, "wb")
    err = open(stderr_path, "wb")
    proc = None
    try:
        try:
            proc = subprocess.Popen(argv, cwd=args.cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                    start_new_session=True)
        except OSError as e:
            ended = now_iso()
            status.move("failed", exit_code=127, started_at_ms=started_ms, ended_at=ended, error=str(e),
                        cancelled=False, timed_out=False, duration_ms=0)
            return 127
        status.move("running", pid=proc.pid, helper_pid=os.getpid(), started_at=now_iso(started_ms),
                    started_at_ms=started_ms)
        ready()
        timed_out = False
        terminated_at = None
        killed = False
        while True:
            try:
                proc.wait(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                pass
            now = time.time()
            if args.timeout and not timed_out and not Cancel.requested and now - started_ms / 1000.0 > args.timeout:
                timed_out = True
                Cancel.requested = True
            if Cancel.requested and terminated_at is None:
                terminated_at = now
                _kill_group(proc, signal.SIGTERM)
            if terminated_at is not None and not killed and now - terminated_at > args.grace:
                killed = True
                _kill_group(proc, signal.SIGKILL)
        # The command's own children may outlive it; stop what is left of the group when we cancelled.
        if Cancel.requested:
            _kill_group(proc, signal.SIGKILL)
    finally:
        out.close()
        err.close()

    ended_ms = int(time.time() * 1000)
    code = proc.returncode
    exit_code = code if code >= 0 else 128 - code  # killed by signal N reports 128 + N
    fields = {"exit_code": exit_code, "ended_at": now_iso(ended_ms), "duration_ms": max(0, ended_ms - started_ms),
              "timed_out": timed_out, "cancelled": bool(Cancel.requested and not timed_out)}
    if code < 0:
        fields["signal"] = -code
    fields["stdout_hash"] = hash_file(stdout_path)
    fields["stderr_hash"] = hash_file(stderr_path)
    fields["stdout_bytes"] = os.path.getsize(stdout_path)
    fields["stderr_bytes"] = os.path.getsize(stderr_path)
    hashes = hash_files([p for _, p in artifacts], root, started_ms)
    fields["file_hashes"] = dict((i, hashes[p]) for i, p in artifacts if hashes[p])
    fields["not_written"] = [i for i, p in artifacts if not hashes[p]]
    if fields["cancelled"]:
        state = "cancelled"
    elif code == 0 and not timed_out:
        state = "finished"
    else:
        state = "failed"
    status.move(state, **fields)
    if state == "cancelled":
        return 143 if Cancel.signal in (None, signal.SIGTERM) else 128 + Cancel.signal
    return 0 if state == "finished" else (exit_code or 1)


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    command = []
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1:]
    p = argparse.ArgumentParser(prog="acadus_helper.py", description="Run a command and record its status, or hash files.")
    p.add_argument("--hash-files", action="store_true", help="print the hash of each PATH as JSON and exit")
    p.add_argument("--since-ms", type=int, help="with --hash-files: only files modified at or after this time (epoch ms)")
    p.add_argument("--run-dir", help="the folder for status.json, stdout.log, and stderr.log")
    p.add_argument("--cwd", help="the command's working directory")
    p.add_argument("--root", help="the folder that artifact and hashed paths are relative to (default: --cwd or here)")
    p.add_argument("--env", action="append", help="K=V added to the command's environment (repeatable)")
    p.add_argument("--artifact", action="append", help="ID=PATH of an output to hash if the run wrote it (repeatable)")
    p.add_argument("--timeout", type=float, help="seconds before the command is stopped and recorded as timed out")
    p.add_argument("--grace", type=float, default=10.0, help="seconds between SIGTERM and SIGKILL (default 10)")
    p.add_argument("--detach", action="store_true", help="run in the background in a new session and print {\"helper_pid\": N}")
    p.add_argument("paths", nargs="*")
    args = p.parse_args(argv)
    if args.hash_files:
        json.dump(hash_files(args.paths, args.root, args.since_ms), sys.stdout, ensure_ascii=False)
        sys.stdout.write("\n")
        return 0
    if not args.run_dir or not command or args.paths:
        p.error("a run needs --run-dir and a command after --")
    if args.detach:
        sys.stdout.flush()
        pid = detach()
        if pid is not None:
            if not pid:
                sys.stderr.write("acadus-helper: could not detach\n")
                return 1
            sys.stdout.write(json.dumps({"helper_pid": pid}) + "\n")
            return 0
    try:
        return run(args, command)
    finally:
        ready()  # a run that ended before it started still lets the starter go


if __name__ == "__main__":
    sys.exit(main())
