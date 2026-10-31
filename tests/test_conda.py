"""The conda environment: command construction and identity with a scripted host, and a real run (marked `conda`)."""
import hashlib
import json
import os
import shutil
import subprocess

import pytest

from acadus_exp import cli
from acadus_exp.compute import EnvSpec, HostSpec
from acadus_exp.environments.conda import CondaEnvironment
from acadus_exp.hosts.local import LocalHost
from acadus_exp.interfaces import AcadusExpPluginError, Command, Environment, RunResult
from acadus_exp.runs import identity_record

EXPLICIT = "# This file may be used to create an environment using:\n# platform: linux-64\n@EXPLICIT\nhttps://c/b-1-0.conda\nhttps://c/a-2-0.conda\n"
LIST_JSON = json.dumps([{"name": "a", "version": "2", "channel": "conda-forge"}, {"name": "requests", "version": "2.1", "channel": "pypi"}])


class FakeHost:
    kind = "local"

    def __init__(self, answers):
        self.calls, self.answers = [], answers

    def run(self, argv, *, cwd=None, env=None, timeout=None, stdin=None):
        self.calls.append(list(argv))
        joined = " ".join(argv)
        for needle, res in self.answers.items():
            if needle in joined:
                return res
        return RunResult(1, "", "no answer")

    def exists(self, path):
        return os.path.exists(path)


def make(tmp_path, host=None, **options):
    options.setdefault("exe", "/opt/conda/bin/conda")
    e = CondaEnvironment(EnvSpec("conda", options), host or FakeHost({}))
    e.code_dir = str(tmp_path)
    return e


def test_wrap_by_name_and_prefix(tmp_path):
    e = make(tmp_path, name="exp")
    assert isinstance(e, Environment) and e.project_python() == "python"
    assert e.wrap(Command(("python", "s.py", "--n", "2")), run_dir="/r").argv == ("/opt/conda/bin/conda", "run", "--no-capture-output", "-n", "exp", "python", "s.py", "--n", "2")
    e = make(tmp_path, prefix="envs/x")
    assert e.wrap(Command(("python", "s.py")), run_dir="/r").argv[:5] == ("/opt/conda/bin/conda", "run", "--no-capture-output", "-p", f"{tmp_path}/envs/x")


def test_mamba_tools_get_no_capture_flag(tmp_path):
    for tool in ("mamba", "micromamba"):
        argv = make(tmp_path, name="e", tool=tool, exe=f"/x/{tool}").wrap(Command(("python",)), run_dir="/r").argv
        assert argv == (f"/x/{tool}", "run", "-n", "e", "python")


def test_exe_is_found_through_path_then_variables_then_install_dirs(tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "conda"
    fake.parent.mkdir()
    fake.write_text("#!/bin/sh\n")
    e = CondaEnvironment(EnvSpec("conda", {"name": "e", "tool": "conda"}), LocalHost(HostSpec("local")))
    monkeypatch.setattr(shutil, "which", lambda n: None)
    monkeypatch.delenv("CONDA_EXE", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "nohome"))
    monkeypatch.setattr("acadus_exp.environments.conda.INSTALL_DIRS", ())
    assert e.find_exe() is None
    with pytest.raises(AcadusExpPluginError, match="was not found"):
        e.wrap(Command(("python",)), run_dir="/r")
    monkeypatch.setenv("CONDA_EXE", str(fake))
    assert e.find_exe() == str(fake)
    monkeypatch.delenv("CONDA_EXE")
    monkeypatch.setattr("acadus_exp.environments.conda.INSTALL_DIRS", (str(tmp_path),))
    assert e.find_exe() == str(fake)
    monkeypatch.setattr(shutil, "which", lambda n: "/usr/bin/conda")
    assert e.find_exe() == "/usr/bin/conda"


def test_a_remote_host_uses_the_tool_name(tmp_path):
    host = FakeHost({})
    host.kind = "ssh"
    e = CondaEnvironment(EnvSpec("conda", {"name": "e", "tool": "mamba"}), host)
    assert e.find_exe() == "mamba"


def test_identity_hashes_the_normalised_package_list(tmp_path):
    host = FakeHost({"run --no-capture-output -n e python": RunResult(0, "3.12.3\n"), "list -n e --explicit": RunResult(0, EXPLICIT), "list -n e --json": RunResult(0, LIST_JSON)})
    ident = make(tmp_path, host, name="e").identity()
    expected = "sha256:" + hashlib.sha256("@EXPLICIT\nhttps://c/a-2-0.conda\nhttps://c/b-1-0.conda\n--pip--\nrequests==2.1".encode()).hexdigest()
    assert ident["interpreter_version"] == "3.12.3" and ident["lockfile_hash"] == expected
    assert ident["lock_source"] == "conda list --explicit plus pip packages"
    rec = identity_record("conda", ident)
    assert rec["identity"] == f"lock={expected};python=3.12.3"


