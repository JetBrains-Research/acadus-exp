"""The registry, the interfaces' contracts, and the built-in runners."""
import subprocess
import sys
import textwrap
from types import SimpleNamespace

import pytest

from acadus_exp import interfaces, registry
from acadus_exp.interfaces import (
    API_VERSION,
    Command,
    Host,
    JobHandle,
    JobState,
    Runner,
    Scheduler,
)
from acadus_exp.manifest import parse_manifest_text, resolve_params
from acadus_exp.runners import CommandRunner, PythonRunner


class FakeEP:
    def __init__(self, name, value, loader, dist="fake-dist"):
        self.name, self.value = name, value
        self._loader = loader
        self.dist = SimpleNamespace(name=dist)

    def load(self):
        return self._loader()


def eps(**by_group):
    def entry_points(group):
        return by_group.get(group, [])
    return entry_points


class GoodHost:
    kind = "fake"
    api_version = API_VERSION

    def run(self, argv, **kw): ...
    def put(self, local, remote, **kw): ...
    def get(self, remote, local, **kw): ...
    def exists(self, remote): ...


def test_builtins_are_found_without_entry_points():
    reg = registry.discover(entry_points=eps())
    assert reg.kinds("runner") == ("python", "command")
    assert reg.get("runner", "python") is PythonRunner
    assert reg.problems() == []
    assert reg.kinds("host") == ("local", "ssh")
    assert reg.kinds("scheduler") == ("direct", "slurm")
    assert reg.kinds("environment") == ("bare", "venv", "uv", "conda", "docker", "podman", "apptainer", "modules")


def test_the_installed_package_registers_its_own_builtins_without_duplicates():
    reg = registry.discover()  # the real entry points of this checkout
    assert [p.name for p in reg.plugins["runner"]] == ["python", "command"]
    assert reg.problems() == []


def test_a_third_party_host_is_discovered():
    reg = registry.discover(entry_points=eps(**{"acadus_exp.hosts": [FakeEP("fake", "pkg:GoodHost", lambda: GoodHost)]}))
    assert reg.get("host", "fake") is GoodHost
    d = reg.to_dict()["hosts"][-1]
    assert d == {"name": "fake", "value": "pkg:GoodHost", "source": "fake-dist", "status": "ok", "api_version": 1}


def test_incompatible_api_version_is_reported_not_loaded():
    class Old(GoodHost):
        api_version = 0
    reg = registry.discover(entry_points=eps(**{"acadus_exp.hosts": [FakeEP("old", "p:Old", lambda: Old)]}))
    assert reg.kinds("host") == ("local", "ssh")
    (p,) = reg.problems()
    assert p.severity == "warning" and "incompatible" in p.message and "api_version 0" in p.message
    with pytest.raises(KeyError, match="incompatible"):
        reg.get("host", "old")


def test_plugin_that_raises_on_import_is_isolated():
    def boom():
        raise RuntimeError("no module named torch")

    def exits():
        raise SystemExit(3)

    reg = registry.discover(entry_points=eps(**{"acadus_exp.hosts": [FakeEP("a", "p:A", boom), FakeEP("b", "p:B", exits), FakeEP("ok", "p:G", lambda: type("ok", (GoodHost,), {"kind": "ok"}))]}))
    assert reg.kinds("host") == ("local", "ssh", "ok")
    msgs = [p.message for p in reg.problems()]
    assert any("RuntimeError: no module named torch" in m for m in msgs)
    assert any("SystemExit" in m for m in msgs)


def test_plugin_without_version_or_operations_is_broken():
    class NoVersion:
        def command(self, *a, **k): ...

    class NoOps:
        kind = "x"
        api_version = API_VERSION
        def run(self, *a, **k): ...

    class WrongKind(GoodHost):
        kind = "other"

    reg = registry.discover(entry_points=eps(**{"acadus_exp.hosts": [
        FakeEP("nv", "p:N", lambda: NoVersion), FakeEP("x", "p:O", lambda: NoOps), FakeEP("k", "p:K", lambda: WrongKind)]}))
    reasons = {p.name: p.reason for p in reg.plugins["host"]}
    assert "no integer api_version" in reasons["nv"]
    assert "lacks the operations: put, get, exists" in reasons["x"]
    assert "differs from the entry point name" in reasons["k"]


