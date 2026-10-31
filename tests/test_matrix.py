"""The support matrix: one small producer on every supported combination of host, scheduler, and environment.

Each case runs the producer `mx` (writes a JSON value and a tiny figure) through the command line and checks that the
run is `finished`, the record validates against its JSON Schema, the fetched outputs hash like the files in the
project, the environment identity has the right kind, and `acadus-exp export` accepts the run. A failing producer
and a cancelled run follow once per scheduler.

The local cases (`bare`, `venv`, `uv`) run everywhere `uv` exists; `docker` needs a daemon. The rest are marked `live`
and need `ACADUS_EXP_LIVE_HOST` (the testbed's `werver-test`, with Slurm, Apptainer, podman, and Lmod) and, for
Docker, `ACADUS_EXP_LIVE_DOCKER_HOST` (`werver`); see CONTRIBUTING.md. `docs/support.md` lists the results.
"""
import json
import os
import shutil
import subprocess
import sys

import pytest

import remote_ssh
import slurm_scenarios as ss
from acadus_exp import fingerprint, runformat, runs
from remote_scenarios import cli_json
from test_container_run import ensure_image, tool_ready
from test_live import BASE, DOCKER_BASE, DOCKER_HOST, HOST, PYTHON_IMAGE, SIF_CACHE

MANIFEST = """\
version: 2
producers:
  - id: mx
    run: {kind: python, script: scripts/mx.py}
    artifacts:
      - {id: acc, kind: value, path: results/m.json, selector: "$.acc"}
      - {id: fig, kind: figure, path: results/fig.png}
  - id: bad
    run: {kind: python, script: scripts/bad.py}
    artifacts: []
  - id: wait
    run: {kind: python, script: scripts/wait.py}
    artifacts: []
"""

MX = """\
import json, os
os.makedirs("results", exist_ok=True)
json.dump({"acc": 0.25}, open("results/m.json", "w"))
open("results/fig.png", "wb").write(bytes.fromhex("89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c489"))
print("mx done", flush=True)
"""

BAD = "import sys\nprint('about to fail', flush=True)\nsys.exit(3)\n"
WAIT = "import time\nprint('started', flush=True)\nfor _ in range(6000):\n    time.sleep(0.1)\n"
PYPROJECT = '[project]\nname = "matrix"\nversion = "0"\nrequires-python = ">=3.8"\n'
ARTIFACTS = [fingerprint.ArtifactDecl.from_dict(d) for d in (
    {"id": "acc", "kind": "value", "path": "results/m.json", "selector": "$.acc"},
    {"id": "fig", "kind": "figure", "path": "results/fig.png"})]
UV = shutil.which("uv")
SCHEDULER_CPU = ss.sched(partition="cpu", time="00:05:00", mem="1G")
APPTAINER = f"{{kind: apptainer, image: 'docker://python:3.12-slim', cache: {SIF_CACHE}}}"
live = pytest.mark.live
needs_host = pytest.mark.skipif(not HOST, reason="ACADUS_EXP_LIVE_HOST is not set")
needs_docker_host = pytest.mark.skipif(not DOCKER_HOST, reason="ACADUS_EXP_LIVE_DOCKER_HOST is not set")


def write_project(exp) -> None:
    exp.manifest(MANIFEST)
    exp.write("scripts/mx.py", MX)
    exp.write("scripts/bad.py", BAD)
    exp.write("scripts/wait.py", WAIT)
    exp.write("pyproject.toml", PYPROJECT)
    exp.write(".gitignore", "results/\n.venv/\nuv.lock\n.acadus/jobs/\n.acadus/work/\n.acadus/runs/\n.acadus/exports/\n")
    exp.commit_all()


def check_run(exp, capsys, out: dict, kind: str, *, scheduler_state: str | None = None) -> dict:
    """The five checks of a finished run."""
    assert out["state"] == "finished", out
    rec = exp.record(out["run_id"])
    assert rec["state"] == "finished" and rec["exit_code"] == 0, rec
    assert runformat.schema_problems(rec, "run-record-2.schema.json") == []
    assert set(rec["outputs_hash"]) == {"acc", "fig"}
    for artifact in ARTIFACTS:
        assert rec["outputs_hash"][artifact.id] == fingerprint.output_hash(exp.root, artifact), artifact.id
    assert rec["environment_identity"]["kind"] == kind, rec["environment_identity"]
    if scheduler_state:
        assert rec["scheduler_state"] == scheduler_state, rec
    code, exported = cli_json(capsys, "export", out["run_id"])
    assert code == 0 and exported["status"] == "success", exported
    doc = json.loads(open(exported["export"], encoding="utf-8").read())
    assert runformat.schema_problems(doc, "acadus-run-2.schema.json") == []
    return rec


