"""A `remote_scenarios.Remote` for a real ssh alias (the sshd of the CI job, or a live host)."""
import os
import secrets
import sys

from acadus_exp import runs
from acadus_exp.compute import HostSpec
from acadus_exp.interfaces import HostPath
from acadus_exp.hosts.ssh import SshHost, quote_path

import remote_scenarios as sc

REAL_HOME = os.path.expanduser("~")  # the tests that use the exp fixture move HOME; ssh needs the real one


def make_remote(exp, monkeypatch, alias: str, base: str, *, user: str | None = None, interpreter: str | None = None,
                scheduler: str = "direct"):
    """`base` is a work area on the host (may start with `~/` or hold `$USER`); a folder with a random name under it is removed afterwards."""
    monkeypatch.setenv("HOME", REAL_HOME)
    runs._HOSTS.clear()
    host = SshHost(HostSpec("ssh", alias, user))
    tag = "tests-" + secrets.token_hex(4)
    workdir = f"{base}/{tag}/work"
    scratch = f"{base}/{tag}/scratch"

    def sh(script: str) -> str:
        res = host.run(["bash", "-c", script])
        assert res.returncode == 0, res.stderr
        return res.stdout

    sh(f"mkdir -p {quote_path(scratch)}")
    scratch_abs = host.resolve(scratch)

    def set_target(extra: str = "", env: str | None = None, scheduler_override: str | None = None) -> None:
        env = env or (f"{{kind: bare, interpreter: {interpreter}}}" if interpreter else "bare")
        exp.compute(f"targets:\n  rt:\n    host: {{ssh: {alias}}}\n    workdir: {workdir}\n    scheduler: {scheduler_override or scheduler}\n    env_vars: [ACADUS_TEST_SECRET]\n    env: {env}\n{extra}default: rt\n")

    remote = sc.Remote("rt", workdir, scratch_abs, sh, set_target, command=(sys.executable, "-m", "acadus_exp"))
    remote.host = host

    def cleanup() -> None:
        host.run(["rm", "-rf", HostPath(f"{base}/{tag}")])
        host.close()

    remote.cleanup = cleanup
    return remote
