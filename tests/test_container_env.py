"""Command construction, identity, and checks of the docker and podman environments, with no daemon."""
import json
import os
import re

import pytest

from acadus_exp.compute import EnvSpec
from acadus_exp.environments import container
from acadus_exp.environments.docker import DockerEnvironment
from acadus_exp.environments.podman import PodmanEnvironment
from acadus_exp.interfaces import AcadusExpPluginError, Command, Environment, RunResult
from acadus_exp.runs import identity_record

DIGEST = "sha256:" + "a" * 64


class FakeHost:
    kind = "local"

    def __init__(self, answers=None):
        self.calls = []
        self.answers = answers or {}

    def run(self, argv, *, cwd=None, env=None, timeout=None, stdin=None):
        self.calls.append(list(argv))
        for prefix, result in self.answers.items():
            if " ".join(argv).startswith(prefix):
                return result(argv) if callable(result) else result
        return RunResult(1, "", "no answer")

    def exists(self, path):
        return os.path.exists(path)


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def make(cls, tmp_path, host=None, **options):
    options.setdefault("image", "img:1")
    e = cls(EnvSpec(cls.kind, options), host or FakeHost())
    e.code_dir = str(tmp_path / "code")
    return e


def opt_values(argv, flag):
    return [argv[i + 1] for i, a in enumerate(argv) if a == flag]


def test_docker_wrap_has_the_documented_shape(tmp_path):
    e = make(DockerEnvironment, tmp_path)
    assert isinstance(e, Environment) and e.project_python() == "python3"
    w = e.wrap(Command(("python3", "s.py", "--n", "1"), {"A": "secret", "B": "x"}), run_dir=str(tmp_path / "work" / "run:1+x"))
    a = list(w.argv)
    assert a[:5] == ["docker", "run", "--rm", "--init", "--name"] and a[5] == "acadus-run_1_x"
    assert a[-5:] == ["img:1", "python3", "s.py", "--n", "1"]
    assert opt_values(a, "--user") == [f"{os.getuid()}:{os.getgid()}"]
    assert opt_values(a, "--mount") == [f"type=bind,source={tmp_path / 'code'},target=/work",
                                        f"type=bind,source={tmp_path / 'work' / 'run:1+x'},target=/acadus/run"]
    assert opt_values(a, "-w") == ["/work"]
    envs = opt_values(a, "-e")
    assert {"A", "B", "ACADUS_RUN_ID", "ACADUS_PRODUCER_ID", "ACADUS_SEED", "ACADUS_PROJECT_ROOT=/work", "ACADUS_RUN_DIR=/acadus/run", "HOME=/tmp"} == set(envs)
    assert "secret" not in " ".join(a)


def test_run_dir_with_a_comma_cannot_be_mounted(tmp_path):
    e = make(DockerEnvironment, tmp_path)
    with pytest.raises(AcadusExpPluginError, match="contains ','"):
        e.wrap(Command(("x",)), run_dir="/r,1")


def test_mounts_in_the_wrapped_command(tmp_path):
    e = make(DockerEnvironment, tmp_path, mounts=("/data:/data:ro", "./cache:/cache", "vol:/v", "~/x:/x"))
    e.data_mounts = ("/ds:/ds:ro",)
    w = e.wrap(Command(("x",)), run_dir=str(tmp_path / "r"))
    mounts = opt_values(list(w.argv), "-v")
    assert mounts == ["/data:/data:ro", f"{tmp_path / 'code'}/cache:/cache", "vol:/v", f"{os.path.expanduser('~/x')}:/x", "/ds:/ds:ro"]
    assert "/data" in w.mounts and "vol" not in w.mounts and str(tmp_path / "code") in w.mounts


def test_cwd_is_under_the_code_mount(tmp_path):
    e = make(DockerEnvironment, tmp_path)
    assert opt_values(list(e.wrap(Command(("x",), cwd="sub/dir"), run_dir="/r").argv), "-w") == ["/work/sub/dir"]
    with pytest.raises(AcadusExpPluginError, match="leaves the code directory"):
        e.wrap(Command(("x",), cwd="../out"), run_dir="/r")


