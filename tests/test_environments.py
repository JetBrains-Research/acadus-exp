import os
import shutil
import subprocess
import sys

import pytest

from acadus_exp import fingerprint
from acadus_exp.compute import EnvSpec, HostSpec
from acadus_exp.environments.bare import BareEnvironment
from acadus_exp.environments.uv import UvEnvironment
from acadus_exp.environments.venv import VenvEnvironment
from acadus_exp.hosts.local import LocalHost
from acadus_exp.interfaces import AcadusExpPluginError, Command, Environment
from acadus_exp.runs import identity_record

HOST = LocalHost(HostSpec("local"))
VERSION = ".".join(map(str, sys.version_info[:3]))
UV = shutil.which("uv")


def env(cls, tmp_path, **options):
    e = cls(EnvSpec(cls.kind, options), HOST)
    e.code_dir = str(tmp_path)
    return e


def test_bare_wraps_nothing_and_uses_python3_by_default(tmp_path):
    e = env(BareEnvironment, tmp_path)
    assert isinstance(e, Environment) and e.project_python() == "python3"
    w = e.wrap(Command(("python3", "x.py")), run_dir="/r")
    assert w.argv == ("python3", "x.py") and w.prelude == () and not w.env


def test_bare_identity_is_the_interpreter_version(tmp_path):
    e = env(BareEnvironment, tmp_path, interpreter=sys.executable)
    ident = e.identity()
    assert ident["interpreter_version"] == VERSION and ident["lockfile_hash"] is None
    assert identity_record("bare", ident)["identity"] == f"python={VERSION}"
    assert e.check()[0]["status"] == "ok"


def test_bare_with_a_missing_interpreter_reports_a_problem(tmp_path):
    e = env(BareEnvironment, tmp_path, interpreter="/no/such/python")
    ident = e.identity()
    assert ident["interpreter_version"] is None and "does not run" in ident["problem"]
    rec = identity_record("bare", ident)
    assert rec["identity"] == "python=unknown" and "problem" in rec["details"]
    assert fingerprint.environment_part(rec).endswith("bare;python=unknown")
    assert e.check()[0]["status"] == "failed"


@pytest.fixture(scope="module")
def venv_path(tmp_path_factory):
    path = tmp_path_factory.mktemp("v") / "venv"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(path)], check=True, capture_output=True)
    return path


def test_venv_uses_its_own_interpreter_and_puts_it_on_path(tmp_path, venv_path):
    e = env(VenvEnvironment, tmp_path, path=str(venv_path))
    assert e.project_python() == f"{venv_path}/bin/python"
    w = e.wrap(Command((e.project_python(), "x.py")), run_dir="/r")
    assert w.env["VIRTUAL_ENV"] == str(venv_path) and w.env["PATH"].startswith(f"{venv_path}/bin{os.pathsep}")
    ident = e.identity()
    assert ident["interpreter_version"] == VERSION
    assert e.check()[0]["status"] == "ok"


def test_venv_identity_hashes_the_requirements_when_pip_cannot_freeze(tmp_path, venv_path, monkeypatch):
    (tmp_path / "req.txt").write_text("numpy==2.0\n")
    monkeypatch.setenv("PATH", "/nonexistent")  # no `uv pip freeze` either; the venv has no pip
    e = env(VenvEnvironment, tmp_path, path=str(venv_path), requirements="req.txt")
    ident = e.identity()
    assert ident["lockfile_hash"] == fingerprint.hash_file(tmp_path / "req.txt")
    assert ident["lock_source"].startswith("requirements file")


def test_venv_relative_path_resolves_against_the_code_dir(tmp_path):
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(tmp_path / ".venv")], check=True, capture_output=True)
    e = env(VenvEnvironment, tmp_path, path=".venv")
    assert e.project_python() == f"{tmp_path}/.venv/bin/python" and e.identity()["interpreter_version"] == VERSION


def test_venv_missing_is_an_error(tmp_path):
    e = env(VenvEnvironment, tmp_path, path=".venv")
    for call in (e.identity, lambda: e.wrap(Command(("python",)), run_dir="/r")):
        with pytest.raises(AcadusExpPluginError, match="does not exist"):
            call()
    assert e.check()[0]["status"] == "failed"


@pytest.fixture
def uv_project(tmp_path, monkeypatch):
    if not UV:
        pytest.skip("uv is not installed")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path / "uvenv"))
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.8"\ndependencies = []\n')
    return tmp_path


def test_uv_without_a_lock_runs_plain_uv_run_and_has_no_lock_in_the_identity(uv_project):
    e = env(UvEnvironment, uv_project)
    assert e.project_python() == "python"
    assert e.wrap(Command(("python", "x.py")), run_dir="/r").argv == ("uv", "run", "python", "x.py")
    assert [c["status"] for c in e.check() if c["check"] == "lock"] == ["warning"]


def test_uv_with_a_lock_is_frozen_and_the_identity_has_the_lock_hash(uv_project):
    r = subprocess.run([UV, "lock"], cwd=uv_project, capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip(f"uv lock needs the network here: {r.stderr[-200:]}")
    e = env(UvEnvironment, uv_project, python="3", frozen=True)
    assert e.wrap(Command(("python", "x.py")), run_dir="/r").argv == ("uv", "run", "--frozen", "--python", "3", "python", "x.py")
    ident = e.identity()
    assert ident["lockfile_hash"] == fingerprint.hash_file(uv_project / "uv.lock")
    assert ident["interpreter_version"].startswith("3.")
    assert identity_record("uv", ident)["identity"] == f"lock={ident['lockfile_hash']};python={ident['interpreter_version']}"
    assert [c["status"] for c in e.check() if c["check"] == "lock"] == ["ok"]


def test_uv_frozen_without_a_lock_is_an_error(uv_project):
    e = env(UvEnvironment, uv_project, frozen=True)
    with pytest.raises(AcadusExpPluginError, match="frozen: true"):
        e.wrap(Command(("python",)), run_dir="/r")
    assert [c["status"] for c in e.check() if c["check"] == "lock"] == ["failed"]


def test_uv_project_setting_passes_the_folder(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "uv.lock").write_text("lock")
    e = env(UvEnvironment, tmp_path, project="sub")
    assert e.wrap(Command(("python",)), run_dir="/r").argv == ("uv", "run", "--frozen", "--project", f"{tmp_path}/sub", "python")


def test_uv_missing_from_path_is_an_error(tmp_path, monkeypatch):
    monkeypatch.setenv("PATH", "/nonexistent")
    e = env(UvEnvironment, tmp_path)
    with pytest.raises(AcadusExpPluginError, match="uv is not available"):
        e.identity()
    assert e.check()[0]["status"] == "failed"
