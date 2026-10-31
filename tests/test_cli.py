import json
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

import acadus_exp
from acadus_exp import cli


def run(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr().out
    return code, out, json.loads(out.strip().splitlines()[-1])


def test_version(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(["--version"])
    assert e.value.code == 0
    assert capsys.readouterr().out.strip() == f"acadus-exp {acadus_exp.__version__}"
    import re
    pyproject = (Path(__file__).resolve().parent.parent / "pyproject.toml").read_text()
    assert acadus_exp.__version__ == re.search(r'^version = "([^"]+)"', pyproject, re.M).group(1)


def test_a_command_is_required(capsys):
    with pytest.raises(SystemExit) as e:
        cli.main([])
    assert e.value.code == 2


def test_doctor_reports_versions_project_and_tools(capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("ACADUS_PROJECT_ROOT", raising=False)
    (tmp_path / ".acadus").mkdir()
    sub = tmp_path / "x"
    sub.mkdir()
    monkeypatch.chdir(sub)
    monkeypatch.setattr(cli.shutil, "which", lambda n: f"/usr/bin/{n}" if n in ("ssh", "git") else None)
    code, out, res = run(capsys, "doctor")
    assert code == 0 and res["status"] == "success"
    assert res["acadus_exp"] == acadus_exp.__version__
    assert res["python"].count(".") == 2
    assert res["project"] == str(tmp_path.resolve())
    assert list(res["tools"]) == ["ssh", "rsync", "git", "docker", "podman", "apptainer", "sbatch"]
    assert res["tools"]["ssh"] == {"found": True, "path": "/usr/bin/ssh"}
    assert res["tools"]["sbatch"] == {"found": False, "path": None}
    assert "missing" in out and "/usr/bin/git" in out


def test_doctor_without_a_project(capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("ACADUS_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    code, out, res = run(capsys, "doctor")
    assert code == 0 and res["project"] is None and "not found" in out


def test_quiet_prints_only_the_json_line(capsys, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    for argv in (["-q", "doctor"], ["doctor", "-q"]):
        cli.main(argv)
        lines = capsys.readouterr().out.strip().splitlines()
        assert len(lines) == 1 and json.loads(lines[0])["status"] == "success"


def test_project_flag_before_and_after_the_command(capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("ACADUS_PROJECT_ROOT", raising=False)
    proj = tmp_path / "p"
    (proj / ".acadus").mkdir(parents=True)
    monkeypatch.chdir(tmp_path)
    for argv in (["--project", str(proj), "-q", "doctor"], ["-q", "doctor", "--project", str(proj)]):
        code, _, res = run(capsys, *argv)
        assert res["project"] == str(proj.resolve())


def test_project_env_var_is_used_and_the_flag_beats_it(capsys, tmp_path, monkeypatch):
    a, b = tmp_path / "a", tmp_path / "b"
    for d in (a, b):
        (d / ".acadus").mkdir(parents=True)
    monkeypatch.setenv("ACADUS_PROJECT_ROOT", str(a))
    assert run(capsys, "-q", "doctor")[2]["project"] == str(a.resolve())
    assert run(capsys, "-q", "--project", str(b), "doctor")[2]["project"] == str(b.resolve())


def test_project_that_is_not_a_folder_fails(capsys, tmp_path):
    code, _, res = run(capsys, "-q", "--project", str(tmp_path / "nope"), "doctor")
    assert code == 1 and res["status"] == "failure" and "not a folder" in res["reason"]


def test_emit_manifest_command(capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("ACADUS_PROJECT_ROOT", raising=False)
    runs = tmp_path / ".acadus" / "runs"
    runs.mkdir(parents=True)
    (runs / "a.json").write_text(json.dumps({"producer_id": "p", "script": "s.py", "exit_code": 0}))
    sub = tmp_path / "deep"
    sub.mkdir()
    monkeypatch.chdir(sub)
    code, out, res = run(capsys, "emit-manifest")
    assert code == 0 and res["added"] == ["p"] and res["producers"] == 1
    assert res["manifest"] == str(tmp_path.resolve() / ".acadus" / "manifest.yaml")
    assert yaml.safe_load((tmp_path / ".acadus" / "manifest.yaml").read_text())["producers"][0]["id"] == "p"


def test_emit_manifest_positional_root_and_without_a_project(capsys, tmp_path, monkeypatch):
    monkeypatch.delenv("ACADUS_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    code, _, res = run(capsys, "-q", "emit-manifest", ".")
    assert code == 0 and (tmp_path / ".acadus" / "manifest.yaml").exists()
    other = tmp_path / "o"
    other.mkdir()
    code, _, res = run(capsys, "-q", "emit-manifest", str(other))
    assert (other / ".acadus" / "manifest.yaml").exists()


def test_emit_manifest_failures(capsys, tmp_path):
    code, _, res = run(capsys, "-q", "emit-manifest", str(tmp_path / "missing"))
    assert code == 1 and res["status"] == "failure"
    (tmp_path / ".acadus").mkdir()
    (tmp_path / ".acadus" / "manifest.yaml").write_text("[: bad")
    code, _, res = run(capsys, "-q", "emit-manifest", str(tmp_path))
    assert code == 1 and "not valid YAML" in res["reason"]


def test_console_entry_points_run_as_modules():
    proc = subprocess.run([sys.executable, "-m", "acadus_exp", "--version"], capture_output=True, text=True)
    assert proc.returncode == 0 and proc.stdout.startswith("acadus-exp ")


def _seed_run(project, **kw):
    import json as _json

    from _fixtures import cases

    rec = {c["name"]: c for c in cases("exports")}["v2-remote"]["record"] if not kw else kw
    runs = project / ".acadus" / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    (runs / f"{rec['run_id']}.json").write_text(_json.dumps(rec))
    return rec["run_id"]


def test_export_writes_the_run_export(capsys, project):
    run_id = _seed_run(project)
    (project / ".acadus" / "manifest.yaml").write_text("project: my-paper\nproducers: []\n")
    code, out, res = run(capsys, "-q", "export", run_id)
    assert code == 0 and res["format"] == "acadus-run/2"
    exported = json.loads((project / ".acadus" / "exports" / f"{run_id}.json").read_text())
    assert exported["project"] == "my-paper" and exported["run"]["run_id"] == run_id


def test_export_uses_the_folder_name_without_a_manifest(capsys, project):
    run_id = _seed_run(project)
    code, out, res = run(capsys, "export", run_id)
    assert code == 0
    assert json.loads((project / ".acadus" / "exports" / f"{run_id}.json").read_text())["project"] == "proj"


def test_export_refusal_reports_the_code(capsys, project):
    from _fixtures import cases
    rec = {c["name"]: c for c in cases("exports")}["v2-remote"]["record"]
    rec = {**rec, "script": "/home/u/x.py"}
    run_id = _seed_run(project, **rec)
    code, out, res = run(capsys, "export", run_id)
    assert code == 1 and res["status"] == "failure" and res["code"] == "path-absolute"
    assert not (project / ".acadus" / "exports").exists()


def test_export_unknown_run_and_bad_id(capsys, project):
    assert run(capsys, "export", "nope")[2]["code"] == "run-not-found"
    assert run(capsys, "export", "bad id")[2]["code"] == "invalid-name"