@pytest.mark.parametrize("gpus,expected", [("all", ["--gpus", "all"]), ("2", ["--gpus", "2"]), ("0,1", ["--gpus", '"device=0,1"']),
                                           ("device=1", ["--gpus", '"device=1"'])])
def test_docker_gpus(tmp_path, gpus, expected):
    a = list(make(DockerEnvironment, tmp_path, gpus=gpus).wrap(Command(("x",)), run_dir="/r").argv)
    i = a.index("--gpus")
    assert a[i:i + 2] == expected


@pytest.mark.parametrize("gpus,expected", [("all", ["nvidia.com/gpu=all"]), ("2", ["nvidia.com/gpu=0", "nvidia.com/gpu=1"]),
                                           ("1,3", ["nvidia.com/gpu=1", "nvidia.com/gpu=3"])])
def test_podman_gpus_use_cdi(tmp_path, gpus, expected):
    a = list(make(PodmanEnvironment, tmp_path, gpus=gpus).wrap(Command(("x",)), run_dir="/r").argv)
    assert opt_values(a, "--device") == expected and "--gpus" not in a


def test_no_gpus_by_default(tmp_path):
    a = list(make(DockerEnvironment, tmp_path).wrap(Command(("x",)), run_dir="/r").argv)
    assert "--gpus" not in a and "--device" not in a


def test_user_mapping_settings(tmp_path):
    def wrap(cls, **o):
        return list(make(cls, tmp_path, **o).wrap(Command(("x",)), run_dir="/r").argv)
    assert "--user" in wrap(DockerEnvironment)
    assert "--user" not in wrap(DockerEnvironment, user="off") and "HOME=/tmp" not in wrap(DockerEnvironment, user="off")
    assert opt_values(wrap(DockerEnvironment, user="1000:100"), "--user") == ["1000:100"]
    p = wrap(PodmanEnvironment)
    assert "--user" not in p and "--userns=keep-id" not in p
    p = wrap(PodmanEnvironment, user="1000:100")
    assert "--userns=keep-id" in p and opt_values(p, "--user") == ["1000:100"]


def test_extra_args_come_before_the_image(tmp_path):
    a = list(make(PodmanEnvironment, tmp_path, extra_args=("--shm-size", "2g", "--network=none")).wrap(Command(("x",)), run_dir="/r").argv)
    assert a[:2] == ["podman", "run"]
    assert a[a.index("--shm-size"):a.index("img:1")] == ["--shm-size", "2g", "--network=none"]


def test_a_variable_named_home_is_passed_by_name_without_the_user_mapping(tmp_path):
    a = list(make(DockerEnvironment, tmp_path, user="off").wrap(Command(("x",), {"HOME": "/h"}), run_dir="/r").argv)
    assert "HOME" in opt_values(a, "-e")


# --- identity ---------------------------------------------------------------------------------

def inspect_answer(digests=(f"docker.io/lib/img@{DIGEST}",), image_id="sha256:" + "b" * 64):
    return RunResult(0, f"{image_id} {json.dumps(list(digests))}\n")


def test_identity_is_the_repo_digest_and_the_python_version(tmp_path):
    host = FakeHost({"docker image inspect": inspect_answer(), "docker run": RunResult(0, "3.12.4\n"), "docker --version": RunResult(0, "Docker 27\n")})
    e = make(DockerEnvironment, tmp_path, host)
    ident = e.identity()
    assert ident["image_digest"] == DIGEST and ident["interpreter_version"] == "3.12.4" and ident["image"] == "img:1"
    rec = identity_record("docker", ident)
    assert rec["kind"] == "docker" and rec["identity"] == f"image={DIGEST}"
    assert rec["details"]["interpreter_version"] == "3.12.4" and "image_digest" not in rec["details"]
    probe = [c for c in host.calls if c[1] == "run"][0]
    assert probe[:6] == ["docker", "run", "--rm", "--entrypoint", "python3", "img:1"]


