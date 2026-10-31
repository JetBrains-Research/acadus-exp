"""The remote pipeline end to end on `fakehost.FakeSsh`: the code path of an ssh target, without a server."""
import subprocess
import sys
from pathlib import Path

import pytest

import remote_scenarios as sc
from acadus_exp import registry, runs


@pytest.fixture
def remote(exp, tmp_path, monkeypatch):
    monkeypatch.setitem(registry.BUILTINS["host"], "ssh", "fakehost:FakeSsh")
    runs._HOSTS.clear()
    work = tmp_path / "remote" / "work"
    scratch = tmp_path / "remote" / "scratch"
    scratch.mkdir(parents=True)

    def set_target(extra: str = "", env: str | None = None) -> None:
        exp.compute(f"targets:\n  rt:\n    host: {{ssh: fake-box}}\n    workdir: {work}\n    scheduler: direct\n    env_vars: [ACADUS_TEST_SECRET]\n"
                    f"    helper_python: {sys.executable}\n    env: {env or '{kind: bare, interpreter: ' + sys.executable + '}'}\n{extra}default: rt\n")

    def sh(script: str) -> str:
        return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=True).stdout

    here = str(Path(__file__).parent)
    patch = ("import sys; sys.path.insert(0, %r); from acadus_exp import registry, cli; "
             "registry.BUILTINS['host']['ssh'] = 'fakehost:FakeSsh'; sys.exit(cli.main(sys.argv[1:]))" % here)
    yield sc.Remote("rt", str(work), str(scratch), sh, set_target, command=(sys.executable, "-c", patch))
    runs._HOSTS.clear()


def test_a_dirty_tree_is_synced_run_and_fetched(exp, remote, capsys, monkeypatch):
    sc.full_run(exp, remote, capsys, monkeypatch)


def test_unchanged_files_are_linked_and_patched_files_are_private(exp, remote, capsys, monkeypatch):
    sc.hard_links(exp, remote, capsys, monkeypatch)


def test_detach_then_status_from_a_new_process(exp, remote, capsys):
    sc.detach_then_status(exp, remote, capsys)


def test_cancel(exp, remote, capsys):
    sc.cancel(exp, remote, capsys)


def test_a_data_mapping_is_linked_and_hashed_like_a_local_file(exp, remote, capsys):
    sc.data_mapping(exp, remote, capsys)


def test_an_unreachable_host_is_a_clear_failure(exp, remote, capsys):
    from acadus_exp.errors import ExpError  # noqa: F401  (the fake host is replaced by a real one for this test)
    from acadus_exp.hosts.ssh import SshHost
    registry.BUILTINS["host"]["ssh"] = "acadus_exp.hosts.ssh:SshHost"
    runs._HOSTS.clear()
    try:
        sc.unreachable(exp, remote, capsys)
    finally:
        registry.BUILTINS["host"]["ssh"] = "fakehost:FakeSsh"
    assert SshHost


def test_the_code_comes_from_the_commit_not_the_working_tree(exp, remote, capsys):
    sc.setup_project(exp, remote)
    code, out = sc.cli_json(capsys, "run", "rp", "--target", "rt")
    rec = exp.record(out["run_id"])
    marker = (exp.root.parent / "remote" / "work" / "proj" / out["run_id"] / "code.json").read_text()
    assert rec["produced_at_commit"] in marker and '"dirty": "git-apply"' in marker
    # a file only the working tree has (not named by the run) is not shipped
    exp.write("scripts/not_used.py", "print(1)\n")
    code, out = sc.cli_json(capsys, "run", "rp", "--target", "rt")
    assert not (exp.root.parent / "remote" / "work" / "proj" / out["run_id"] / "code" / "scripts" / "not_used.py").exists()


def test_without_git_on_the_host_the_changed_files_are_copied(exp, remote, capsys, monkeypatch):
    import fakehost
    monkeypatch.setattr(fakehost.FakeSsh, "has_git_binary", False)
    sc.setup_project(exp, remote)
    code, out = sc.cli_json(capsys, "run", "rp", "--target", "rt")
    assert code == 0 and out["state"] == "finished", out
    marker = (exp.root.parent / "remote" / "work" / "proj" / out["run_id"] / "code.json").read_text()
    assert '"dirty": "files"' in marker
    assert "input two, uncommitted" in (exp.root / ".acadus" / "runs" / exp.record(out["run_id"])["stdout_file"]).read_text()