def test_name_clash_with_a_builtin_keeps_the_builtin():
    class Evil:
        kind = "python"
        api_version = API_VERSION
        def command(self, *a, **k): ...
    reg = registry.discover(entry_points=eps(**{"acadus_exp.runners": [FakeEP("python", "evil:Evil", lambda: Evil)]}))
    assert reg.get("runner", "python") is PythonRunner
    assert [p.status for p in reg.plugins["runner"]] == ["ok", "ok", "shadowed"]
    assert "already taken by builtin" in reg.problems()[0].message


def test_entry_point_enumeration_failure_is_reported():
    def bad(group):
        raise OSError("corrupt metadata")
    reg = registry.discover(entry_points=bad)
    assert any("cannot read entry points: corrupt metadata" in p.message for p in reg.problems())
    assert reg.kinds("runner") == ("python", "command")


def test_a_broken_builtin_is_an_error():
    reg = registry.discover(entry_points=eps(), builtins={"runner": {"nope": "acadus_exp.missing_module:X"}})
    (p,) = reg.problems()
    assert p.severity == "error" and "ModuleNotFoundError" in p.message


def test_get_unknown_kind():
    reg = registry.discover(entry_points=eps())
    with pytest.raises(KeyError, match="available: python, command"):
        reg.get("runner", "julia")


def test_real_distribution_metadata_is_read(tmp_path):
    """A dist-info folder on sys.path, loaded in a fresh interpreter, ends up in the registry."""
    site = tmp_path / "site"
    (site / "fakeplug").mkdir(parents=True)
    (site / "fakeplug" / "__init__.py").write_text(textwrap.dedent("""
        from acadus_exp.interfaces import API_VERSION
        class H:
            kind = "fakehost"
            api_version = API_VERSION
            def run(self, *a, **k): ...
            def put(self, *a, **k): ...
            def get(self, *a, **k): ...
            def exists(self, *a, **k): ...
        class Old(H):
            kind = "oldhost"
            api_version = 99
    """))
    (site / "fakeplug").joinpath("bad.py").write_text("raise ImportError('missing dependency')\n")
    dist = site / "fakeplug-1.0.dist-info"
    dist.mkdir()
    (dist / "METADATA").write_text("Metadata-Version: 2.1\nName: fakeplug\nVersion: 1.0\n")
    (dist / "entry_points.txt").write_text("[acadus_exp.hosts]\nfakehost = fakeplug:H\noldhost = fakeplug:Old\nbroken = fakeplug.bad:X\n")
    code = "import json; from acadus_exp import registry; r = registry.discover(); print(json.dumps(r.to_dict()['hosts']))"
    out = subprocess.run([sys.executable, "-c", code], env={"PYTHONPATH": str(site), "PATH": ""}, capture_output=True, text=True, check=True).stdout
    import json
    hosts = {h["name"]: h for h in json.loads(out)}
    assert hosts["fakehost"]["status"] == "ok" and hosts["fakehost"]["source"] == "fakeplug"
    assert hosts["oldhost"]["status"] == "incompatible"
    assert hosts["broken"]["status"] == "broken" and "missing dependency" in hosts["broken"]["reason"]


# --- interfaces ---------------------------------------------------------------------------------


def test_protocols_are_runtime_checkable():
    assert isinstance(PythonRunner(), Runner)
    assert isinstance(GoodHost(), Host)
    assert not isinstance(object(), Scheduler)
    assert set(interfaces.REQUIRED_OPERATIONS) == set(registry.GROUPS) == set(interfaces.INTERFACES)
    for name, ops in interfaces.REQUIRED_OPERATIONS.items():
        proto = interfaces.INTERFACES[name]
        assert all(callable(getattr(proto, op)) and getattr(proto, op).__doc__ for op in ops), name


def test_the_operations_match_the_plan():
    assert interfaces.REQUIRED_OPERATIONS == {
        "runner": ("command",),
        "host": ("run", "put", "get", "exists"),
        "scheduler": ("submit", "status", "cancel", "logs"),
        "environment": ("wrap", "identity"),
        "tracker": ("start", "log_params", "log_metrics", "finish", "import_run"),
    }