def test_the_python_version_is_cached_per_digest(tmp_path):
    host = FakeHost({"docker image inspect": inspect_answer(), "docker run": RunResult(0, "3.11.0\n")})
    make(DockerEnvironment, tmp_path, host).identity()
    host2 = FakeHost({"docker image inspect": inspect_answer()})
    assert make(DockerEnvironment, tmp_path, host2).identity()["interpreter_version"] == "3.11.0"
    assert not [c for c in host2.calls if c[1] == "run"]


def test_without_a_repo_digest_the_image_id_is_the_digest(tmp_path):
    host = FakeHost({"docker image inspect": inspect_answer(digests=(), image_id="c" * 64), "docker run": RunResult(0, "3.12.0\n")})
    assert make(DockerEnvironment, tmp_path, host).identity()["image_digest"] == "sha256:" + "c" * 64


def test_an_image_without_python_still_has_an_identity_and_a_problem(tmp_path):
    host = FakeHost({"docker image inspect": inspect_answer(), "docker run": RunResult(127, "", "not found")})
    ident = make(DockerEnvironment, tmp_path, host).identity()
    assert ident["interpreter_version"] is None and "neither python3 nor python" in ident["problem"]
    assert identity_record("docker", ident)["identity"] == f"image={DIGEST}"
    assert [c[4] for c in host.calls if c[1] == "run"] == ["python3", "python"]


def test_pull_missing_pulls_only_when_the_image_is_absent(tmp_path):
    state = {"present": False}

    def inspect(argv):
        return inspect_answer() if state["present"] else RunResult(1, "", "no such image")

    def pull(argv):
        state["present"] = True
        return RunResult(0)
    host = FakeHost({"docker image inspect": inspect, "docker pull": pull, "docker run": RunResult(0, "3.12.0\n")})
    make(DockerEnvironment, tmp_path, host).identity()
    assert ["docker", "pull", "--quiet", "img:1"] in host.calls
    host = FakeHost({"docker image inspect": inspect_answer(), "docker pull": pull, "docker run": RunResult(0, "3.12.0\n")})
    make(DockerEnvironment, tmp_path, host).identity()
    assert not [c for c in host.calls if c[1] == "pull"]


def test_pull_always_pulls_first(tmp_path):
    host = FakeHost({"docker image inspect": inspect_answer(), "docker pull": RunResult(0), "docker run": RunResult(0, "3.12.0\n")})
    make(DockerEnvironment, tmp_path, host, pull="always").identity()
    assert host.calls[0][:3] == ["docker", "pull", "--quiet"]


def test_pull_never_fails_for_an_absent_image(tmp_path):
    host = FakeHost({"docker image inspect": RunResult(1, "", "no such image")})
    with pytest.raises(AcadusExpPluginError, match="pull is 'never'"):
        make(DockerEnvironment, tmp_path, host, pull="never").identity()


def test_a_failed_pull_is_reported(tmp_path):
    host = FakeHost({"docker image inspect": RunResult(1), "docker pull": RunResult(1, "", "denied: requested access\nlast line")})
    with pytest.raises(AcadusExpPluginError, match="could not pull img:1: last line"):
        make(DockerEnvironment, tmp_path, host).identity()


def test_cleanup_removes_the_named_container(tmp_path):
    host = FakeHost({"docker rm": RunResult(1, "", "No such container")})
    make(DockerEnvironment, tmp_path, host).cleanup("/work/proj/run-1")
    assert host.calls == [["docker", "rm", "-f", "acadus-run-1"]]


# --- checks -----------------------------------------------------------------------------------

def statuses(checks):
    return {c["check"]: c["status"] for c in checks}


