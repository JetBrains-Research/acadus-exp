"""The failure lines of common mistakes: each has a stable `code` and says what is wrong and what to do."""
import os
import stat
import textwrap

import pytest

from acadus_exp import project
from acadus_exp.schedulers import slurm
from test_run_commands import run_cli


def fails(capsys, *argv, code):
    exit_code, out = run_cli(capsys, *argv)
    assert exit_code == 1 and out["status"] == "failure" and out["code"] == code, out
    return out["reason"]


def target(exp, name, body):
    exp.compute(f"targets:\n  {name}: {body}\n")


def test_an_unknown_producer_lists_the_producers_and_where_to_declare_one(exp, capsys):
    reason = fails(capsys, "run", "nothere", code="unknown-producer")
    assert "hello" in reason and ".acadus/manifest.yaml" in reason and "manifest check" in reason


def test_an_unknown_target_lists_the_targets_and_how_to_add_one(exp, capsys):
    reason = fails(capsys, "run", "hello", "--target", "nothere", code="unknown-target")
    assert "defined: t, local (implicit)" in reason and "compute.yaml" in reason


def test_a_typo_in_the_environment_kind_names_the_kinds(exp, capsys):
    target(exp, "typo", "{host: local, scheduler: direct, env: venvv}")
    reason = fails(capsys, "run", "hello", "--target", "typo", code="invalid-target")
    assert "venvv" in reason and "known: bare, venv, uv" in reason


def test_a_typo_in_a_setting_suggests_the_right_one(exp, capsys):
    target(exp, "typo", "{host: local, schedular: direct, env: bare}")
    assert "did you mean 'scheduler'" in fails(capsys, "run", "hello", "--target", "typo", code="invalid-target")


def test_an_ssh_target_without_a_workdir_says_what_to_set(exp, capsys):
    target(exp, "nowd", "{host: {ssh: some-alias}, scheduler: direct, env: bare}")
    reason = fails(capsys, "run", "hello", "--target", "nowd", code="invalid-target")
    assert "workdir" in reason and "set `workdir:`" in reason


def test_an_unreachable_host_says_what_to_check(exp, capsys):
    target(exp, "gone", "{host: {ssh: acadus-no-such-host-xyz}, workdir: /tmp/x, scheduler: direct, env: bare}")
    reason = fails(capsys, "run", "hello", "--target", "gone", code="host-unreachable")
    assert "acadus-no-such-host-xyz" in reason and "~/.ssh/config" in reason


def test_uv_that_does_not_run_says_how_to_install_or_point_at_it(exp, capsys):
    exp.write("pyproject.toml", '[project]\nname = "t"\nversion = "0"\n')
    target(exp, "u", "{host: local, scheduler: direct, env: {kind: uv, exe: /nonexistent/uv}}")
    reason = fails(capsys, "run", "hello", "--target", "u", code="environment-error")
    assert "/nonexistent/uv" in reason and "docs.astral.sh/uv" in reason and "`exe`" in reason


def test_an_image_that_cannot_be_pulled_says_what_to_check(exp, capsys, tmp_path, monkeypatch):
    fake = tmp_path / "bin" / "docker"
    fake.parent.mkdir()
    fake.write_text(textwrap.dedent("""\
        #!/bin/sh
        case "$1" in
          pull) echo "pull access denied for nonexistent, repository does not exist" >&2; exit 1;;
          image) exit 1;;
          *) exit 0;;
        esac
        """))
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    monkeypatch.setenv("PATH", f"{fake.parent}{os.pathsep}{os.environ['PATH']}")
    target(exp, "img", "{host: local, scheduler: direct, env: {kind: docker, image: 'nonexistent/zzz:1'}}")
    reason = fails(capsys, "run", "hello", "--target", "img", code="environment-error")
    assert "could not pull nonexistent/zzz:1" in reason and "docker login" in reason


@pytest.mark.parametrize("output, advice", [
    ("sbatch: error: invalid partition specified: nope", "`sinfo`"),
    ("sbatch: error: Invalid account or account/partition combination", "sacctmgr show assoc"),
    ("sbatch: error: Invalid qos specification", "qos"),
    ("sbatch: error: Requested time limit is invalid", "`time`"),
    ("sbatch: error: Memory specification can not be satisfied", "`mem`"),
    ("sbatch: error: something else", "targets check"),
])
def test_an_sbatch_refusal_names_the_setting_to_change(output, advice):
    assert advice in slurm._sbatch_hint(output)


def test_a_run_outside_a_project_says_where_it_looked(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ACADUS_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    for argv in (("run", "x"), ("status",), ("runs",), ("targets", "check"), ("manifest", "check"), ("export", "x"), ("logs", "x"), ("cancel", "x")):
        reason = fails(capsys, *argv, code="no-project")
        assert str(tmp_path.resolve()) in reason and "--project" in reason and "mkdir .acadus" in reason


def test_a_manifest_without_an_acadus_folder_says_where_to_move_it(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ACADUS_PROJECT_ROOT", raising=False)
    (tmp_path / "manifest.yaml").write_text("version: 1\nproducers: []\n")
    monkeypatch.chdir(tmp_path)
    reason = fails(capsys, "run", "old", code="no-project")
    assert "mkdir .acadus && mv manifest.yaml .acadus/" in reason


def test_a_project_flag_that_is_not_a_folder_has_the_same_code(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ACADUS_PROJECT_ROOT", raising=False)
    assert "contains .acadus/" in fails(capsys, "--project", str(tmp_path / "missing"), "runs", code="no-project")


def test_a_project_folder_named_by_the_environment_is_named_in_the_message(tmp_path, monkeypatch):
    monkeypatch.setenv("ACADUS_PROJECT_ROOT", str(tmp_path))
    assert "ACADUS_PROJECT_ROOT" in project.not_found_message()


def test_a_v1_manifest_in_a_project_runs_and_names_its_producers(exp, capsys):
    exp.manifest("version: 1\nproducers:\n  - id: old\n    script: scripts/hello.py\n    artifacts: []\n")
    assert "old" in fails(capsys, "run", "hello", code="unknown-producer")
    code, out = run_cli(capsys, "run", "old")
    assert code == 0 and out["state"] == "finished", out
