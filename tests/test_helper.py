import json
import os
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from _fixtures import cases, materialize

from acadus_exp import fingerprint as fp

HELPER = Path(__file__).resolve().parents[1] / "src" / "acadus_exp" / "helper" / "acadus_helper.py"
FINGERPRINT = cases("fingerprint")


def old_pythons():
    """The interpreters to run the helper under: this one, plus 3.8 (or the oldest found) when present."""
    found = {sys.executable}
    extra = os.environ.get("ACADUS_HELPER_PYTHONS")
    if extra:
        found.update(p for p in extra.split(os.pathsep) if p)
    for name in ("python3.8", "python3.9"):
        path = shutil.which(name)
        if path:
            found.add(path)
    uv = shutil.which("uv")
    if uv:
        r = subprocess.run([uv, "python", "find", "--no-project", "3.8"], capture_output=True, text=True)
        if r.returncode == 0 and r.stdout.strip():
            found.add(r.stdout.strip())
    return sorted(found)


PYTHONS = old_pythons()


@pytest.fixture(params=PYTHONS, ids=[Path(p).parent.parent.name or p for p in PYTHONS])
def py(request):
    return request.param


def helper(py, *args, cwd=None, **kw):
    return subprocess.run([py, str(HELPER), *args], cwd=cwd, capture_output=True, text=True, **kw)


def status(run_dir):
    return json.loads((Path(run_dir) / "status.json").read_text())


def test_runs_a_command_and_records_it(py, tmp_path):
    r = helper(py, "--run-dir", "run", "--cwd", str(tmp_path), "--root", str(tmp_path), "--env", "GREETING=hi there",
               "--artifact", "out=out/o.txt", "--artifact", "ghost=out/ghost.txt", "--",
               sys.executable, "-c", "import os,sys;print(os.environ['GREETING']);print('e',file=sys.stderr);os.makedirs('out',exist_ok=True);open('out/o.txt','w').write('data')",
               cwd=tmp_path)
    assert r.returncode == 0, r.stderr
    s = status(tmp_path / "run")
    assert s["state"] == "finished" and s["exit_code"] == 0
    assert [h["state"] for h in s["state_history"]] == ["running", "finished"]
    assert s["pid"] > 0 and s["started_at"].endswith("Z") and s["ended_at"] >= s["started_at"]
    assert (tmp_path / "run" / "stdout.log").read_text() == "hi there\n"
    assert s["stdout_hash"] == fp.sha256_bytes(b"hi there\n") and s["stderr_hash"] == fp.sha256_bytes(b"e\n")
    assert s["file_hashes"] == {"out": fp.sha256_bytes(b"data")} and s["not_written"] == ["ghost"]
    assert (s["stdout_bytes"], s["stderr_bytes"]) == (9, 2)
    assert s["cancelled"] is False and s["timed_out"] is False


def test_failure_records_the_exit_code(py, tmp_path):
    r = helper(py, "--run-dir", str(tmp_path / "r"), "--", sys.executable, "-c", "raise SystemExit(3)")
    assert r.returncode == 3
    s = status(tmp_path / "r")
    assert (s["state"], s["exit_code"]) == ("failed", 3)


def test_command_that_cannot_start(py, tmp_path):
    r = helper(py, "--run-dir", str(tmp_path / "r"), "--", str(tmp_path / "no-such-binary"))
    assert r.returncode == 127
    s = status(tmp_path / "r")
    assert s["state"] == "failed" and s["exit_code"] == 127 and "error" in s
    assert [h["state"] for h in s["state_history"]] == ["failed"]


def test_status_is_running_while_the_command_runs(py, tmp_path):
    p = subprocess.Popen([py, str(HELPER), "--run-dir", str(tmp_path / "r"), "--", sys.executable, "-c", "import time;time.sleep(30)"])
    try:
        deadline = time.time() + 60
        while time.time() < deadline and not (tmp_path / "r" / "status.json").exists():
            time.sleep(0.05)
        s = status(tmp_path / "r")
        assert s["state"] == "running" and s["pid"] != p.pid and "exit_code" not in s
        os.kill(s["pid"], 0)  # the command is alive
    finally:
        p.send_signal(signal.SIGTERM)
        p.wait(timeout=60)


