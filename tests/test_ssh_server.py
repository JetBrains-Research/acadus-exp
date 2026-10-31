"""Tests against a real sshd (marker `ssh`): the CI job starts one in a container, see `tests/sshd/` and `.github/workflows/ci.yml`.

They run when `ACADUS_EXP_SSH_ALIAS` names an alias in `~/.ssh/config` for that server (user with `python3`, `rsync`,
and `git` installed); `ACADUS_EXP_SSH_BASE` is the work area on it (default `~/acadus-tests`). Without the variable they are skipped.
"""
import os
from pathlib import Path

import pytest

import remote_scenarios as sc
import remote_ssh
from acadus_exp import runs
from acadus_exp.compute import HostSpec
from acadus_exp.errors import ExpError  # noqa: F401
from acadus_exp.hosts import ssh as sshmod
from acadus_exp.hosts.ssh import SshHost
from acadus_exp.interfaces import HostError, HostPath

ALIAS = os.environ.get("ACADUS_EXP_SSH_ALIAS")
pytestmark = [pytest.mark.ssh, pytest.mark.skipif(not ALIAS, reason="ACADUS_EXP_SSH_ALIAS is not set")]
BASE = os.environ.get("ACADUS_EXP_SSH_BASE", "~/acadus-tests")


@pytest.fixture
def remote(exp, monkeypatch):
    r = remote_ssh.make_remote(exp, monkeypatch, ALIAS, BASE)
    yield r
    r.cleanup()
    runs._HOSTS.clear()


@pytest.fixture
def host(remote):
    return remote.host


def test_run_quotes_arguments_and_paths(host, remote):
    odd = f"{remote.scratch}/it's a dir"
    host.run(["mkdir", "-p", odd])
    res = host.run(["sh", "-c", 'printf "%s|%s|%s" "$1" "$2" "$(pwd)"', "sh", "a b;c", "$HOME"], cwd=odd)
    assert res.stdout == f"a b;c|$HOME|{odd}"
    home = host.run(["sh", "-c", 'printf %s "$HOME"']).stdout
    assert host.run(["pwd"], cwd="~/").stdout.strip() == home
    assert host.run(["sh", "-c", 'printf %s "$1"', "sh", HostPath("$HOME/x y")]).stdout == f"{home}/x y"


def test_environment_values_never_show_in_the_remote_process_list(host):
    secret = "hunter2-" + "x" * 8
    code = ("import subprocess; out = subprocess.check_output(['ps', '-eo', 'args']).decode(); "
            "print('hun' + 'ter2' in out)")
    res = host.run(["python3", "-c", code], env={"MY_SECRET": secret})
    assert res.stdout.strip() == "False"
    res = host.run(["sh", "-c", 'printf %s "$MY_SECRET"; cat'], env={"MY_SECRET": secret}, stdin="rest")
    assert res.stdout == secret + "rest"


def test_exists_read_range_and_resolve(host, remote):
    path = f"{remote.scratch}/log file.txt"
    host.run(["sh", "-c", 'printf 0123456789 > "$1"', "sh", path])
    assert host.exists(path) and not host.exists(path + ".no")
    assert host.read_range(path, 3, 4) == b"3456" and host.read_range(path) == b"0123456789" and host.read_range(path + ".no") is None
    assert host.resolve("~/x").startswith("/")


def test_put_and_get_folders_with_odd_names_and_excludes(host, remote, tmp_path):
    src = tmp_path / "src dir"
    (src / "sub dir").mkdir(parents=True)
    (src / "sub dir" / "it's $a.txt").write_text("one")  # a file name is never expanded
    (src / "sub dir" / "it's b.txt").write_text("one")
    (src / "skip.pyc").write_text("x")
    (src / "keep.txt").write_text("two")
    target = f"{remote.scratch}/copy of it"
    host.put(src, target, exclude=["*.pyc"])
    listing = host.run(["find", ".", "-type", "f"], cwd=target).stdout.split("\n")
    assert "./sub dir/it's $a.txt" in listing and "./keep.txt" in listing and "./skip.pyc" not in listing
    out = tmp_path / "back"
    host.get(target, out)
    assert (out / "sub dir" / "it's $a.txt").read_text() == "one"
    single = tmp_path / "got file.txt"
    host.get(f"{target}/sub dir/it's b.txt", single)
    assert single.read_text() == "one"
    host.put(single, f"{remote.scratch}/up/new name.txt")
    assert host.exists(f"{remote.scratch}/up/new name.txt")
    with pytest.raises(HostError):
        host.get(f"{target}/absent", tmp_path / "nothing")


