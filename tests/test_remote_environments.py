"""Environments and target settings on a remote host (a `fakehost.FakeSsh` that runs on this machine)."""
import os
import shutil
import stat
from pathlib import Path

import pytest

import fakehost
from acadus_exp.compute import EnvSpec, Target
from acadus_exp.environments.bare import BareEnvironment
from acadus_exp.environments.conda import CondaEnvironment
from acadus_exp.environments.container import ContainerEnvironment
from acadus_exp.environments.uv import UvEnvironment
from acadus_exp.environments.venv import VenvEnvironment
from acadus_exp.interfaces import Command, HostPath
from test_compute import errs, one


@pytest.fixture
def host():
    return fakehost.FakeSsh()


def env(cls, host, tmp_path, **options):
    e = cls(EnvSpec(cls.kind, options), host)
    e.code_dir = str(tmp_path)
    return e


# Settings ------------------------------------------------------------------------------------

def test_sync_exclude_and_helper_python_are_target_settings():
    cfg, entry = one("""
        host: {ssh: box}
        workdir: /w
        helper_python: /opt/py/bin/python3.11
        sync: {exclude: ["big/", "*.ckpt"]}
        env: {kind: uv, exe: ~/.local/bin/uv}
    """)
    t = entry.target
    assert t.sync_exclude == ("big/", "*.ckpt") and t.helper_python == "/opt/py/bin/python3.11"
    assert t.env.options["exe"] == "~/.local/bin/uv"
    assert Target.from_dict(t.to_dict()) == t  # a job file keeps them


@pytest.mark.parametrize("snippet,word", [
    ("sync: nope", "mapping"),
    ("sync: {exclude: big}", "list of non-empty strings"),
    ("sync: {glob: [x]}", "glob"),
    ("helper_python: 'python 3'", "without spaces"),
])
def test_bad_sync_and_helper_settings_are_errors(snippet, word):
    cfg, entry = one(f"host: {{ssh: box}}\nworkdir: /w\n{snippet}\n")
    assert any(word in m for m in errs(cfg, "t"))


def test_sync_has_no_effect_with_shared_code():
    cfg, entry = one("host: {ssh: box}\nworkdir: /w\ncode: shared\nshared_acknowledged: true\nsync: {exclude: [x]}\n")
    assert any("no effect" in p.message for p in entry.problems)


# bare, venv, uv ------------------------------------------------------------------------------

def test_venv_on_a_remote_host_extends_path_in_the_shell_not_with_a_local_value(host, tmp_path):
    e = env(VenvEnvironment, host, tmp_path, path="~/envs/my env")
    assert isinstance(e.path, HostPath) and isinstance(e.project_python(), HostPath)
    (Path(os.path.expanduser("~")) / "x").exists  # noqa: B018  (the path is not touched by wrap)
    e.host = type("H", (), {"kind": "ssh", "exists": staticmethod(lambda p: True)})()
    w = e.wrap(Command(("python", "x.py")), run_dir="/r")
    assert w.env == {} and len(w.prelude) == 2
    assert w.prelude[0].startswith("export VIRTUAL_ENV=~/") and '/bin:$PATH"' in w.prelude[1]


def test_venv_prelude_runs_in_bash_with_spaces_in_the_path(host, tmp_path):
    import subprocess
    venv = tmp_path / "my env"
    (venv / "bin").mkdir(parents=True)
    e = env(VenvEnvironment, host, tmp_path, path=str(venv))
    e.host = type("H", (), {"kind": "ssh", "exists": staticmethod(lambda p: True)})()
    w = e.wrap(Command(("python",)), run_dir="/r")
    out = subprocess.run(["bash", "-c", "\n".join(w.prelude) + '\nprintf "%s\\n%s" "$VIRTUAL_ENV" "${PATH%%:*}"'], capture_output=True, text=True).stdout
    assert out.splitlines() == [str(venv), f"{venv}/bin"]


def test_a_relative_path_on_a_remote_host_resolves_against_the_code_directory(host, tmp_path):
    e = env(UvEnvironment, host, tmp_path, project="sub")
    assert e.project_dir == f"{tmp_path}/sub"


def make_uv(directory: Path) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    exe = directory / "uv"
    exe.write_text("#!/bin/sh\n[ \"$1\" = --version ] && echo 'uv 9.9.9'\nexit 0\n")
    exe.chmod(exe.stat().st_mode | stat.S_IXUSR)
    return exe


def test_uv_is_found_in_the_usual_install_folder_when_it_is_not_on_path(host, tmp_path, monkeypatch):
    home = tmp_path / "home"
    make_uv(home / ".local" / "bin")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    if shutil.which("uv"):
        pytest.skip("uv is on the minimal PATH of this machine")
    e = env(UvEnvironment, host, tmp_path)
    exe = e.uv_exe()
    assert isinstance(exe, HostPath) and str(exe) == "~/.local/bin/uv"
    assert e.wrap(Command(("python", "x.py")), run_dir="/r").argv[:2] == (exe, "run")
    assert e.check()[0]["message"] == "uv 9.9.9"


def test_the_uv_exe_setting_is_used_as_given(host, tmp_path, monkeypatch):
    home = tmp_path / "home"
    make_uv(home / "tools")
    monkeypatch.setenv("HOME", str(home))
    e = env(UvEnvironment, host, tmp_path, exe="~/tools/uv")
    assert str(e.uv_exe()) == "~/tools/uv" and e.check()[0]["status"] == "ok"


def test_bare_interpreter_with_a_home_path_is_expanded_by_the_host(host, tmp_path):
    e = env(BareEnvironment, host, tmp_path, interpreter="~/py/bin/python3")
    assert isinstance(e.interpreter, HostPath)


# conda and containers ------------------------------------------------------------------------

def test_conda_is_found_in_a_usual_install_folder_on_a_remote_host(host, tmp_path, monkeypatch):
    home = tmp_path / "home"
    exe = home / "miniforge3" / "bin" / "conda"
    exe.parent.mkdir(parents=True)
    exe.write_text("#!/bin/sh\necho 'conda 1.0'\n")
    exe.chmod(0o755)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    if shutil.which("conda"):
        pytest.skip("conda is on PATH")
    e = env(CondaEnvironment, host, tmp_path, name="base")
    assert str(e.find_exe()) == "~/miniforge3/bin/conda"
    e2 = env(CondaEnvironment, host, tmp_path, name="base", exe="~/elsewhere/conda")
    assert str(e2.find_exe()) == "~/elsewhere/conda" and isinstance(e2.find_exe(), HostPath)


def test_a_container_mount_with_a_home_path_is_expanded_on_the_host_not_here(host, tmp_path, monkeypatch):
    home = tmp_path / "home"
    (home / "data").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    e = env(ContainerEnvironment, host, tmp_path / "code", mounts=["~/data:/data:ro"], image="x")
    e.kind, e.tool = "docker", "docker"
    e.code_dir = str(tmp_path / "code")
    e.data_mounts = (f"{home}/big:{home}/big:ro",)
    argv = e.wrap(Command(("python", "x.py")), run_dir=str(tmp_path / "run")).argv
    assert f"{home}/data:/data:ro" in argv and f"{home}/big:{home}/big:ro" in argv
    assert not any(a.startswith("~") for a in argv)
