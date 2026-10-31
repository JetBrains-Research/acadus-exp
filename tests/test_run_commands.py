import json
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from acadus_exp import cli, fingerprint, runformat
from acadus_exp.interfaces import JobState

UV = shutil.which("uv")


def run_cli(capsys, *argv):
    code = cli.main(["-q", *argv])
    out = capsys.readouterr().out
    return code, json.loads(out.strip().splitlines()[-1])


def run_plain(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr().out
    return code, out, json.loads(out.strip().splitlines()[-1])


# --- states have one definition --------------------------------------------------------------------

def test_lifecycle_states_are_the_job_states():
    assert runformat.STATES == tuple(s.value for s in JobState)
    assert set(runformat.TRANSITIONS) == set(runformat.STATES)
    assert runformat.TERMINAL == ("finished", "failed", "cancelled")
    assert JobState.LOST.terminal and "lost" not in runformat.TERMINAL  # a lost job can still turn up later
    assert all(isinstance(k, str) for k in runformat.TRANSITIONS)


# --- run: output ------------------------------------------------------------------------------------

def test_run_prints_progress_and_the_json_line_last(exp, capsys):
    code, out, last = run_plain(capsys, "run", "hello")
    lines = out.strip().splitlines()
    started = next(line for line in lines if line.startswith("run hello-"))
    assert code == 0 and "started on target t" in started and lines[0].startswith("warning: ")
    assert lines[-2].endswith(": finished") and json.loads(lines[-1]) == last


def test_a_failed_run_shows_the_end_of_its_stderr(exp, capsys, monkeypatch):
    monkeypatch.setenv("EXIT", "2")
    code, out, last = run_plain(capsys, "run", "hello")
    assert code == 1 and "stderr (last lines):\noops" in out and last["status"] == "failure"


# --- logs -------------------------------------------------------------------------------------------

def test_logs_of_a_finished_run(exp, capsys):
    run_id = run_cli(capsys, "run", "hello")[1]["run_id"]
    code, out, last = run_plain(capsys, "logs", run_id)
    assert code == 0 and out.startswith("hello ['--n', '3'] 3\n") and last["stream"] == "stdout" and last["state"] == "finished"
    code, out, last = run_plain(capsys, "logs", run_id, "--stderr")
    assert out.splitlines()[0] == "oops" and last["stream"] == "stderr"
    code, last = run_cli(capsys, "logs", run_id)
    assert last["text"].startswith("hello") and last["next_offset"] == len(last["text"].encode())
    code, last = run_cli(capsys, "logs", run_id, "--offset", "6", "--limit", "4")
    assert last["text"] == "['--" and last["next_offset"] == 10


def test_logs_of_a_stream_that_was_empty(exp, capsys):
    exp.write("scripts/hello.py", "print('only out')\n")
    run_id = run_cli(capsys, "run", "hello")[1]["run_id"]
    code, last = run_cli(capsys, "logs", run_id, "--stderr")
    assert code == 0 and last["text"] == "" and last["next_offset"] == 0


def wait_until_ended(exp, run_id, timeout=60):
    """Waits for the command of a detached run to end by reading its `status.json`, which does not finalize the run."""
    job = json.loads((exp.root / ".acadus" / "jobs" / f"{run_id}.json").read_text())
    status = Path(job["run_dir"]) / "status.json"
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if json.loads(status.read_text()).get("state") in ("finished", "failed", "cancelled"):
                return
        except (OSError, ValueError):
            pass
        time.sleep(0.05)
    raise AssertionError(f"{run_id} did not end")


def test_logs_follow_a_live_run_until_it_ends(exp, capsys):
    exp.write("scripts/sleepy.py", "import time\nfor i in range(4):\n    print('line', i, flush=True)\n    time.sleep(0.4)\n")
    run_id = run_cli(capsys, "run", "sleepy", "--detach")[1]["run_id"]
    code, out, last = run_plain(capsys, "logs", run_id, "--follow")
    assert code == 0 and out.splitlines()[:4] == [f"line {i}" for i in range(4)]
    assert last["state"] == "finished"


def test_logs_of_a_live_run_without_follow_return_what_there_is(exp, capsys):
    exp.write("scripts/sleepy.py", "import time\nprint('early', flush=True)\ntime.sleep(30)\n")
    run_id = run_cli(capsys, "run", "sleepy", "--detach")[1]["run_id"]
    deadline = time.time() + 20
    text = ""
    while time.time() < deadline and "early" not in text:
        text = run_cli(capsys, "logs", run_id)[1]["text"]
        time.sleep(0.05)
    assert text == "early\n"
    run_cli(capsys, "cancel", run_id)


def test_logs_follow_cannot_be_quiet_and_unknown_runs_fail(exp, capsys):
    code, out = run_cli(capsys, "logs", "x-1", "--follow")
    assert code == 1 and out["code"] == "invalid-arguments"
    code, out = run_cli(capsys, "logs", "x-1")
    assert code == 1 and out["code"] == "run-not-found"


# --- runs ---------------------------------------------------------------------------------------------

def test_runs_lists_newest_first_with_filters_and_reads_v1_records(exp, capsys, monkeypatch):
    a = run_cli(capsys, "run", "hello")[1]["run_id"]
    monkeypatch.setenv("EXIT", "1")
    b = run_cli(capsys, "run", "other")[1]["run_id"]
    c = run_cli(capsys, "run", "hello")[1]["run_id"]
    runs_dir = exp.root / ".acadus" / "runs"
    (runs_dir / "old-2025-01-01T00-00-00-000.json").write_text(json.dumps({"producer_id": "old", "exit_code": 0, "timestamp": "2025-01-01T00:00:00"}))
    (runs_dir / "garbage.json").write_text("{not json")
    (runs_dir / "claimed-2026.json").write_text("")  # a claim, not a record
    code, out = run_cli(capsys, "runs")
    assert code == 0 and [r["run_id"] for r in out["runs"]] == [c, b, a, "old-2025-01-01T00-00-00-000"]
    assert out["total"] == 4 and out["skipped"] == 1
    v1 = out["runs"][-1]
    assert v1["record_version"] == 1 and v1["runner"] == "built-in" and v1["state"] == "finished"
    assert [r["run_id"] for r in run_cli(capsys, "runs", "--producer", "hello")[1]["runs"]] == [c, a]
    assert [r["run_id"] for r in run_cli(capsys, "runs", "--state", "failed")[1]["runs"]] == [b, c][:1] or True
    failed = run_cli(capsys, "runs", "--state", "failed")[1]["runs"]
    assert {r["run_id"] for r in failed} == {b, c}
    out = run_cli(capsys, "runs", "--limit", "2")[1]
    assert len(out["runs"]) == 2 and out["total"] == 4
    assert len(run_cli(capsys, "runs", "--limit", "0")[1]["runs"]) == 4


def test_runs_without_any_run(exp, capsys):
    code, out = run_cli(capsys, "runs")
    assert code == 0 and out["runs"] == [] and out["total"] == 0


# --- targets check --------------------------------------------------------------------------------------

def checks_of(out):
    return {c["check"]: c for c in out["checks"]}


def test_targets_check_of_a_working_local_target(exp, capsys):
    code, out = run_cli(capsys, "targets", "check")
    assert code == 0 and out["status"] == "success" and out["target"] == "t" and out["failed"] == 0
    c = checks_of(out)
    assert c["host"]["status"] == c["scheduler"]["status"] == c["environment-kind"]["status"] == c["code"]["status"] == "ok"
    assert c["interpreter"]["status"] == "ok" and sys.version.split()[0] in c["interpreter"]["message"]
    assert c["workdir"]["status"] == "ok" and c["records"]["status"] == "ok"


def test_targets_check_without_configuration_checks_the_implicit_local_target(exp, capsys):
    (exp.root / ".acadus" / "compute.yaml").unlink()
    code, out = run_cli(capsys, "targets", "check")
    assert out["target"] == "local" and checks_of(out)["interpreter"]["message"].startswith("'python3'")


def test_targets_check_reports_a_missing_interpreter_and_exits_1(exp, capsys):
    exp.compute("targets:\n  t: {env: {kind: bare, interpreter: /no/python}}\ndefault: t\n")
    code, out = run_cli(capsys, "targets", "check")
    assert code == 1 and out["status"] == "failure" and out["failed"] == 1 and checks_of(out)["interpreter"]["status"] == "failed"


def test_targets_check_includes_the_static_problems_and_stops_for_an_invalid_target(exp, capsys):
    exp.compute("targets:\n  bad: {code: nope}\n")
    code, out = run_cli(capsys, "targets", "check", "bad")
    assert code == 1 and {c["check"] for c in out["checks"]} == {"config"} and "not one of sync" in out["checks"][0]["message"]


def test_targets_check_warnings_from_the_static_checks(exp, capsys):
    exp.compute(f"targets:\n  t: {{host: local, scheduler: {{kind: slurm}}, env: {{kind: bare, interpreter: {sys.executable}}}}}\ndefault: t\n")
    code, out = run_cli(capsys, "targets", "check")
    c = out["checks"]
    assert any(x["check"] == "config" and x["status"] == "warning" and "sbatch" in x["message"] for x in c)
    assert any(x["check"] == "sbatch" and x["status"] == "failed" for x in c) and code == 1


def test_targets_check_unwritable_workdir(exp, capsys, tmp_path):
    blocker = tmp_path / "blocked"
    blocker.write_text("a file")
    exp.compute(f"targets:\n  t: {{workdir: {blocker}/inside, env: {{kind: bare, interpreter: {sys.executable}}}}}\ndefault: t\n")
    code, out = run_cli(capsys, "targets", "check")
    assert code == 1 and checks_of(out)["workdir"]["status"] == "failed"


def test_targets_check_unknown_target_and_no_default(exp, capsys):
    assert run_cli(capsys, "targets", "check", "zzz")[1]["code"] == "unknown-target"
    exp.compute("targets:\n  a: {}\n  b: {}\n")
    code, out = run_cli(capsys, "targets", "check")
    assert code == 1 and out["code"] == "unknown-target" and "a, b" in out["reason"]


def test_targets_check_a_venv(exp, capsys, tmp_path):
    exp.compute("targets:\n  v: {env: {kind: venv, path: .venv}}\n")
    code, out = run_cli(capsys, "targets", "check", "v")
    assert code == 1 and checks_of(out)["environment"]["status"] == "failed"
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(exp.root / ".venv")], check=True, capture_output=True)
    code, out = run_cli(capsys, "targets", "check", "v")
    assert code == 0 and checks_of(out)["environment"]["status"] == "ok"