def test_scp_stands_in_when_rsync_is_off(host, remote, tmp_path, monkeypatch):
    monkeypatch.setenv("ACADUS_EXP_NO_RSYNC", "1")
    src = tmp_path / "s"
    (src / "d").mkdir(parents=True)
    (src / "d" / "a b.txt").write_text("payload")
    (src / "x.pyc").write_text("no")
    host.put(src, f"{remote.scratch}/viascp", exclude=["*.pyc"])
    assert host.exists(f"{remote.scratch}/viascp/d/a b.txt") and not host.exists(f"{remote.scratch}/viascp/x.pyc")
    host.get(f"{remote.scratch}/viascp/d/a b.txt", tmp_path / "back.txt")
    assert (tmp_path / "back.txt").read_text() == "payload"
    assert any("scp" in w for w in host.warnings)


def test_an_unknown_host_and_a_refused_account_have_codes(remote):
    with pytest.raises(HostError) as e:
        SshHost(HostSpec("ssh", "acadus-no-such-host-xyz")).run(["true"])
    assert e.value.code == "host-unreachable"
    with pytest.raises(HostError) as e:
        SshHost(HostSpec("ssh", ALIAS, "no-such-account-xyz")).run(["true"])
    assert e.value.code == "auth-failed" and "BatchMode" in str(e.value)
    assert sshmod.classify("x") is None


def test_the_control_connection_is_shared(host):
    host.run(["true"])
    control = Path(host._dir) / "c"
    assert control.exists()
    pid = host.run(["sh", "-c", "echo $PPID"]).stdout
    assert pid.strip().isdigit()


def test_full_run(exp, remote, capsys, monkeypatch):
    sc.full_run(exp, remote, capsys, monkeypatch)


def test_hard_links(exp, remote, capsys, monkeypatch):
    sc.hard_links(exp, remote, capsys, monkeypatch)


def test_detach_then_status(exp, remote, capsys):
    sc.detach_then_status(exp, remote, capsys)


def test_cancel(exp, remote, capsys):
    sc.cancel(exp, remote, capsys)


def test_data_mapping(exp, remote, capsys):
    sc.data_mapping(exp, remote, capsys)


def test_unreachable(exp, remote, capsys):
    sc.unreachable(exp, remote, capsys)


def test_a_project_folder_with_spaces(exp, remote, capsys, monkeypatch, tmp_path):
    """The project folder's name is part of the run directory on the host."""
    spaced = tmp_path / "my proj"
    (spaced / ".acadus").mkdir(parents=True)
    monkeypatch.setenv("ACADUS_PROJECT_ROOT", str(spaced))
    p = type(exp)(spaced)
    sc.setup_project(p, remote)  # writes the target into the original project
    p.compute((exp.root / ".acadus" / "compute.yaml").read_text())
    p.commit_all()
    code, out = sc.cli_json(capsys, "run", "rp", "--target", "rt")
    assert code == 0 and out["state"] == "finished", out
    assert "/my proj/" in p.record(out["run_id"])["cwd"]


def test_targets_check(exp, remote, capsys):
    sc.setup_project(exp, remote, dirty=False)
    code, out = sc.cli_json(capsys, "targets", "check", "rt")
    names = {c["check"]: c["status"] for c in out["checks"]}
    assert code == 0 and names["connection"] == "ok" and names["helper-python"] == "ok" and names["rsync"] == "ok" and names["workdir"] == "ok"
