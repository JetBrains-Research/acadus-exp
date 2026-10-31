"""Scenarios that run a producer on a remote target, shared by three kinds of test.

`test_remote_pipeline.py` runs them against `fakehost.FakeSsh` (no server), `test_ssh_server.py` against the
sshd of the CI job, and `test_live.py` against a real host. A scenario gets a `Remote`, which says how to talk
to the host, and uses only the command line (`cli.main`), so it checks what a person would see.
"""
import json
import os
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from acadus_exp import cli, fingerprint

MANIFEST = """\
version: 2
producers:
  - id: rp
    run: {kind: python, script: scripts/rp.py, args: [conf/a.txt]}
    params:
      n: {default: 3, type: int}
    inputs: [data/in.txt, data/big/x.txt]
    artifacts:
      - {id: out, kind: figure, path: results/out.txt}
      - {id: acc, kind: value, path: results/m.json, selector: "$.acc", format: ".1%"}
  - id: sleepy
    run: {kind: python, script: scripts/sleepy.py}
    artifacts: []
"""

RP = """\
import json, os, sys
print("input:", open("data/in.txt").read().strip())
print("arg:", open(sys.argv[1]).read().strip())
print("secret:", os.environ.get("ACADUS_TEST_SECRET"))
print("root:", os.environ.get("ACADUS_PROJECT_ROOT"))
print("cwd:", os.getcwd())
if os.path.exists("data/big/x.txt"):
    print("big:", open("data/big/x.txt").read().strip())
os.makedirs("results", exist_ok=True)
json.dump({"acc": 0.5}, open("results/m.json", "w"))
open("results/out.txt", "w").write("out " + open("data/in.txt").read())
"""

SLEEPY = """\
import time
print("started", flush=True)
for i in range(600):
    time.sleep(0.1)
"""


@dataclass
class Remote:
    """How a scenario reaches the host. `sh(script)` runs a shell script there and returns its output;
    `workdir` is the work directory as the target spells it, `scratch` a folder on the host for test data."""

    target: str
    workdir: str
    scratch: str
    sh: Callable[[str], str]
    set_target: Callable[..., None]  # set_target(extra="", env=None): writes the target; `extra` is YAML lines under it, `env` the env value
    interpreter: str | None = None  # a bare environment's interpreter, None for the default
    command: tuple[str, ...] = (sys.executable, "-m", "acadus_exp")  # starts acadus-exp in a new process


def cli_json(capsys, *argv):
    code = cli.main(["-q", *argv])
    out = capsys.readouterr().out
    return code, json.loads(out.strip().splitlines()[-1])


def setup_project(exp, remote: Remote, *, dirty: bool = True) -> None:
    exp.manifest(MANIFEST)
    exp.write("scripts/rp.py", RP)
    exp.write("scripts/sleepy.py", SLEEPY)
    exp.write("data/in.txt", "input one\n")
    exp.write(".gitignore", "results/\n.acadus/jobs/\n.acadus/work/\n.acadus/runs/\n")
    remote.set_target("")
    exp.commit_all()
    if dirty:
        exp.write("data/in.txt", "input two, uncommitted\n")  # a tracked file with changes
        exp.write("conf/a.txt", "an argument file that git does not know\n")  # untracked, named by the producer's args


def local_inputs_hash(exp, rec: dict) -> str:
    decl = fingerprint.ProducerDecl.from_dict({"id": "rp", "script": "scripts/rp.py", "inputs": ["data/in.txt", "data/big/x.txt"],
                                               "args": ["conf/a.txt"], "env": {}, "artifacts": []})
    return fingerprint.inputs_hash(exp.root, decl, rec["environment_identity"], rec["params"], rec.get("seed"))