def test_check_reports_a_missing_binary(tmp_path):
    class Missing(FakeHost):
        def run(self, argv, **kw):
            from acadus_exp.interfaces import HostError
            raise HostError("no such program")
    assert statuses(make(DockerEnvironment, tmp_path, Missing()).check()) == {"docker": "failed"}


def test_check_reports_an_unreachable_daemon(tmp_path):
    host = FakeHost({"docker --version": RunResult(0, "Docker 27\n"), "docker info": RunResult(1, "", "Cannot connect to the Docker daemon")})
    res = make(DockerEnvironment, tmp_path, host).check()
    assert statuses(res) == {"docker": "ok", "daemon": "failed"} and "Cannot connect" in res[1]["message"]


def test_check_image_present_pullable_and_unknown(tmp_path):
    base = {"docker --version": RunResult(0, "Docker 27\n"), "docker info": RunResult(0, "27.0\n")}
    assert statuses(make(DockerEnvironment, tmp_path, FakeHost({**base, "docker image inspect": inspect_answer()})).check())["image"] == "ok"
    assert statuses(make(DockerEnvironment, tmp_path, FakeHost({**base, "docker image inspect": RunResult(1), "docker manifest": RunResult(0)})).check())["image"] == "ok"
    assert statuses(make(DockerEnvironment, tmp_path, FakeHost({**base, "docker image inspect": RunResult(1), "docker manifest": RunResult(1)})).check())["image"] == "warning"
    assert statuses(make(DockerEnvironment, tmp_path, FakeHost({**base, "docker image inspect": RunResult(1)}), pull="never").check())["image"] == "failed"


def test_check_gpus_warn_and_never_fail(tmp_path):
    base = {"docker --version": RunResult(0, "D\n"), "docker info --format {{.ServerVersion}}": RunResult(0, "27\n"),
            "docker image inspect": inspect_answer()}
    none = FakeHost({**base, "docker info --format {{json .Runtimes}}": RunResult(0, '{"runc":{}}')})
    assert statuses(make(DockerEnvironment, tmp_path, none, gpus="all").check())["gpus"] == "warning"
    some = FakeHost({**base, "docker info --format {{json .Runtimes}}": RunResult(0, '{"nvidia":{}}')})
    assert statuses(make(DockerEnvironment, tmp_path, some, gpus="all").check())["gpus"] == "ok"
    pod = {"podman --version": RunResult(0, "p\n"), "podman info": RunResult(0, "true\n"), "podman image inspect": inspect_answer(), "nvidia-ctk": RunResult(0, "nvidia.com/gpu=all\n")}
    assert statuses(make(PodmanEnvironment, tmp_path, FakeHost(pod), gpus="all").check())["gpus"] == "ok"
    pod["nvidia-ctk"] = RunResult(1)
    assert statuses(make(PodmanEnvironment, tmp_path, FakeHost(pod)).check()) == {"podman": "ok", "daemon": "ok", "image": "ok"}
    assert statuses(make(PodmanEnvironment, tmp_path, FakeHost(pod), gpus="all").check())["gpus"] == "warning"


def test_podman_reports_rootless(tmp_path):
    host = FakeHost({"podman --version": RunResult(0, "p\n"), "podman info": RunResult(0, "true\n"), "podman image inspect": inspect_answer()})
    assert "rootless" in make(PodmanEnvironment, tmp_path, host).check()[1]["message"]


def test_check_warns_about_a_missing_mount_source(tmp_path):
    host = FakeHost({"docker --version": RunResult(0, "D\n"), "docker info": RunResult(0, "27\n"), "docker image inspect": inspect_answer()})
    res = make(DockerEnvironment, tmp_path, host, mounts=("/no/such/dir:/d",)).check()
    assert res[-1]["check"] == "mounts" and res[-1]["status"] == "warning"


def test_gpu_devices_helper():
    assert container.gpu_devices("3") == ["0", "1", "2"] and container.gpu_devices("device=0,2") == ["0", "2"]
    assert re.fullmatch(r".*image-python\.json", str(container.cache_file()))
