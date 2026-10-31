"""The modules environment: detection, the prelude, identity, and inner environments, with a scripted host."""

import pytest

from acadus_exp.compute import EnvSpec
from acadus_exp.environments import modules as md
from acadus_exp.environments.modules import ModulesEnvironment, identity_modules, module_system, parse_module_list
from acadus_exp.interfaces import AcadusExpPluginError, Command, Environment, RunResult
from acadus_exp.runs import identity_record

LMOD = "INIT=/etc/profile.d/lmod.sh\nV=Modules based on Lua: Version 8.7.32\n"


class FakeHost:
    kind = "local"

    def __init__(self, detect=LMOD, listing="StdEnv\nacadus-test/1.0\n", python="3.12.1"):
        self.detect, self.listing, self.python, self.calls = detect, listing, python, []

    def run(self, argv, *, cwd=None, env=None, timeout=None, stdin=None):
        self.calls.append(list(argv))
        if argv[:2] == ["bash", "-c"] and argv[2] == md.DETECT:
            return RunResult(0, self.detect)
        if argv[:2] == ["bash", "-c"] and "module -t list" in argv[2]:
            return RunResult(0, self.listing)
        if argv[:2] == ["bash", "-c"] and 'exec "$@"' in argv[2]:  # the inner environment's probes, through ModuleHost
            return RunResult(0, self.python + "\n")
        if argv[:2] == ["bash", "-c"] and "module load" in argv[2]:
            return RunResult(1, "", "Lmod has detected the following error: unknown module") if "nope" in argv[2] else RunResult(0)
        return RunResult(1, "", "no answer")

    def exists(self, path):
        return False


def make(host=None, inner=None, **options):
    options.setdefault("load", ("acadus-test/1.0",))
    return ModulesEnvironment(EnvSpec("modules", options, inner), host or FakeHost())


def test_it_is_an_environment():
    assert isinstance(make(), Environment)


def test_the_prelude_defines_module_purges_and_loads():
    e = make(purge=True, load=("gcc/12", "python/3.12"))
    assert e.prelude() == ('[ "$(type -t module)" = function ] || . /etc/profile.d/lmod.sh >/dev/null 2>&1 || true', "module purge", "module load gcc/12 python/3.12")
    assert make().prelude()[-1] == "module load acadus-test/1.0" and len(make().prelude()) == 2


def test_wrap_puts_the_prelude_before_the_inner_prelude_and_keeps_the_argv():
    w = make().wrap(Command(("python3", "a.py")), run_dir="/r")
    assert w.argv == ("python3", "a.py") and w.prelude[-1] == "module load acadus-test/1.0"


def test_a_venv_inside_modules_adds_its_own_prelude_on_a_remote_host(tmp_path):
    class Remote(FakeHost):
        kind = "ssh"

        def exists(self, path):
            return True
    venv = EnvSpec("venv", {"path": "/envs/x"})
    e = make(Remote(), inner=venv)
    w = e.wrap(Command(("python", "a.py")), run_dir="/r")
    assert w.prelude[-2:] == ("export VIRTUAL_ENV=/envs/x", 'export PATH=/envs/x"/bin:$PATH"')
    assert e.project_python() == "/envs/x/bin/python"


def test_code_dir_reaches_the_inner_environment():
    e = make(inner=EnvSpec("uv", {"project": "sub"}))
    e.code_dir = "/code"
    assert e._inner().code_dir == "/code"


def test_identity_lists_the_loaded_modules_sorted_and_the_inner_python():
    ident = make().identity()
    assert ident["modules"] == "StdEnv,acadus-test/1.0" and ident["module_order"] == "StdEnv,acadus-test/1.0"
    assert ident["interpreter_version"] == "3.12.1" and ident["module_system"] == "lmod" and ident["inner_kind"] == "bare"
    rec = identity_record("modules", ident)
    assert rec["kind"] == "modules" and rec["identity"] == "modules=StdEnv,acadus-test/1.0;python=3.12.1"
    assert rec["details"]["module_order"] == "StdEnv,acadus-test/1.0" and "modules" not in rec["details"]


def test_a_requested_module_missing_from_the_list_is_an_error():
    with pytest.raises(AcadusExpPluginError, match="not in `module list`"):
        make(FakeHost(listing="StdEnv\n"), load=("gcc/12",)).identity()


def test_a_module_system_is_required():
    with pytest.raises(AcadusExpPluginError, match="no module system"):
        make(FakeHost(detect="NONE\n")).prelude()


def test_a_failing_load_names_the_error():
    class Bad(FakeHost):
        def run(self, argv, **kw):
            if argv[:2] == ["bash", "-c"] and "module -t list" in argv[2]:
                return RunResult(1, "", "Lmod has detected the following error: unknown module")
            return super().run(argv, **kw)
    with pytest.raises(AcadusExpPluginError, match="did not load.*unknown module"):
        make(Bad()).identity()


def test_check_tests_each_module_and_the_system():
    checks = make(load=("acadus-test/1.0", "nope/1")).check()
    by = {c["check"]: c for c in checks}
    assert by["module-system"]["status"] == "ok" and "lmod" in by["module-system"]["message"]
    assert by["module:acadus-test/1.0"]["status"] == "ok" and by["module:nope/1"]["status"] == "failed"
    assert make(FakeHost(detect="NONE\n")).check()[0]["status"] == "failed"


@pytest.mark.parametrize("text,expected", [
    ("Currently Loaded Modules:\n  StdEnv\n  gcc/12\n", ["StdEnv", "gcc/12"]),
    ("StdEnv\ngcc/12(default)\nfoo/1<aL>\n", ["StdEnv", "gcc/12", "foo/1"]),
    ("No modules loaded\n", []),
    ("Currently Loaded Modulefiles:\nfoo/1\n", ["foo/1"]),
])
def test_module_list_parsing(text, expected):
    assert parse_module_list(text) == expected


def test_identity_helpers_and_system_detection():
    assert identity_modules(["b/2", "a/1"]) == "a/1,b/2" and identity_modules([]) == "none" and identity_modules(["a;b=c"]) == "a_b_c"
    assert module_system("Modules based on Lua: Version 8.7") == "lmod"
    assert module_system("Modules Release 5.2.0 (2022-10-30)") == "environment-modules"
    assert module_system("???") == "unknown"
