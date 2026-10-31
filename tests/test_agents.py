import json

from acadus_exp import agents, cli


def run(capsys, *argv):
    code = cli.main(["-q", *argv])
    return code, json.loads(capsys.readouterr().out.strip().splitlines()[-1])


def test_dry_run_prints_the_commands_for_claude(project, capsys):
    code, res = run(capsys, "agent", "install", "claude", "--scope", "local", "--dry-run")
    assert code == 0 and res["status"] == "success"
    assert res["command"][1:] == ["-m", "acadus_exp", "--project", str(project), "serve", "mcp"]
    assert res["steps"] == [f"claude mcp add --scope local acadus-exp -- {' '.join(res['command'])}"]


def test_dry_run_for_codex_and_a_custom_name(project, capsys):
    code, res = run(capsys, "agent", "install", "codex", "--scope", "project", "--name", "exp2", "--dry-run")
    assert res["steps"][0].startswith("codex mcp add exp2 -- ") and "user config" in res["steps"][1]


def test_install_runs_remove_then_add(project, monkeypatch):
    calls = []
    monkeypatch.setattr(agents.shutil, "which", lambda n: f"/bin/{n}")

    class Done:
        returncode, stdout, stderr = 0, "", ""
    monkeypatch.setattr(agents.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or Done())
    res = agents.install("claude", "user", project)
    assert res["status"] == "success"
    assert [c[:3] for c in calls] == [["claude", "mcp", "remove"], ["claude", "mcp", "add"]]


def test_a_missing_agent_cli_is_partial(project, monkeypatch):
    monkeypatch.setattr(agents.shutil, "which", lambda n: None)
    res = agents.install("codex", "user", project)
    assert res["status"] == "partial" and "not on PATH" in res["steps"][-1]


def test_uninstall_dry_run(project, capsys):
    code, res = run(capsys, "agent", "uninstall", "claude", "--dry-run")
    assert code == 0 and res["steps"] == ["claude mcp remove --scope user acadus-exp"]


def test_install_needs_a_project(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("ACADUS_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    code, res = run(capsys, "agent", "install", "claude", "--dry-run")
    assert code == 1 and "no project" in res["reason"]