def failing_and_cancelled(exp, capsys, target: str, *, scheduler_state_cancelled: str | None = None) -> None:
    """One failing producer and one cancelled run on the target."""
    code, out = cli_json(capsys, "run", "bad", "--target", target)
    assert code == 1 and out["state"] == "failed", out
    rec = exp.record(out["run_id"])
    assert rec["exit_code"] == 3 and runformat.schema_problems(rec, "run-record-2.schema.json") == []
    code, out = cli_json(capsys, "run", "wait", "--target", target, "--detach")
    assert code == 0, out
    run_id = out["run_id"]
    ss.wait_state(capsys, run_id, {"running"}, 120)
    import time
    deadline = time.time() + 120
    while time.time() < deadline:
        _, logs = cli_json(capsys, "logs", run_id)
        if "started" in logs.get("text", ""):
            break
        time.sleep(0.3)
    code, res = cli_json(capsys, "cancel", run_id)
    assert code == 0 and res["state"] == "cancelled", res
    rec = exp.record(run_id)
    assert rec["state"] == "cancelled" and runformat.schema_problems(rec, "run-record-2.schema.json") == []
    if scheduler_state_cancelled:
        assert rec["scheduler_state"] == scheduler_state_cancelled, rec


# Local ---------------------------------------------------------------------------------------

LOCAL_ENVS = {
    "bare": (lambda exp: f"{{kind: bare, interpreter: {sys.executable}}}", "bare"),
    "venv": (lambda exp: f"{{kind: venv, path: {exp.root.parent / 'venv'}}}", "venv"),
    "uv": (lambda exp: "{kind: uv}", "uv"),
    "docker": (lambda exp: f"{{kind: docker, image: '{PYTHON_IMAGE}'}}", "docker"),
}


@pytest.fixture(params=[
    "bare",
    pytest.param("venv", marks=pytest.mark.skipif(UV is None, reason="uv is not installed")),
    pytest.param("uv", marks=pytest.mark.skipif(UV is None, reason="uv is not installed")),
    pytest.param("docker", marks=pytest.mark.docker),
])
def local_case(request, exp, monkeypatch):
    kind = request.param
    if kind == "venv":
        subprocess.run([UV, "venv", "-q", "--python", sys.executable, str(exp.root.parent / "venv")], check=True, capture_output=True)
    if kind == "docker":
        monkeypatch.setenv("XDG_CACHE_HOME", str(exp.root.parent / "cache"))
        why = tool_ready("docker") or ensure_image("docker", "docker.io/library/python:3.12-slim")
        if why:
            if os.environ.get("ACADUS_REQUIRE_CONTAINERS"):
                pytest.fail(why)
            pytest.skip(why)
    write_project(exp)
    env, identity_kind = LOCAL_ENVS[kind]
    exp.compute(f"targets:\n  lt: {{host: local, scheduler: direct, env: {env(exp)}}}\ndefault: lt\n")
    return identity_kind


def test_local_direct(exp, capsys, local_case):
    code, out = cli_json(capsys, "run", "mx", "--target", "lt")
    assert code == 0, out
    check_run(exp, capsys, out, local_case)


def test_local_direct_failing_and_cancelled(exp, capsys):
    write_project(exp)
    exp.compute(f"targets:\n  lt: {{host: local, scheduler: direct, env: {{kind: bare, interpreter: {sys.executable}}}}}\ndefault: lt\n")
    failing_and_cancelled(exp, capsys, "lt")


# werver-test, direct -------------------------------------------------------------------------

@pytest.fixture
def remote(exp, monkeypatch):
    r = remote_ssh.make_remote(exp, monkeypatch, HOST, BASE)
    yield r
    r.cleanup()
    runs._HOSTS.clear()


@pytest.fixture
def slurm_remote(exp, monkeypatch):
    r = remote_ssh.make_remote(exp, monkeypatch, HOST, BASE, scheduler=SCHEDULER_CPU)
    if r.host.run(["bash", "-lc", "command -v sbatch"]).returncode != 0:
        r.cleanup()
        pytest.skip(f"{HOST} has no sbatch")
    yield r
    r.cleanup()
    runs._HOSTS.clear()


