"""Producers run in real containers. Marked `docker` and `podman`; skipped when the tool or its daemon is missing
(set ACADUS_REQUIRE_CONTAINERS=1, as CI does, to fail instead)."""
import json
import os
import shutil
import subprocess
import time

import pytest

from acadus_exp import cli

PY_IMAGE = "docker.io/library/python:3.12-slim"
SH_IMAGE = "docker.io/library/alpine:3.20"

MANIFEST = """\
    version: 2
    producers:
      - id: pyprod
        run: {kind: python, script: scripts/write.py}
        artifacts:
          - {id: out, kind: figure, path: results/out.txt}
      - id: shprod
        run: {kind: command, argv: [sh, -c, 'echo "token=$MY_TOKEN pwd=$(pwd)"; mkdir -p results; echo done > results/sh.txt']}
        artifacts:
          - {id: sh, kind: figure, path: results/sh.txt}
      - id: slow
        run: {kind: command, argv: [sleep, "300"]}
        artifacts: []
"""

WRITE = """\
    import os
    print("cwd", os.getcwd(), "root", os.environ["ACADUS_PROJECT_ROOT"], "run", os.environ["ACADUS_RUN_ID"], flush=True)
    os.makedirs("results", exist_ok=True)
    open("results/out.txt", "w").write("from the container")
"""


def tool_ready(tool: str) -> str | None:
    """None when `tool` works here, else why not."""
    if shutil.which(tool) is None:
        return f"{tool} is not installed"
    probe = ["info", "--format", "{{.ServerVersion}}"] if tool == "docker" else ["info"]
    try:
        res = subprocess.run([tool, *probe], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"{tool} does not run: {e}"
    return None if res.returncode == 0 else f"{tool} is not usable: {(res.stderr or res.stdout).strip()[-120:]}"


def ensure_image(tool: str, image: str) -> str | None:
    if subprocess.run([tool, "image", "inspect", image], capture_output=True).returncode == 0:
        return None
    res = subprocess.run([tool, "pull", "--quiet", image], capture_output=True, text=True)
    return None if res.returncode == 0 else f"cannot pull {image}: {res.stderr.strip()[-120:]}"


@pytest.fixture(params=[pytest.param("docker", marks=pytest.mark.docker), pytest.param("podman", marks=pytest.mark.podman)])
def tool(request):
    name = request.param
    why = tool_ready(name) or ensure_image(name, PY_IMAGE) or ensure_image(name, SH_IMAGE)
    if why:
        if os.environ.get("ACADUS_REQUIRE_CONTAINERS"):
            pytest.fail(why)
        pytest.skip(why)
    return name


@pytest.fixture
def cproject(exp, tool, monkeypatch):
    exp.manifest(MANIFEST)
    exp.write("scripts/write.py", WRITE)
    exp.compute(f"""\
        targets:
          py: {{host: local, scheduler: direct, env: {{kind: {tool}, image: "{PY_IMAGE}"}}}}
          sh: {{host: local, scheduler: direct, env: {{kind: {tool}, image: "{SH_IMAGE}"}}, env_vars: [MY_TOKEN]}}
        default: py
    """)
    monkeypatch.setenv("XDG_CACHE_HOME", str(exp.root.parent / "cache"))
    exp.tool = tool
    return exp


def run_cli(capsys, *argv):
    code = cli.main(["-q", *argv])
    out = capsys.readouterr().out
    return code, json.loads(out.strip().splitlines()[-1])


def containers(tool: str, producer: str) -> list[str]:
    res = subprocess.run([tool, "ps", "-a", "--filter", f"name=acadus-{producer}-", "--format", "{{.Names}}"], capture_output=True, text=True)
    return res.stdout.split()


def test_a_python_producer_runs_in_the_container(cproject, capsys):
    code, out = run_cli(capsys, "run", "pyprod")
    assert code == 0 and out["state"] == "finished", out
    rec = cproject.record(out["run_id"])
    assert rec["environment_identity"]["kind"] == cproject.tool
    assert rec["environment_identity"]["identity"].startswith("image=sha256:")
    assert rec["environment_identity"]["details"]["interpreter_version"].startswith("3.12.")
    assert rec["env_signature"]["python_version"].startswith("3.12.")
    assert rec["command"][:3] == [cproject.tool, "run", "--rm"] and rec["command"][-2:] == ["python3", "scripts/write.py"]
    out_file = cproject.root / "results" / "out.txt"
    assert out_file.read_text() == "from the container"
    assert out_file.stat().st_uid == os.getuid()
    assert set(rec["outputs_hash"]) == {"out"} and rec["inputs_hash"].startswith("sha256:")
    stdout = (cproject.root / ".acadus" / "runs" / rec["stdout_file"]).read_text()
    assert f"cwd /work root /work run {out['run_id']}" in stdout
    assert containers(cproject.tool, "pyprod") == []


def test_a_command_producer_gets_variables_by_name_only(cproject, capsys, monkeypatch):
    monkeypatch.setenv("MY_TOKEN", "s3cret-value")
    code, out = run_cli(capsys, "run", "shprod", "--target", "sh")
    assert code == 0 and out["state"] == "finished", out
    rec = cproject.record(out["run_id"])
    assert "s3cret-value" not in json.dumps(rec)
    assert "MY_TOKEN" in rec["command"] and "s3cret-value" not in " ".join(rec["command"])
    stdout = (cproject.root / ".acadus" / "runs" / rec["stdout_file"]).read_text()
    assert "token=s3cret-value pwd=/work" in stdout
    assert (cproject.root / "results" / "sh.txt").read_text() == "done\n"


def test_cancel_stops_and_removes_the_container(cproject, capsys):
    code, out = run_cli(capsys, "run", "slow", "--target", "sh", "--detach")
    assert code == 0
    run_id = out["run_id"]
    deadline = time.time() + 30
    while time.time() < deadline and not containers(cproject.tool, "slow"):
        time.sleep(0.2)
    assert containers(cproject.tool, "slow") == [f"acadus-{run_id}".replace(":", "_").replace("+", "_")]
    code, res = run_cli(capsys, "cancel", run_id)
    assert res["state"] == "cancelled" and res["requested"] is True, res
    assert containers(cproject.tool, "slow") == []
    assert cproject.record(run_id)["cancelled"] is True


def test_a_timeout_leaves_no_container(cproject, capsys):
    code, out = run_cli(capsys, "run", "slow", "--target", "sh", "--timeout", "2")
    assert code == 1 and out["state"] == "failed" and out["timed_out"] is True, out
    assert containers(cproject.tool, "slow") == []


def test_targets_check_passes_for_a_ready_image(cproject, capsys):
    code, res = run_cli(capsys, "targets", "check", "py")
    assert code == 0, res
    by = {c["check"]: c for c in res["checks"]}
    assert by[cproject.tool]["status"] == "ok" and by["daemon"]["status"] == "ok" and by["image"]["status"] == "ok"


def test_a_missing_image_with_pull_never_fails_the_check(cproject, capsys):
    cproject.compute(f"targets:\n  n: {{host: local, scheduler: direct, env: {{kind: {cproject.tool}, image: 'localhost/acadus-no-such:1', pull: never}}}}\n")
    code, res = run_cli(capsys, "targets", "check", "n")
    assert code == 1 and {c["check"]: c["status"] for c in res["checks"]}["image"] == "failed"