def full_run(exp, remote: Remote, capsys, monkeypatch) -> dict:
    """A run with `code: sync` of a dirty tree: output comes back, hashes agree, the code is shipped as the commit plus the changes."""
    monkeypatch.setenv("ACADUS_TEST_SECRET", "s3cret-value")
    setup_project(exp, remote)
    code, out = cli_json(capsys, "run", "rp", "--target", remote.target)
    assert code == 0 and out["state"] == "finished", out
    rec = exp.record(out["run_id"])
    assert rec["target"]["host"]["kind"] == "ssh" and rec["target"]["host"]["alias"]
    assert rec["produced_dirty"] is True and rec["patch_hash"] and len(rec["produced_at_commit"]) == 40
    stdout = (exp.root / ".acadus" / "runs" / rec["stdout_file"]).read_text()
    assert "input: input two, uncommitted" in stdout and "arg: an argument file that git does not know" in stdout
    assert "secret: s3cret-value" in stdout
    cwd = [ln for ln in stdout.splitlines() if ln.startswith("cwd: ")][0][5:]
    root = [ln for ln in stdout.splitlines() if ln.startswith("root: ")][0][6:]
    assert cwd == root == rec["cwd"] and cwd.endswith("/code") and "/proj/" in cwd  # the code runs in its own copy on the host
    assert (exp.root / "results" / "out.txt").read_text() == "out input two, uncommitted\n"
    assert set(rec["outputs_hash"]) == {"out", "acc"}
    assert rec["outputs_hash"]["out"] == fingerprint.hash_file(exp.root / "results" / "out.txt")
    assert rec["inputs_hash"] == local_inputs_hash(exp, rec)
    assert any("uncommitted file" in w for w in out["warnings"])
    return out


def hard_links(exp, remote: Remote, capsys, monkeypatch) -> None:
    """A second run links the files that did not change to the first run's copy; the patched files are private copies."""
    first = full_run(exp, remote, capsys, monkeypatch)
    code, second = cli_json(capsys, "run", "rp", "--target", remote.target)
    assert code == 0 and second["state"] == "finished", second
    a, b = exp.record(first["run_id"])["cwd"], exp.record(second["run_id"])["cwd"]
    assert a != b
    links = int(remote.sh(f'stat -c %h "{b}/scripts/sleepy.py" 2>/dev/null || stat -f %l "{b}/scripts/sleepy.py"').strip())
    assert links >= 2  # unchanged file: shared with the earlier run
    assert remote.sh(f'cat "{a}/data/in.txt"') == "input two, uncommitted\n"
    assert remote.sh(f'cat "{b}/data/in.txt"') == "input two, uncommitted\n"
    marker = json.loads(remote.sh(f'cat "{b}/../code.json"'))
    assert marker["linked_from"] == first["run_id"] and marker["dirty"] in ("git-apply", "files")
    # editing the patched file in the new copy must not reach the old one
    remote.sh(f'echo changed >> "{b}/data/in.txt"')
    assert remote.sh(f'cat "{a}/data/in.txt"') == "input two, uncommitted\n"


def detach_then_status(exp, remote: Remote, capsys) -> None:
    """`--detach` returns at once; a status from a new process finalizes the run, fetches the output, and writes the record."""
    setup_project(exp, remote)
    code, out = cli_json(capsys, "run", "rp", "--target", remote.target, "--detach")
    assert code == 0 and out["detached"] is True and out["state"] in ("running", "queued"), out
    run_id = out["run_id"]
    assert (exp.root / ".acadus" / "jobs" / f"{run_id}.json").exists()
    final = None
    deadline = time.time() + 60
    while time.time() < deadline:
        p = subprocess.run([*remote.command, "--project", str(exp.root), "-q", "status", run_id],
                           capture_output=True, text=True, env=os.environ.copy())
        final = json.loads(p.stdout.strip().splitlines()[-1])
        if not final.get("active"):
            break
        time.sleep(0.3)
    assert final and final["state"] == "finished", final
    assert (exp.root / "results" / "out.txt").exists()
    assert exp.record(run_id)["outputs_hash"]["out"].startswith("sha256:")
    assert not (exp.root / ".acadus" / "jobs" / f"{run_id}.json").exists()


