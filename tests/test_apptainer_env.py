"""Command construction, identity, and checks of the apptainer environment, with no apptainer."""
import os

import pytest

from acadus_exp.compute import EnvSpec
from acadus_exp.environments import apptainer as ap
from acadus_exp.environments.apptainer import ApptainerEnvironment
from acadus_exp.interfaces import AcadusExpPluginError, Command, Environment, RunResult
from acadus_exp.runs import identity_record

DIGEST = "sha256:" + "b" * 64


class FakeHost:
    kind = "local"

    def __init__(self, answers=None, exe="/usr/bin/apptainer"):
        self.calls, self.answers, self.exe = [], answers or {}, exe

    def run(self, argv, *, cwd=None, env=None, timeout=None, stdin=None):
        self.calls.append((list(argv), env))
        text = " ".join(str(a) for a in argv)
        if argv[:2] == ["sh", "-c"] and "command -v" in argv[2]:
            return RunResult(0, self.exe + "\n") if self.exe and argv[-1] == "apptainer" else RunResult(1)
        for prefix, result in self.answers.items():
            if prefix in text:
                return result(argv) if callable(result) else result
        return RunResult(1, "", "no answer")

    def exists(self, path):
        return os.path.exists(path)


@pytest.fixture(autouse=True)
def cache(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def make(tmp_path, host=None, **options):
    options.setdefault("image", "docker://python:3.12-slim")
    options.setdefault("cache", str(tmp_path / "sifcache"))
    e = ApptainerEnvironment(EnvSpec("apptainer", options), host or FakeHost(registry_answers()))
    e.code_dir = str(tmp_path / "code")
    return e


def registry_answers(**more):
    return {"urllib": RunResult(0, f"REPO=docker://python\nDIGEST={DIGEST}\n"), "pull": RunResult(0, "pulled\n"),
            "--cleanenv": RunResult(0, "3.12.4\n"), "--version": RunResult(0, "apptainer version 1.4.5\n"), **more}


def test_it_is_an_environment(tmp_path):
    assert isinstance(make(tmp_path), Environment)


def test_the_line_binds_the_code_and_run_directories_and_cleans_the_environment(tmp_path):
    e = make(tmp_path)
    w = e.wrap(Command(("python3", "scripts/a.py"), {"TOKEN": "hunter2"}), run_dir=str(tmp_path / "run"))
    argv = list(w.argv)
    sif = f"{tmp_path}/sifcache/sif/sha256-{'b' * 64}.sif"
    assert argv[:3] == ["/usr/bin/apptainer", "exec", "--cleanenv"] and "--nv" not in argv
    assert argv[argv.index("--pwd") + 1] == "/work"
    binds = [argv[i + 1] for i, a in enumerate(argv) if a == "--bind"]
    assert binds == [f"{tmp_path}/code:/work", f"{tmp_path}/run:/acadus/run"]
    assert argv[-3:] == [sif, "python3", "scripts/a.py"] or argv[-4:-2] == [sif, "python3"]
    assert argv.index(sif) < argv.index("python3")
    assert "hunter2" not in " ".join(argv) and "TOKEN" not in " ".join(argv)


def test_variables_pass_by_name_through_the_prelude(tmp_path):
    w = make(tmp_path).wrap(Command(("python3", "a.py"), {"TOKEN": "hunter2", "bad-name": "x"}), run_dir=str(tmp_path / "run"))
    text = "\n".join(w.prelude)
    assert 'if [ "${TOKEN+x}" = x ]; then export APPTAINERENV_TOKEN="$TOKEN"; fi' in text
    assert "ACADUS_RUN_ID" in text and "SLURM_JOB_ID" in text and "bad-name" not in text and "hunter2" not in text
    assert "export APPTAINERENV_ACADUS_PROJECT_ROOT=/work APPTAINERENV_ACADUS_RUN_DIR=/acadus/run" in text
    assert "CUDA_VISIBLE_DEVICES" not in text


def test_nv_and_gpus_add_the_flag_and_pass_the_device_variables(tmp_path):
    w = make(tmp_path, nv=True).wrap(Command(("nvidia-smi", "-L")), run_dir=str(tmp_path / "run"))
    assert "--nv" in w.argv and "CUDA_VISIBLE_DEVICES" in "\n".join(w.prelude)


def test_the_cache_folders_are_exported_and_created(tmp_path):
    w = make(tmp_path).wrap(Command(("true",)), run_dir=str(tmp_path / "run"))
    cache = str(tmp_path / "sifcache")
    assert w.env == {"APPTAINER_CACHEDIR": f"{cache}/oci", "APPTAINER_TMPDIR": f"{cache}/tmp",
                     "SINGULARITY_CACHEDIR": f"{cache}/oci", "SINGULARITY_TMPDIR": f"{cache}/tmp"}
    assert f"mkdir -p {cache}/oci {cache}/tmp" in w.prelude[0]


def test_mounts_data_mounts_cwd_and_extra_args(tmp_path):
    e = make(tmp_path, mounts=("/data/in:/in:ro", "rel:/rel"), extra_args=("--writable-tmpfs",))
    e.data_mounts = ("/shared/imagenet:/shared/imagenet:ro",)
    argv = list(e.wrap(Command(("true",), cwd="sub"), run_dir=str(tmp_path / "run")).argv)
    binds = [argv[i + 1] for i, a in enumerate(argv) if a == "--bind"]
    assert "/data/in:/in:ro" in binds and f"{tmp_path}/code/rel:/rel" in binds and "/shared/imagenet:/shared/imagenet:ro" in binds
    assert argv[argv.index("--pwd") + 1] == "/work/sub" and "--writable-tmpfs" in argv
    assert argv.index("--writable-tmpfs") < argv.index(f"{tmp_path}/sifcache/sif/sha256-{'b' * 64}.sif")


def test_a_working_directory_outside_the_code_is_refused(tmp_path):
    with pytest.raises(AcadusExpPluginError, match="leaves the code directory"):
        make(tmp_path).wrap(Command(("true",), cwd="../x"), run_dir=str(tmp_path / "run"))


def test_a_comma_or_colon_in_a_bind_path_is_refused(tmp_path):
    e = make(tmp_path)
    with pytest.raises(AcadusExpPluginError, match="--bind"):
        e.wrap(Command(("true",)), run_dir=str(tmp_path / "a,b"))


def test_identity_is_the_registry_digest_and_the_image_is_pulled_once_by_digest(tmp_path):
    host = FakeHost(registry_answers())
    e = make(tmp_path, host)
    ident = e.identity()
    assert ident["image_digest"] == DIGEST and ident["interpreter_version"] == "3.12.4" and ident["digest_source"] == "registry"
    pulls = [c for c, _ in host.calls if c[:2] == ["bash", "-c"] and ap.PULL_SCRIPT in c]
    assert len(pulls) == 1 and pulls[0][5] == f"docker://python@{DIGEST}"
    e.wrap(Command(("true",)), run_dir=str(tmp_path / "run"))
    assert len([c for c, _ in host.calls if ap.PULL_SCRIPT in c]) == 1  # wrap reuses the resolved image
    rec = identity_record("apptainer", ident)
    assert rec["identity"] == f"image={DIGEST}" and rec["details"]["interpreter_version"] == "3.12.4"


def test_a_digest_in_the_reference_needs_no_registry_call(tmp_path):
    host = FakeHost({"urllib": RunResult(0, f"REPO=docker://python\nDIGEST={DIGEST}\n"), "pull": RunResult(0, "cached\n"), "--cleanenv": RunResult(0, "3.12.4\n")})
    make(tmp_path, host, image=f"docker://python@{DIGEST}").identity()
    assert any(ap.DIGEST_SCRIPT in c for c, _ in host.calls)  # the script returns at once for a pinned reference


def test_when_the_registry_cannot_be_asked_the_identity_is_the_files_hash(tmp_path):
    h = "sha256:" + "c" * 64
    host = FakeHost({"urllib": RunResult(2, "", "cannot ask index.docker.io: offline"), "pull": RunResult(0, "pulled\n"),
                     "hashlib": RunResult(0, h + "\n"), "mv -f": RunResult(0), "--cleanenv": RunResult(0, "3.12.4\n")})
    host.run = host.run  # noqa: PLW0127
    e = make(tmp_path, host)
    ident = e.identity()
    assert ident["image_digest"] == h and ident["digest_source"] == "sif" and "offline" in ident["registry_problem"]


def test_a_sif_file_is_identified_by_its_hash(tmp_path):
    (tmp_path / "code").mkdir()
    (tmp_path / "code" / "img.sif").write_bytes(b"x")
    h = "sha256:" + "d" * 64
    host = FakeHost({"hashlib": RunResult(0, h + "\n"), "--cleanenv": RunResult(0, "3.11.0\n")})
    e = make(tmp_path, host, image="img.sif")
    ident = e.identity()
    assert ident["image_digest"] == h and ident["digest_source"] == "file"
    argv = list(e.wrap(Command(("true",)), run_dir=str(tmp_path / "run")).argv)
    assert f"{tmp_path}/code/img.sif" in argv
    assert not any(ap.PULL_SCRIPT in c for c, _ in host.calls)


def test_a_missing_sif_and_an_unsupported_scheme_are_errors(tmp_path):
    with pytest.raises(AcadusExpPluginError, match="does not exist"):
        make(tmp_path, FakeHost(), image="/nowhere/x.sif").identity()
    with pytest.raises(AcadusExpPluginError, match="not supported"):
        make(tmp_path, FakeHost(), image="oras://r/x:1").identity()


def test_without_apptainer_on_the_login_path_the_job_runs_the_pinned_reference(tmp_path):
    host = FakeHost({"urllib": RunResult(0, f"REPO=docker://python\nDIGEST={DIGEST}\n")}, exe=None)
    e = make(tmp_path, host)
    ident = e.identity()
    assert ident["image_digest"] == DIGEST and "not on the host's login PATH" in ident["problem"]
    argv = list(e.wrap(Command(("true",)), run_dir=str(tmp_path / "run")).argv)
    assert argv[0] == "apptainer" and f"docker://python@{DIGEST}" in argv


def test_singularity_is_the_fallback_program(tmp_path):
    class Host(FakeHost):
        def run(self, argv, **kw):
            if argv[:2] == ["sh", "-c"] and "command -v" in argv[2]:
                return RunResult(0, "/usr/bin/singularity\n") if argv[-1] == "singularity" else RunResult(1)
            return super().run(argv, **kw)
    assert make(tmp_path, Host(registry_answers())).find_exe() == "/usr/bin/singularity"


def test_check_reports_the_version_cache_and_a_trivial_exec(tmp_path):
    host = FakeHost({"true": RunResult(0), "--version": RunResult(0, "apptainer version 1.4.5\n"), "mkdir -p": RunResult(0),
                     "urllib": RunResult(0, f"REPO=docker://python\nDIGEST={DIGEST}\n")})
    checks = {c["check"]: c for c in make(tmp_path, host).check()}
    assert checks["apptainer"]["status"] == "ok" and checks["cache"]["status"] == "ok" and checks["image"]["status"] == "ok"
    assert "tiny image" in checks["image"]["message"]


def test_check_failures_name_user_namespaces_and_a_missing_program(tmp_path):
    host = FakeHost({"true": RunResult(255, "", "FATAL: could not use user namespace: permission denied"), "--version": RunResult(0, "v\n"),
                     "mkdir -p": RunResult(0), "urllib": RunResult(2, "", "offline")})
    checks = {c["check"]: c for c in make(tmp_path, host).check()}
    assert checks["image"]["status"] == "failed" and "user namespaces" in checks["image"]["message"]
    gone = make(tmp_path, FakeHost({}, exe=None)).check()
    assert gone[0]["status"] == "failed" and "singularity" in gone[0]["message"]