@pytest.mark.parametrize("sig", [signal.SIGTERM, signal.SIGINT])
def test_signal_stops_the_process_group_and_records_cancelled(py, tmp_path, sig):
    marker = tmp_path / "child.pid"
    code = f"import os,subprocess,sys,time;c=subprocess.Popen([sys.executable,'-c','import time;time.sleep(60)']);open({str(marker)!r},'w').write(str(c.pid));time.sleep(60)"
    p = subprocess.Popen([py, str(HELPER), "--run-dir", str(tmp_path / "r"), "--grace", "2", "--", sys.executable, "-c", code])
    deadline = time.time() + 60
    while time.time() < deadline and not (marker.exists() and marker.read_text().strip()):  # the file is created before its content
        time.sleep(0.05)
    assert marker.read_text().strip()
    grandchild = int(marker.read_text())
    while time.time() < deadline and not (tmp_path / "r" / "status.json").exists():  # the helper records `running` after it started the command
        time.sleep(0.05)
    p.send_signal(sig)
    assert p.wait(timeout=60) != 0
    s = status(tmp_path / "r")
    assert s["state"] == "cancelled" and s["cancelled"] is True
    assert [h["state"] for h in s["state_history"]] == ["running", "cancelled"]
    deadline = time.time() + 20
    while time.time() < deadline:
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        time.sleep(0.05)
    with pytest.raises(ProcessLookupError):
        os.kill(grandchild, 0)


def test_stubborn_command_is_killed_after_the_grace_period(py, tmp_path):
    code = "import signal,time;signal.signal(signal.SIGTERM,signal.SIG_IGN);print('ready',flush=True);time.sleep(60)"
    p = subprocess.Popen([py, str(HELPER), "--run-dir", str(tmp_path / "r"), "--grace", "1", "--", sys.executable, "-c", code])
    deadline = time.time() + 30
    log = tmp_path / "r" / "stdout.log"
    while time.time() < deadline and not (log.exists() and "ready" in log.read_text()):
        time.sleep(0.05)  # "ready" is printed after the command ignores SIGTERM
    assert "ready" in log.read_text()
    p.send_signal(signal.SIGTERM)
    p.wait(timeout=60)
    s = status(tmp_path / "r")
    assert s["state"] == "cancelled" and s.get("signal") == signal.SIGKILL


def test_timeout_is_a_failed_run_that_timed_out(py, tmp_path):
    r = helper(py, "--run-dir", str(tmp_path / "r"), "--timeout", "0.5", "--grace", "1", "--", sys.executable, "-c", "import time;time.sleep(30)")
    assert r.returncode != 0
    s = status(tmp_path / "r")
    assert (s["state"], s["timed_out"], s["cancelled"]) == ("failed", True, False)


def test_only_files_written_since_the_start_are_hashed(py, tmp_path):
    old = tmp_path / "old.txt"
    old.write_text("old")
    os.utime(old, (1_000_000, 1_000_000))
    r = helper(py, "--run-dir", str(tmp_path / "r"), "--root", str(tmp_path), "--artifact", "old=old.txt", "--artifact", "new=new.txt",
               "--", sys.executable, "-c", f"open({str(tmp_path / 'new.txt')!r},'w').write('n')")
    assert r.returncode == 0
    s = status(tmp_path / "r")
    assert s["file_hashes"] == {"new": fp.sha256_bytes(b"n")} and s["not_written"] == ["old"]


def test_bad_arguments(py, tmp_path):
    assert helper(py, "--run-dir", str(tmp_path / "r")).returncode == 2
    assert helper(py, "--run-dir", str(tmp_path / "r"), "--env", "NOEQUALS", "--", "true").returncode == 2
    assert helper(py, "--run-dir", str(tmp_path / "r"), "--artifact", "x", "--", "true").returncode == 2


def test_status_file_is_replaced_atomically(py, tmp_path):
    helper(py, "--run-dir", str(tmp_path / "r"), "--", sys.executable, "-c", "pass")
    assert sorted(p.name for p in (tmp_path / "r").iterdir()) == ["status.json", "stderr.log", "stdout.log"]


# --hash-files, and parity with the reference implementation --------------------------------------

def test_hash_files_mode(py, tmp_path):
    (tmp_path / "a.bin").write_bytes(bytes(range(256)) * 5000)
    (tmp_path / "d").mkdir()
    r = helper(py, "--hash-files", "--root", str(tmp_path), "a.bin", "d", "missing")
    assert json.loads(r.stdout) == {"a.bin": fp.hash_file(tmp_path / "a.bin"), "d": None, "missing": None}