def cancel(exp, remote: Remote, capsys) -> None:
    setup_project(exp, remote, dirty=False)
    code, out = cli_json(capsys, "run", "sleepy", "--target", remote.target, "--detach")
    assert code == 0, out
    run_id = out["run_id"]
    deadline = time.time() + 30
    while time.time() < deadline:
        _, logs = cli_json(capsys, "logs", run_id)
        if "started" in logs.get("text", ""):
            break
        time.sleep(0.2)
    code, res = cli_json(capsys, "cancel", run_id)
    assert code == 0 and res["state"] == "cancelled", res
    code, again = cli_json(capsys, "cancel", run_id)
    assert again["status"] == "no-op"


def data_mapping(exp, remote: Remote, capsys, env: str | None = None) -> None:
    """A mapped data folder is linked, not shipped; its hash on the host equals the local hash of the same bytes."""
    setup_project(exp, remote, dirty=False)
    exp.write("conf/a.txt", "arg\n")
    exp.write("data/big/x.txt", "big bytes\n")
    exp.git("add", "-A")
    exp.git("commit", "-q", "-m", "more")
    host_dir = f"{remote.scratch}/bigdata"
    remote.sh(f'mkdir -p "{host_dir}" && printf "big bytes\\n" > "{host_dir}/x.txt"')
    remote.set_target(f"    data: {{data/big: {host_dir}}}\n", env)
    code, out = cli_json(capsys, "run", "rp", "--target", remote.target)
    assert code == 0 and out["state"] == "finished", out
    rec = exp.record(out["run_id"])
    stdout = (exp.root / ".acadus" / "runs" / rec["stdout_file"]).read_text()
    assert "big: big bytes" in stdout
    assert remote.sh(f'ls -la "{rec["cwd"]}/data/big" | head -1').strip().startswith("l")  # a symbolic link, not a copy
    assert rec["inputs_hash"] == local_inputs_hash(exp, rec)


def unreachable(exp, remote: Remote, capsys) -> None:
    setup_project(exp, remote, dirty=False)
    exp.compute("targets:\n  gone:\n    host: {ssh: acadus-no-such-host-xyz}\n    workdir: /tmp/acadus\n    scheduler: direct\n    env: bare\n")
    code, out = cli_json(capsys, "run", "rp", "--target", "gone")
    assert code == 1 and out["code"] == "host-unreachable", out
    assert exp.run_ids() == []


def path(p) -> str:
    return str(Path(p))


def environment_run(exp, remote: Remote, capsys, env: str, *, kind: str) -> dict:
    """The producer runs inside the environment `env` (YAML) on the host, and its output comes back."""
    setup_project(exp, remote)
    exp.write("pyproject.toml", '[project]\nname = "t"\nversion = "0"\nrequires-python = ">=3.8"\n')
    exp.git("add", "-A")
    exp.git("commit", "-q", "-m", "pyproject")
    remote.set_target("", env)
    code, out = cli_json(capsys, "run", "rp", "--target", remote.target)
    assert code == 0 and out["state"] == "finished", out
    rec = exp.record(out["run_id"])
    assert rec["environment_identity"]["kind"] == kind and any(k in rec["environment_identity"]["identity"] for k in ("python=", "image="))
    stdout = (exp.root / ".acadus" / "runs" / rec["stdout_file"]).read_text()
    assert "input: input one" in stdout or "input: input two, uncommitted" in stdout
    assert (exp.root / "results" / "out.txt").exists() and "out" in rec["outputs_hash"]
    return rec


GPU_MANIFEST_PRODUCER = """\
  - id: gpu
    run: {kind: command, argv: [nvidia-smi, -L]}
    artifacts: []
"""


def gpu_run(exp, remote: Remote, capsys, env: str) -> str:
    """A command producer that lists the GPUs from inside the container."""
    setup_project(exp, remote, dirty=False)
    exp.manifest(MANIFEST + GPU_MANIFEST_PRODUCER)
    exp.git("add", "-A")
    exp.git("commit", "-q", "-m", "gpu producer")
    remote.set_target("", env)
    code, out = cli_json(capsys, "run", "gpu", "--target", remote.target)
    assert code == 0 and out["state"] == "finished", out
    rec = exp.record(out["run_id"])
    return (exp.root / ".acadus" / "runs" / rec["stdout_file"]).read_text()