@pytest.fixture
def docker_remote(exp, monkeypatch):
    r = remote_ssh.make_remote(exp, monkeypatch, DOCKER_HOST, DOCKER_BASE)
    yield r
    r.cleanup()
    runs._HOSTS.clear()


def remote_env(remote, name: str) -> tuple[str, str]:
    """The YAML of the environment `name` on the host and the identity kind it records."""
    if name == "bare":
        return "bare", "bare"
    if name == "venv":
        path = f"{remote.scratch}/venv"
        remote.sh(f'~/.local/bin/uv venv -q "{path}"')
        return f"{{kind: venv, path: {path}}}", "venv"
    if name == "uv":
        return "{kind: uv}", "uv"
    if name == "conda":
        return "{kind: conda, name: base}", "conda"
    if name == "modules":
        return "{kind: modules, load: [acadus-test/1.0], purge: true, inner: {kind: uv}}", "modules"
    if name == "podman":
        return f"{{kind: podman, image: '{PYTHON_IMAGE}'}}", "podman"
    if name == "apptainer":
        return APPTAINER, "apptainer"
    if name == "docker":
        return f"{{kind: docker, image: '{PYTHON_IMAGE}'}}", "docker"
    raise AssertionError(name)


def run_matrix_case(exp, remote, capsys, name: str, *, scheduler: str | None = None, scheduler_state: str | None = None) -> None:
    env, kind = remote_env(remote, name)
    write_project(exp)
    remote.set_target("", env, scheduler)
    code, out = cli_json(capsys, "run", "mx", "--target", remote.target)
    assert code == 0, out
    rec = check_run(exp, capsys, out, kind, scheduler_state=scheduler_state)
    assert rec["target"]["host"]["kind"] == "ssh"


@live
@needs_host
@pytest.mark.parametrize("name", ["bare", "venv", "uv", "conda", "modules", "podman", "apptainer"])
def test_werver_test_direct(exp, remote, capsys, name):
    run_matrix_case(exp, remote, capsys, name)


@live
@needs_host
def test_werver_test_direct_failing_and_cancelled(exp, remote, capsys):
    write_project(exp)
    remote.set_target("", "bare")
    failing_and_cancelled(exp, capsys, remote.target)


# werver-test, slurm --------------------------------------------------------------------------

@live
@needs_host
@pytest.mark.parametrize("name", ["bare", "uv", "conda", "modules", "apptainer"])
def test_werver_test_slurm(exp, slurm_remote, capsys, name):
    run_matrix_case(exp, slurm_remote, capsys, name, scheduler_state="COMPLETED")


@live
@needs_host
def test_werver_test_slurm_failing_and_cancelled(exp, slurm_remote, capsys):
    write_project(exp)
    slurm_remote.set_target("", "bare")
    failing_and_cancelled(exp, capsys, slurm_remote.target, scheduler_state_cancelled="CANCELLED")


# werver, docker ------------------------------------------------------------------------------

@live
@needs_docker_host
def test_werver_direct_docker(exp, docker_remote, capsys):
    run_matrix_case(exp, docker_remote, capsys, "docker")


@live
@needs_docker_host
def test_werver_direct_docker_with_gpus_all(exp, docker_remote, capsys):
    write_project(exp)
    exp.manifest(MANIFEST + "  - id: gpu\n    run: {kind: command, argv: [nvidia-smi, -L]}\n    artifacts: []\n")
    exp.commit_all()
    docker_remote.set_target("", f"{{kind: docker, image: '{PYTHON_IMAGE}', gpus: all}}")
    code, out = cli_json(capsys, "run", "gpu", "--target", docker_remote.target)
    assert code == 0 and out["state"] == "finished", out
    rec = exp.record(out["run_id"])
    assert runformat.schema_problems(rec, "run-record-2.schema.json") == []
    assert "GPU 0" in (exp.root / ".acadus" / "runs" / rec["stdout_file"]).read_text()


@live
@needs_docker_host
def test_werver_direct_docker_failing_and_cancelled(exp, docker_remote, capsys):
    write_project(exp)
    docker_remote.set_target("", f"{{kind: docker, image: '{PYTHON_IMAGE}'}}")
    failing_and_cancelled(exp, capsys, docker_remote.target)