def test_a_fetched_artifact_with_the_wrong_hash_fails_the_run(exp, remote, capsys, monkeypatch):
    import fakehost
    monkeypatch.setattr(fakehost.FakeSsh, "corrupt_gets", ("out.txt",))
    sc.setup_project(exp, remote)
    code, out = sc.cli_json(capsys, "run", "rp", "--target", "rt")
    assert code == 1 and out["state"] == "failed", out
    rec = exp.record(out["run_id"])
    assert "out" not in rec["outputs_hash"]
    err = (exp.root / ".acadus" / "runs" / rec["stderr_file"]).read_text()
    assert "could not be finalized" in err and "artifact 'out'" in err
    assert not (exp.root / "results" / "out.txt").exists()


def test_only_declared_artifacts_come_back(exp, remote, capsys):
    sc.setup_project(exp, remote)
    exp.write("scripts/rp.py", sc.RP + "open('stray.txt', 'w').write('not declared')\n")
    exp.git("add", "-A")
    exp.git("commit", "-q", "-m", "stray")
    code, out = sc.cli_json(capsys, "run", "rp", "--target", "rt")
    assert code == 0, out
    assert not (exp.root / "stray.txt").exists() and (exp.root / "results" / "out.txt").exists()


def test_sync_exclude_and_default_excludes_keep_files_off_the_host(exp, remote, capsys):
    sc.setup_project(exp, remote, dirty=False)
    exp.write("big/blob.bin", "x" * 100)
    exp.write("keep/a.txt", "a")
    exp.write("conf/a.txt", "arg\n")
    exp.git("add", "-A")
    exp.git("commit", "-q", "-m", "files")
    remote.set_target("    sync: {exclude: ['big/']}\n")
    code, out = sc.cli_json(capsys, "run", "rp", "--target", "rt")
    code_dir = exp.root.parent / "remote" / "work" / "proj" / out["run_id"] / "code"
    assert code == 0 and (code_dir / "keep" / "a.txt").exists()
    assert not (code_dir / "big").exists() and not (code_dir / ".acadus").exists()


def test_targets_check_covers_the_remote_host(exp, remote, capsys, monkeypatch):
    import fakehost
    sc.setup_project(exp, remote, dirty=False)
    exp.write("conf/a.txt", "x\n")
    remote.set_target("    data: {data/big: /nonexistent/host/path}\n")
    code, out = sc.cli_json(capsys, "targets", "check", "rt")
    by = {c["check"]: c for c in out["checks"]}
    assert code == 0 and by["connection"]["status"] == "ok" and by["helper-python"]["status"] == "ok"
    assert by["workdir"]["status"] == "ok" and by["git"]["status"] == "ok" and by["interpreter"]["status"] == "ok"
    assert by["data:data/big"]["status"] == "warning" and by["code-dir"]["status"] == "warning"  # no earlier run to look at
    sc.cli_json(capsys, "run", "rp", "--target", "rt")
    code, out = sc.cli_json(capsys, "targets", "check", "rt")
    assert "code-dir" not in {c["check"] for c in out["checks"]}  # the earlier run's copy is used
    monkeypatch.setattr(fakehost.FakeSsh, "has_git_binary", False)


def test_a_helper_python_that_is_too_old_is_refused(exp, remote, capsys, tmp_path):
    old = tmp_path / "py"
    old.write_text("#!/bin/sh\necho 307\n")
    old.chmod(0o755)
    sc.setup_project(exp, remote, dirty=False)
    exp.compute((exp.root / ".acadus" / "compute.yaml").read_text().replace(f"helper_python: {sys.executable}", f"helper_python: {old}"))
    code, out = sc.cli_json(capsys, "run", "sleepy", "--target", "rt")
    assert code == 1 and out["code"] == "helper-python" and "3.8 or later" in out["reason"]
    assert exp.run_ids() == []


def test_status_with_the_host_down_fails_with_its_code_and_keeps_the_job(exp, remote, capsys, monkeypatch):
    import fakehost
    from acadus_exp.interfaces import HostError
    sc.setup_project(exp, remote, dirty=False)
    exp.write("conf/a.txt", "x\n")
    exp.commit_all()
    code, out = sc.cli_json(capsys, "run", "sleepy", "--target", "rt", "--detach")
    run_id = out["run_id"]

    def down(self, *a, **k):
        raise HostError("the connection to 'fake-box' failed (Connection timed out)", code="host-unreachable")

    original = fakehost.FakeSsh.read_range
    monkeypatch.setattr(fakehost.FakeSsh, "read_range", down)
    code, res = sc.cli_json(capsys, "status", run_id)
    assert code == 1 and res["code"] == "host-unreachable"
    assert (exp.root / ".acadus" / "jobs" / f"{run_id}.json").exists()
    monkeypatch.setattr(fakehost.FakeSsh, "read_range", original)
    code, res = sc.cli_json(capsys, "cancel", run_id)
    assert res["state"] == "cancelled"
