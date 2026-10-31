import os
import sys
import time

import pytest

from acadus_exp.compute import HostSpec
from acadus_exp.hosts.local import LocalHost
from acadus_exp.interfaces import Host, HostError, HostTimeout


@pytest.fixture
def host():
    return LocalHost(HostSpec("local"))


def test_it_is_a_host(host):
    assert isinstance(host, Host) and host.kind == "local" and host.api_version == 1


def test_run_returns_output_and_the_exit_code(host, tmp_path):
    r = host.run([sys.executable, "-c", "import sys;print('out');print('err',file=sys.stderr);sys.exit(3)"], cwd=str(tmp_path))
    assert (r.returncode, r.stdout.strip(), r.stderr.strip()) == (3, "out", "err")


def test_run_adds_env_and_feeds_stdin(host):
    r = host.run([sys.executable, "-c", "import os,sys;print(os.environ['X_ACADUS']+sys.stdin.read())"], env={"X_ACADUS": "a"}, stdin="b")
    assert r.stdout.strip() == "ab"


def test_run_expands_the_working_directory(host, tmp_path, monkeypatch):
    monkeypatch.setenv("WORK_ACADUS", str(tmp_path))
    r = host.run([sys.executable, "-c", "import os;print(os.getcwd())"], cwd="$WORK_ACADUS")
    assert os.path.samefile(r.stdout.strip(), tmp_path)


def test_a_command_that_cannot_start_is_a_host_error(host):
    with pytest.raises(HostError, match="cannot start"):
        host.run(["/no/such/program"])
    with pytest.raises(HostError):
        host.run([sys.executable, "-c", "0"], cwd="/no/such/folder")


def test_timeout_stops_the_process_group(host, tmp_path):
    marker = tmp_path / "child-alive"
    code = f"import subprocess,sys,time;subprocess.Popen([sys.executable,'-c','import time;time.sleep(30)']);open({str(marker)!r},'w');time.sleep(30)"
    start = time.monotonic()
    with pytest.raises(HostTimeout):
        host.run([sys.executable, "-c", code], timeout=5)  # long enough for a loaded machine to start both processes
    assert time.monotonic() - start < 60 and marker.exists()


def test_put_and_get_a_file(host, tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("x")
    host.put(src, str(tmp_path / "deep" / "er" / "b.txt"))
    assert (tmp_path / "deep" / "er" / "b.txt").read_text() == "x"
    host.get(str(tmp_path / "deep" / "er" / "b.txt"), tmp_path / "out" / "c.txt")
    assert (tmp_path / "out" / "c.txt").read_text() == "x"


def test_put_a_folder_copies_its_content_with_excludes(host, tmp_path):
    src = tmp_path / "src"
    (src / "pkg" / "__pycache__").mkdir(parents=True)
    (src / "pkg" / "a.py").write_text("a")
    (src / "pkg" / "__pycache__" / "a.pyc").write_text("c")
    (src / ".git").mkdir()
    (src / ".git" / "HEAD").write_text("h")
    (src / "data").mkdir()
    (src / "data" / "big.bin").write_text("b")
    (src / "keep.txt").write_text("k")
    (src / "skip.log").write_text("l")
    host.put(src, str(tmp_path / "dst"), exclude=[".git/", "__pycache__", "*.log", "/data"])
    names = sorted(str(p.relative_to(tmp_path / "dst")) for p in (tmp_path / "dst").rglob("*"))
    assert names == ["keep.txt", "pkg", "pkg/a.py"]


def test_put_delete_removes_files_the_source_lacks(host, tmp_path):
    src, dst = tmp_path / "src", tmp_path / "dst"
    src.mkdir()
    (src / "a").write_text("1")
    dst.mkdir()
    (dst / "stale").write_text("0")
    (dst / "old").mkdir()
    (dst / "old" / "f").write_text("0")
    host.put(src, str(dst), delete=True)
    assert sorted(p.name for p in dst.rglob("*")) == ["a"]
    host.put(src, str(dst), delete=True)  # idempotent
    assert (dst / "a").read_text() == "1"


def test_get_a_missing_path_is_a_host_error_and_a_folder_is_copied(host, tmp_path):
    with pytest.raises(HostError, match="does not exist"):
        host.get(str(tmp_path / "nope"), tmp_path / "x")
    (tmp_path / "d").mkdir()
    (tmp_path / "d" / "f").write_text("1")
    host.get(str(tmp_path / "d"), tmp_path / "copy")
    assert (tmp_path / "copy" / "f").read_text() == "1"
    host.get(str(tmp_path / "d"), tmp_path / "copy")  # replaces what is there


def test_exists_expands_variables(host, tmp_path, monkeypatch):
    monkeypatch.setenv("D_ACADUS", str(tmp_path))
    (tmp_path / "f").write_text("")
    assert host.exists("$D_ACADUS/f") and not host.exists("$D_ACADUS/g")


def test_read_range(host, tmp_path):
    (tmp_path / "f").write_bytes(b"0123456789")
    assert host.read_range(str(tmp_path / "f"), 3, 4) == b"3456"
    assert host.read_range(str(tmp_path / "f"), 8) == b"89"
    assert host.read_range(str(tmp_path / "none")) is None