def test_the_hash_ignores_comments_and_order(tmp_path):
    def hash_for(text):
        host = FakeHost({"python": RunResult(0, "3.12.3\n"), "--explicit": RunResult(0, text), "--json": RunResult(0, "[]")})
        return make(tmp_path, host, name="e").identity()["lockfile_hash"]
    assert hash_for(EXPLICIT) == hash_for("# other\n@EXPLICIT\nhttps://c/a-2-0.conda\n\nhttps://c/b-1-0.conda\n")
    assert hash_for(EXPLICIT) != hash_for("@EXPLICIT\nhttps://c/a-3-0.conda\nhttps://c/b-1-0.conda\n")


def test_identity_of_a_missing_environment_is_an_error(tmp_path):
    host = FakeHost({"run": RunResult(1, "", "EnvironmentLocationNotFound: Not a conda environment")})
    with pytest.raises(AcadusExpPluginError, match="does not run Python"):
        make(tmp_path, host, name="nope").identity()


def test_a_failed_listing_leaves_the_lock_out(tmp_path):
    host = FakeHost({"python": RunResult(0, "3.12.3\n")})
    ident = make(tmp_path, host, name="e").identity()
    assert ident["lockfile_hash"] is None and "no lock hash" in ident["problem"]


def test_check_reports_each_failure(tmp_path):
    missing = CondaEnvironment(EnvSpec("conda", {"name": "e"}), LocalHost(HostSpec("local")))
    missing.find_exe = lambda: None
    assert [c["status"] for c in missing.check()] == ["failed"]
    host = FakeHost({"--version": RunResult(0, "conda 24.1\n"), "env list": RunResult(0, json.dumps({"envs": ["/opt/conda", "/opt/conda/envs/other"]}))})
    res = make(tmp_path, host, name="e").check()
    assert [c["status"] for c in res] == ["ok", "failed"] and "no conda environment named 'e'" in res[1]["message"]
    (tmp_path / "pfx" / "conda-meta").mkdir(parents=True)
    host = FakeHost({"--version": RunResult(0, "conda 24.1\n"), "python": RunResult(0, "3.12.1\n")})
    res = make(tmp_path, host, prefix="pfx").check()
    assert [c["status"] for c in res] == ["ok", "ok", "ok"] and "Python 3.12.1" in res[2]["message"]
    res = make(tmp_path, FakeHost({"--version": RunResult(0, "conda\n")}), prefix="nope").check()
    assert res[1]["status"] == "failed"


# --- a real conda ------------------------------------------------------------------------------

def real_tool():
    """(tool, exe) of a conda, mamba, or micromamba on this machine, or None."""
    exe = os.environ.get("ACADUS_TEST_CONDA_EXE")
    if exe:
        return os.path.basename(exe).rstrip("0123456789.") or "conda", exe
    for tool in ("conda", "mamba", "micromamba"):
        found = shutil.which(tool)
        if found:
            return tool, found
    return None


@pytest.mark.conda
def test_a_producer_runs_in_a_real_conda_environment(exp, tmp_path, capsys, monkeypatch):
    found = real_tool()
    if not found:
        if os.environ.get("ACADUS_REQUIRE_CONDA"):
            pytest.fail("no conda, mamba, or micromamba")
        pytest.skip("no conda, mamba, or micromamba on this machine")
    tool, exe = found
    prefix = tmp_path / "cenv"
    created = subprocess.run([exe, "create", "-y", "-p", str(prefix), "-c", "conda-forge", "--override-channels", "python=3.12"], capture_output=True, text=True)
    assert created.returncode == 0, created.stderr[-500:]
    exp.manifest("version: 2\nproducers:\n  - id: cp\n    run: {kind: python, script: scripts/c.py}\n    artifacts:\n      - {id: o, kind: figure, path: results/c.txt}\n")
    exp.write("scripts/c.py", "import os, sys\nprint('prefix', sys.prefix, flush=True)\nos.makedirs('results', exist_ok=True)\nopen('results/c.txt', 'w').write('x')\n")
    exp.compute(f"targets:\n  c: {{host: local, scheduler: direct, env: {{kind: conda, prefix: {prefix}, tool: {tool}, exe: {exe}}}}}\ndefault: c\n")
    code = cli.main(["-q", "run", "cp"])
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert code == 0 and out["state"] == "finished", out
    rec = exp.record(out["run_id"])
    assert rec["environment_identity"]["kind"] == "conda"
    assert rec["environment_identity"]["identity"].startswith("lock=sha256:") and ";python=3.12." in rec["environment_identity"]["identity"]
    assert f"prefix {prefix.resolve()}" in (exp.root / ".acadus" / "runs" / rec["stdout_file"]).read_text() or str(prefix) in (exp.root / ".acadus" / "runs" / rec["stdout_file"]).read_text()
    assert set(rec["outputs_hash"]) == {"o"}


def test_list_json_may_be_a_mapping_that_holds_the_packages(tmp_path):
    host = FakeHost({"python": RunResult(0, "3.12.3\n"), "--explicit": RunResult(0, EXPLICIT),
                     "--json": RunResult(0, json.dumps({"packages": [{"name": "requests", "version": "2.1", "channel": "pypi"}, "junk"]}))})
    assert make(tmp_path, host, name="e").identity()["lock_source"] == "conda list --explicit plus pip packages"