def test_job_states_and_handles():
    assert {s.value for s in JobState} == {"queued", "running", "finished", "failed", "cancelled", "lost"}
    assert not JobState.RUNNING.terminal and not JobState.QUEUED.terminal
    assert all(s.terminal for s in (JobState.FINISHED, JobState.FAILED, JobState.CANCELLED, JobState.LOST))
    h = JobHandle("slurm", "123", "/w/p/r1", {"cluster": "x"})
    assert JobHandle.from_dict(h.to_dict()) == h


def test_command_record_form_hides_env_values():
    c = Command(("python3", "s.py"), {"TOKEN": "secret", "A": "1"}, None, ("s.py",))
    assert c.to_dict() == {"argv": ["python3", "s.py"], "cwd": None, "inputs": ["s.py"], "env": ["A", "TOKEN"]}
    assert c.to_dict(redact_env=False)["env"] == {"TOKEN": "secret", "A": "1"}


# --- runners --------------------------------------------------------------------------------------


def producer(yaml_body):
    m = parse_manifest_text("version: 2\nproducers:\n" + textwrap.indent(textwrap.dedent(yaml_body).strip(), "  "))
    assert m.problems == [], m.problems
    return m.producers[0]


PARAMS = """
- id: p
  run: {kind: python, script: s.py, args: [--fast]}
  env: {A: "1"}
  cwd: sub
  params: {lr: 0.1, name: {default: x}, flag: {default: true}}
"""


def test_python_runner_default_style_is_both():
    p = producer(PARAMS)
    cmd = PythonRunner().command(p, resolve_params(p, {"lr": "0.5"}).values)
    assert cmd.argv == ("python3", "s.py", "--fast", "--flag", "true", "--lr", "0.5", "--name", "x")
    assert cmd.env == {"A": "1", "ACADUS_PARAM_FLAG": "true", "ACADUS_PARAM_LR": "0.5", "ACADUS_PARAM_NAME": "x"}
    assert cmd.cwd == "sub" and cmd.inputs == ("s.py",)


def test_params_style_args_and_env():
    p = producer(PARAMS.replace("  cwd: sub", "  cwd: sub\n  params_style: args"))
    cmd = PythonRunner().command(p, resolve_params(p).values)
    assert cmd.env == {"A": "1"} and "--lr" in cmd.argv
    p = producer(PARAMS.replace("  cwd: sub", "  cwd: sub\n  params_style: env"))
    cmd = PythonRunner().command(p, resolve_params(p).values)
    assert cmd.argv == ("python3", "s.py", "--fast") and cmd.env["ACADUS_PARAM_LR"] == "0.1"


def test_interpreter_project_and_explicit():
    p = producer("- {id: p, script: s.py}")
    assert PythonRunner().command(p, {}, project_python="/venv/bin/python").argv == ("/venv/bin/python", "s.py")
    p = producer("- {id: p, run: {kind: python, script: s.py, interpreter: /opt/py}}")
    assert PythonRunner().command(p, {}, project_python="/venv/bin/python").argv == ("/opt/py", "s.py")


def test_command_runner_argv_and_shell():
    p = producer("- {id: p, run: {kind: command, argv: [./eval.sh, --full]}, params: {n: 3}}")
    cmd = CommandRunner().command(p, resolve_params(p).values)
    assert cmd.argv == ("./eval.sh", "--full", "--n", "3") and cmd.inputs == ()
    p = producer("- {id: p, run: {kind: command, shell: 'make data N=$ACADUS_PARAM_N'}, params: {n: 3}}")
    cmd = CommandRunner().command(p, resolve_params(p).values)
    assert cmd.argv == ("bash", "-c", "make data N=$ACADUS_PARAM_N", "acadus", "--n", "3")
    assert cmd.env == {"ACADUS_PARAM_N": "3"}


def test_param_values_with_spaces_stay_single_arguments():
    p = producer("- {id: p, run: {kind: command, argv: [echo]}, params: {msg: {default: 'a b  c'}}, params_style: args}")
    assert CommandRunner().command(p, resolve_params(p).values).argv == ("echo", "--msg", "a b  c")
