"""Tests against real hosts (marker `live`). Never run in CI.

Set `ACADUS_EXP_LIVE_HOST` to an ssh alias to run them (the owner's testbed uses `werver-test`: an account without
sudo or docker, a work area at `/scratch/acadus-test`, uv in `~/.local/bin`, Miniforge in `~/miniforge3`, rootless
podman). `ACADUS_EXP_LIVE_BASE` is the work area (default `/scratch/$USER`). `ACADUS_EXP_LIVE_DOCKER_HOST` names a host with
Docker for the docker tests (the testbed's `werver`), with `ACADUS_EXP_LIVE_DOCKER_BASE` as its work area
(default `~/work/acadus-exp-tests`). Each test removes the folder it makes on the host.
"""
import os

import pytest

import remote_scenarios as sc
import remote_ssh
from acadus_exp import runs

HOST = os.environ.get("ACADUS_EXP_LIVE_HOST")
BASE = os.environ.get("ACADUS_EXP_LIVE_BASE", "/scratch/$USER")
DOCKER_HOST = os.environ.get("ACADUS_EXP_LIVE_DOCKER_HOST")
DOCKER_BASE = os.environ.get("ACADUS_EXP_LIVE_DOCKER_BASE", "~/work/acadus-exp-tests")
PYTHON_IMAGE = "docker.io/library/python:3.12-slim"
live = pytest.mark.skipif(not HOST, reason="ACADUS_EXP_LIVE_HOST is not set")
docker_live = pytest.mark.skipif(not DOCKER_HOST, reason="ACADUS_EXP_LIVE_DOCKER_HOST is not set")
pytestmark = pytest.mark.live


@pytest.fixture
def remote(exp, monkeypatch):
    r = remote_ssh.make_remote(exp, monkeypatch, HOST, BASE)
    yield r
    r.cleanup()
    runs._HOSTS.clear()


@pytest.fixture
def docker_remote(exp, monkeypatch):
    r = remote_ssh.make_remote(exp, monkeypatch, DOCKER_HOST, DOCKER_BASE)
    yield r
    r.cleanup()
    runs._HOSTS.clear()


@live
def test_a_full_run_with_code_sync_of_a_dirty_tree(exp, remote, capsys, monkeypatch):
    sc.full_run(exp, remote, capsys, monkeypatch)


@live
def test_the_second_run_links_unchanged_files(exp, remote, capsys, monkeypatch):
    sc.hard_links(exp, remote, capsys, monkeypatch)


@live
def test_detach_then_status_from_a_new_process(exp, remote, capsys):
    sc.detach_then_status(exp, remote, capsys)


@live
def test_cancel(exp, remote, capsys):
    sc.cancel(exp, remote, capsys)


@live
def test_a_data_mapping(exp, remote, capsys):
    sc.data_mapping(exp, remote, capsys)


@live
def test_the_uv_environment_with_uv_off_the_path(exp, remote, capsys):
    rec = sc.environment_run(exp, remote, capsys, "{kind: uv}", kind="uv")  # found at ~/.local/bin/uv
    assert "python=" in rec["environment_identity"]["identity"] and "lock=" in rec["environment_identity"]["identity"]


@live
def test_the_uv_environment_with_an_exe_setting(exp, remote, capsys):
    sc.environment_run(exp, remote, capsys, "{kind: uv, exe: '~/.local/bin/uv'}", kind="uv")


@live
def test_a_conda_environment(exp, remote, capsys):
    rec = sc.environment_run(exp, remote, capsys, "{kind: conda, name: base}", kind="conda")
    assert "lock=" in rec["environment_identity"]["identity"]


@live
def test_a_rootless_podman_environment(exp, remote, capsys):
    rec = sc.environment_run(exp, remote, capsys, f"{{kind: podman, image: '{PYTHON_IMAGE}'}}", kind="podman")
    assert rec["environment_identity"]["identity"].startswith("image=sha256:")


@live
def test_a_data_mapping_inside_podman(exp, remote, capsys):
    sc.data_mapping(exp, remote, capsys, f"{{kind: podman, image: '{PYTHON_IMAGE}'}}")


@live
def test_targets_check_on_the_testbed(exp, remote, capsys):
    sc.setup_project(exp, remote, dirty=False)
    code, out = sc.cli_json(capsys, "targets", "check", "rt")
    checks = {c["check"]: c for c in out["checks"]}
    assert code == 0 and all(checks[n]["status"] == "ok" for n in ("connection", "helper-python", "rsync", "git", "workdir")), out["checks"]


@live
def test_an_unreachable_host(exp, remote, capsys):
    sc.unreachable(exp, remote, capsys)


@docker_live
def test_a_docker_environment(exp, docker_remote, capsys):
    sc.environment_run(exp, docker_remote, capsys, f"{{kind: docker, image: '{PYTHON_IMAGE}'}}", kind="docker")


@docker_live
def test_a_data_mapping_inside_docker(exp, docker_remote, capsys):
    sc.data_mapping(exp, docker_remote, capsys, f"{{kind: docker, image: '{PYTHON_IMAGE}'}}")


@docker_live
def test_docker_with_gpus_all_lists_the_gpu(exp, docker_remote, capsys):
    text = sc.gpu_run(exp, docker_remote, capsys, f"{{kind: docker, image: '{PYTHON_IMAGE}', gpus: all}}")
    assert "GPU 0" in text