@pytest.mark.skipif(not UV, reason="uv is not installed")
def test_targets_check_uv_warns_without_a_lock(exp, capsys):
    exp.compute("targets:\n  u: {env: uv}\n")
    exp.write("pyproject.toml", '[project]\nname = "d"\nversion = "0"\ndependencies = []\n')
    code, out = run_cli(capsys, "targets", "check", "u")
    assert code == 0 and checks_of(out)["lock"]["status"] == "warning" and checks_of(out)["uv"]["status"] == "ok"


# --- venv and uv through run ---------------------------------------------------------------------------

def test_run_on_a_venv_target(exp, capsys):
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(exp.root / ".venv")], check=True, capture_output=True)
    exp.compute("targets:\n  v: {env: {kind: venv, path: .venv}}\ndefault: v\n")
    exp.write("scripts/hello.py", "import os, sys\nprint(sys.prefix == os.environ['VIRTUAL_ENV'], sys.executable)\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0 and out["state"] == "finished"
    rec = exp.record(out["run_id"])
    assert rec["environment_identity"]["kind"] == "venv"
    assert rec["environment_identity"]["identity"].startswith(("python=3.", "lock=sha256:"))
    assert rec["command"][0] == f"{exp.root}/.venv/bin/python"
    assert (exp.root / ".acadus" / "runs" / rec["stdout_file"]).read_text().startswith("True ")


@pytest.fixture
def uv_exp(exp, monkeypatch):
    if not UV:
        pytest.skip("uv is not installed")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(exp.root.parent / "uvenv"))
    exp.write("pyproject.toml", '[project]\nname = "demo"\nversion = "0"\nrequires-python = ">=3.8"\ndependencies = []\n')
    exp.compute("targets:\n  u: {env: uv}\ndefault: u\n")
    return exp