def test_hash_files_since(py, tmp_path):
    f = tmp_path / "f"
    f.write_text("x")
    os.utime(f, ns=(2_000_000_000, 2_000_000_000))
    assert json.loads(helper(py, "--hash-files", "--root", str(tmp_path), "--since-ms", "3000", "f").stdout) == {"f": None}
    assert json.loads(helper(py, "--hash-files", "--root", str(tmp_path), "--since-ms", "2000", "f").stdout)["f"] == fp.sha256_bytes(b"x")


def test_hash_files_follows_symlinks_and_chunks(py, tmp_path):
    (tmp_path / "real").write_bytes(b"z" * 3_000_000)  # more than two 1 MiB chunks
    (tmp_path / "link").symlink_to(tmp_path / "real")
    out = json.loads(helper(py, "--hash-files", "--root", str(tmp_path), "link").stdout)
    assert out["link"] == fp.hash_file(tmp_path / "real")


@pytest.mark.parametrize("case", [c for c in FINGERPRINT if c["producer"]["artifacts"]], ids=lambda c: c["name"])
def test_helper_hashes_match_the_fixtures(py, case, tmp_path):
    materialize(tmp_path, case["files"], case["dirs"])
    arts = case["producer"]["artifacts"]
    out = json.loads(helper(py, "--hash-files", "--root", str(tmp_path), *[a["path"] for a in arts]).stdout)
    for a in arts:
        if a["kind"] == "value" and a.get("selector"):
            # value hashing happens on the client; the helper's hash is of the file
            expected = fp.hash_file(tmp_path / a["path"]) if (tmp_path / a["path"]).is_file() else None
        else:
            expected = case["expect"]["outputs_hash"][a["id"]]
        assert out[a["path"]] == expected


def test_helper_is_old_python_clean():
    import ast
    tree = ast.parse(HELPER.read_text(), feature_version=(3, 8))
    text = HELPER.read_text()
    assert "from __future__" not in text and "match " not in text
    for node in ast.walk(tree):
        assert not isinstance(node, ast.AnnAssign)


WAIT_FOR_GO = "import os,time\nwhile not os.path.exists('go'):\n    time.sleep(0.02)\nopen('done','w').write('x')\n"


def test_detach_returns_the_pid_at_once_and_the_run_goes_on(py, tmp_path):
    r = helper(py, "--run-dir", "run", "--cwd", str(tmp_path), "--detach", "--", sys.executable, "-c", WAIT_FOR_GO, cwd=tmp_path, timeout=60)
    assert r.returncode == 0, r.stderr
    pid = json.loads(r.stdout.strip().splitlines()[-1])["helper_pid"]
    assert pid != os.getpid()
    os.kill(pid, 0)  # alive after the starter has exited
    # the pid is printed only once the run is recorded, so no polling is needed for the first state
    first = status(tmp_path / "run")
    assert first["state"] == "running" and first["helper_pid"] == pid
    assert not (tmp_path / "done").exists()  # the command waits for the file `go`
    (tmp_path / "go").write_text("")
    deadline = time.time() + 60
    while time.time() < deadline and not (tmp_path / "done").exists():
        time.sleep(0.05)
    assert (tmp_path / "done").exists()
    deadline = time.time() + 60
    while time.time() < deadline and status(tmp_path / "run")["state"] == "running":
        time.sleep(0.05)
    assert status(tmp_path / "run")["state"] == "finished"
    assert status(tmp_path / "run")["helper_pid"] == pid


def test_detach_closes_the_standard_streams(py, tmp_path):
    """A caller that reads the pipes to the end must not wait for the run: the command here ends only when the test says so."""
    r = helper(py, "--run-dir", "run", "--cwd", str(tmp_path), "--detach", "--", sys.executable, "-c", WAIT_FOR_GO, cwd=tmp_path, timeout=60)
    assert r.returncode == 0 and not (tmp_path / "done").exists()
    pid = json.loads(r.stdout.strip().splitlines()[-1])["helper_pid"]
    os.kill(pid, signal.SIGTERM)
    deadline = time.time() + 60
    while time.time() < deadline and status(tmp_path / "run")["state"] == "running":
        time.sleep(0.05)
    assert status(tmp_path / "run")["state"] == "cancelled"  # the handler was in place when the pid was printed