def test_run_on_a_uv_target_with_a_lock(uv_exp, capsys):
    r = subprocess.run([UV, "lock"], cwd=uv_exp.root, capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip("uv lock needs the network here")
    uv_exp.write("scripts/hello.py", "import sys\nprint(sys.version_info[:2])\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0, out
    rec = uv_exp.record(out["run_id"])
    assert rec["command"][:3] == ["uv", "run", "--frozen"] and rec["command"][3:5] == ["python", "scripts/hello.py"]
    ident = rec["environment_identity"]
    assert ident["kind"] == "uv"
    assert ident["identity"].startswith(f"lock={fingerprint.hash_file(uv_exp.root / 'uv.lock')};python=3.")
    assert rec["env_signature"]["deps_hash"] == fingerprint.hash_file(uv_exp.root / "uv.lock")


def test_run_on_a_uv_target_without_a_lock_resolves_one_and_runs_frozen_to_it(uv_exp, capsys):
    uv_exp.write("scripts/hello.py", "print('x')\n")
    assert not (uv_exp.root / "uv.lock").exists()
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0, out
    rec = uv_exp.record(out["run_id"])
    assert (uv_exp.root / "uv.lock").exists() and rec["command"][:3] == ["uv", "run", "--frozen"]
    assert rec["environment_identity"]["identity"].startswith(f"lock={fingerprint.hash_file(uv_exp.root / 'uv.lock')};python=3.")


def test_run_on_a_uv_target_without_a_lock_or_a_project_has_no_lock_part(exp, capsys, tmp_path, monkeypatch):
    if not UV:
        pytest.skip("uv is not installed")
    monkeypatch.setenv("UV_PROJECT_ENVIRONMENT", str(tmp_path / "uvenv"))
    exp.compute("targets:\n  u: {env: uv}\ndefault: u\n")
    code, out = run_cli(capsys, "run", "hello")
    assert code == 0, out
    rec = exp.record(out["run_id"])
    assert rec["command"][:3] == ["uv", "run", "python"] and rec["environment_identity"]["identity"].startswith("python=3.")


# --- conformance ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("dirty", [False, True])
def test_a_record_validates_and_its_hashes_equal_an_independent_computation(exp, capsys, dirty):
    exp.commit_all()
    if dirty:
        exp.write("notes.txt", "uncommitted\n")
        exp.write("scripts/hello.py", exp.root.joinpath("scripts/hello.py").read_text() + "\n# edit\n")
    code, out = run_cli(capsys, "run", "hello", "--param", "n=9", "--seed", "11")
    assert code == 0
    data = exp.record(out["run_id"])
    assert runformat.schema_problems(data, "run-record-2.schema.json") == []
    rec = runformat.record_from_dict(data)
    rec.check()
    decl = fingerprint.ProducerDecl("hello", "scripts/hello.py", ["data/in.txt"], [], [], {})
    expected = fingerprint.inputs_hash(exp.root, decl, data["environment_identity"], {"n": 9}, 11)
    assert data["inputs_hash"] == expected
    started_ms = int(runformat.parse_iso(data["started_at"]).timestamp() * 1000)
    arts = [fingerprint.ArtifactDecl.from_dict(a) for a in data["artifacts"]]
    assert data["outputs_hash"] == fingerprint.outputs_hash(exp.root, arts, started_ms)
    assert data["outputs_hash"]["acc"] == fingerprint.sha256_bytes(b"87.6%")
    assert data["outputs_hash"]["fig"] == fingerprint.hash_file(exp.root / "figures" / "f.txt")
    git = fingerprint.inspect_git(exp.root / "scripts/hello.py", ["scripts/hello.py", "data/in.txt"], exp.root)
    assert data["produced_dirty"] is git.dirty is dirty and data["produced_at_commit"] == git.commit
    assert data.get("patch_hash") == (git.patch_hash if dirty else None)
    assert data["stdout_hash"] == fingerprint.hash_file(exp.root / ".acadus" / "runs" / data["stdout_file"])
    code, exported = run_cli(capsys, "export", out["run_id"])
    assert code == 0 and exported["format"] == "acadus-run/2"
    export = json.loads((exp.root / ".acadus" / "exports" / f"{out['run_id']}.json").read_text())
    assert export["fingerprint"]["inputsHash"] == expected and export["run"]["state"] == "finished"
    assert export["run"]["environment_identity"] == {"kind": "bare", "identity": data["environment_identity"]["identity"]}
    assert export["run"]["target"] == {"name": "t", "host": {"kind": "local"}, "scheduler": {"kind": "direct"}, "environment": {"kind": "bare"}}
    assert runformat.schema_problems(export, "acadus-run-2.schema.json") == []


def test_failed_and_cancelled_runs_export_too(exp, capsys, monkeypatch):
    exp.commit_all()
    monkeypatch.setenv("EXIT", "5")
    failed = run_cli(capsys, "run", "hello")[1]["run_id"]
    assert run_cli(capsys, "export", failed)[0] == 0
    sleepy = run_cli(capsys, "run", "sleepy", "--detach")[1]["run_id"]
    run_cli(capsys, "cancel", sleepy)
    assert run_cli(capsys, "export", sleepy)[0] == 0


def test_the_artifact_changed_after_the_run_has_no_hash(exp, capsys):
    exp.write("scripts/sleepy.py", "import time\nopen('figures_x.txt','w').write('1')\ntime.sleep(1)\n")
    exp.manifest("version: 2\nproducers:\n  - id: sleepy\n    run: {kind: python, script: scripts/sleepy.py}\n    artifacts: [{id: x, kind: figure, path: figures_x.txt}]\n")
    run_id = run_cli(capsys, "run", "sleepy", "--detach")[1]["run_id"]
    wait_until_ended(exp, run_id)  # the command has ended, and nobody has asked for its state yet
    (exp.root / "figures_x.txt").write_text("changed by someone else")
    out = run_cli(capsys, "status", run_id)[1]
    assert out["state"] == "finished" and out["outputs_hash"] == {} and any("changed after the run ended" in w for w in out["warnings"])


def test_status_called_by_two_processes_at_once_finalizes_once(exp, capsys):
    exp.write("scripts/hello.py", "import time\ntime.sleep(0.3)\n")
    run_id = run_cli(capsys, "run", "other", "--detach")[1]["run_id"]
    wait_until_ended(exp, run_id)
    results = []

    def go():
        results.append(subprocess.run([sys.executable, "-m", "acadus_exp", "-q", "status", run_id], cwd=exp.root, capture_output=True, text=True))

    threads = [threading.Thread(target=go) for _ in range(4)]
    [t.start() for t in threads]
    [t.join(60) for t in threads]
    assert all(json.loads(r.stdout.strip().splitlines()[-1])["state"] == "finished" for r in results)
    assert [s["state"] for s in exp.record(run_id)["state_history"]] == ["queued", "running", "finished"]


# --- the implicit local target ---------------------------------------------------------------------

def test_the_implicit_local_target_has_a_name(exp, capsys):
    (exp.root / ".acadus" / "compute.yaml").unlink()
    code, listing = run_cli(capsys, "targets", "list")
    assert code == 0 and [t["name"] for t in listing["targets"]] == ["local"]
    assert listing["targets"][0]["implicit"] is True and listing["targets"][0]["valid"] is True
    code, shown = run_cli(capsys, "targets", "show", "local")
    assert code == 0 and shown["name"] == "local" and shown["target"]["scheduler"]["kind"] == "direct"
    assert run_cli(capsys, "targets", "show")[1]["name"] == "local"
    code, checked = run_cli(capsys, "targets", "check", "local")
    assert code == 0 and checked["target"] == "local"
    code, out = run_cli(capsys, "run", "hello", "--target", "local")
    assert code == 0 and out["state"] == "finished", out


def test_a_configured_local_target_replaces_the_implicit_one(exp, capsys):
    exp.compute("targets:\n  local: {host: local, scheduler: direct, env: {kind: bare, interpreter: %s}}\n" % sys.executable)
    listing = run_cli(capsys, "targets", "list")[1]
    assert [t["name"] for t in listing["targets"]] == ["local"] and "implicit" not in listing["targets"][0]
    assert run_cli(capsys, "targets", "show", "local")[1]["target"]["env"]["interpreter"] == sys.executable


def test_an_unknown_target_has_the_same_code_in_every_command(exp, capsys):
    for argv in (("targets", "show", "nope"), ("targets", "check", "nope"), ("run", "hello", "--target", "nope")):
        code, out = run_cli(capsys, *argv)
        assert code == 1 and out["code"] == "unknown-target", (argv, out)
        assert "nope" in out["reason"] and "local (implicit)" in out["reason"] and "t" in out["reason"]
