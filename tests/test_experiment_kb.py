"""The command `experiment export` prints is run against a real acadus-kb in a scratch knowledge base.

The test needs acadus-kb: an `acadus-kb` on PATH, the program named by ACADUS_KB_BIN, or an importable
`acadus_kb` package. Without one it is skipped."""
import importlib.util
import json
import os
import shutil
import subprocess
import sys

import pytest
from test_experiment_run import GRID, run_cli, sw  # noqa: F401  (sw is a fixture)

pytestmark = pytest.mark.kb


def kb_program() -> list[str] | None:
    explicit = os.environ.get("ACADUS_KB_BIN")
    if explicit:
        return [explicit]
    found = shutil.which("acadus-kb")
    if found:
        return [found]
    if importlib.util.find_spec("acadus_kb") is not None:
        return [sys.executable, "-m", "acadus_kb"]
    return None


@pytest.fixture
def kb(tmp_path):
    program = kb_program()
    if program is None:
        pytest.skip("acadus-kb is not installed (set ACADUS_KB_BIN, or put acadus-kb on PATH)")
    root = tmp_path / "kb"
    root.mkdir()
    env = {**os.environ, "ACADUS_USER": "tester@example.com", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}

    def call(*args: str) -> dict:
        p = subprocess.run([*program, "-q", *args], cwd=root, env=env, capture_output=True, text=True)
        try:
            out = json.loads(p.stdout.strip().splitlines()[-1])
        except (IndexError, ValueError):
            out = {"status": "failure", "reason": p.stdout + p.stderr}
        out["returncode"] = p.returncode
        return out

    assert call("init", ".", "--name", "scratch")["status"] == "success"
    assert call("extensions", "enable", "ideation")["status"] == "success"
    idea = call("ideation", "new", "--type", "hypothesis", "--title", "deeper helps", "--statement", "Deeper models score higher.")
    assert idea["status"] == "success", idea
    call.idea = idea["idea"]["id"]
    call.program = program
    call.root = root
    call.env = env
    return call


def test_the_printed_command_records_one_result_citing_every_run(sw, capsys, kb):  # noqa: F811
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("idea-trust-probe-abcdef", kb.idea).replace("version: 2", "version: 1"))
    sw.commit_all()
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert code == 0 and out["counts"]["finished"] == 8
    code, exported = run_cli(capsys, "experiment", "export", "sweep", "--outcome", "supports", "--statement", "Depth 3 beat depth 2 in all seeds.", "--omit-experiment")
    assert code == 0 and exported["runs"] == 8
    argv = exported["argv"]
    assert argv[0] == "acadus-kb"
    p = subprocess.run([*kb.program, "-q", *argv[1:]], cwd=kb.root, env=kb.env, capture_output=True, text=True)
    if p.returncode != 0 and "acadus-run/2" in p.stdout + p.stderr:
        pytest.skip("this acadus-kb build reads only acadus-run/1 (use --run-format acadus-run/1 with it)")
    last = json.loads(p.stdout.strip().splitlines()[-1])
    assert p.returncode == 0 and last["status"] == "success", p.stdout + p.stderr
    assert last["result"]["runs"] == 8 and last["result"]["outcome"] == "supports" and last["result"]["tests"] == f"{kb.idea}@1"
    shown = kb("ideation", "result", "show", last["result"]["id"])
    assert shown["status"] == "success" and len(shown["frontmatter"]["runs"]) == 8
    refs = {r["ref"] for r in shown["frontmatter"]["runs"]}
    assert len(refs) == 8 and all(ref.startswith("acadus:") for ref in refs)
    stored = shown["frontmatter"]["runs"]
    assert all(r["experiment_id"] == "sweep" and r["runner"] == "acadus-exp" and r["environment_identity"]["kind"] == "bare"
               and "lr" in r["params"] and r["seed"] in (0, 1) for r in stored)
    assert {r["run_id"] for r in shown["frontmatter"]["runs"]} == {r["run_id"] for r in out["runs"]}


def kb_reads_experiments(program: list[str]) -> bool:
    p = subprocess.run([*program, "ideation", "result", "add", "--help"], capture_output=True, text=True)
    return "--experiment" in p.stdout


def test_result_links_to_the_implementation_and_the_experiment(sw, capsys, kb):  # noqa: F811
    """A hand-written `done` implementation record (as the plugin writes it), an experiment of 2 configurations
    and 2 seeds, the export, and the printed command: the trajectory shows the code and the result with its experiment."""
    if not kb_reads_experiments(kb.program):
        pytest.skip("this acadus-kb build does not read the experiment bundle manifest (--experiment)")
    sw.write(".acadus/experiments/sweep.yaml", GRID.replace("idea-trust-probe-abcdef", kb.idea).replace("version: 2", "version: 1")
             .replace("depth: [2, 3]", "depth: [2]"))
    sw.commit_all()
    code_commit = sw.git("rev-parse", "HEAD").strip()
    record = {"format": "acadus-implementation/1", "id": "impl-deeper-abc123", "plan": "plan-deeper-k3x9q2",
              "idea": {"idea": kb.idea, "version": 1}, "agent": {"job_id": "job-1", "engine": "claude-cli", "model": "claude-opus"},
              "branch": "acadus/deeper", "base_commit": "a" * 40, "head_commit": code_commit, "producers": ["train"],
              "checks": [{"check": "smoke-run", "status": "passed", "message": None}], "suggestions": [],
              "state": "done", "created_at": "2026-10-31T09:00:00Z", "ended_at": "2026-10-31T09:42:00Z"}
    sw.write(".acadus/implementations/impl-deeper-abc123.json", json.dumps(record, indent=2))
    sw.commit_all()
    code, out = run_cli(capsys, "experiment", "run", "sweep")
    assert code == 0 and out["counts"]["finished"] == 4
    code, exported = run_cli(capsys, "experiment", "export", "sweep", "--outcome", "supports", "--statement", "Higher learning rate scored higher in both seeds.")
    assert code == 0 and exported["runs"] == 4 and exported["argv"][-2] == "--experiment"
    first = json.loads(open(exported["files"][0]).read())
    assert first["run"]["implementation"]["id"] == "impl-deeper-abc123" and first["run"]["implementation"]["head_commit"] == code_commit
    p = subprocess.run([*kb.program, "-q", *exported["argv"][1:]], cwd=kb.root, env=kb.env, capture_output=True, text=True)
    last = json.loads(p.stdout.strip().splitlines()[-1])
    assert p.returncode == 0 and last["status"] == "success", p.stdout + p.stderr
    assert last["result"]["experiment"] == "sweep"
    shown = kb("ideation", "result", "show", last["result"]["id"])
    fm = shown["frontmatter"]
    assert fm["experiment"]["id"] == "sweep" and len(fm["experiment"]["aggregate"]["configurations"]) == 2
    c = fm["experiment"]["aggregate"]["configurations"][0]
    assert c["metrics"]["acc"]["n"] == 2 and c["metrics"]["acc"]["mean"] == pytest.approx(3.5)
    assert all(r["implementation"]["id"] == "impl-deeper-abc123" and r["experiment_id"] == "sweep" for r in fm["runs"])
    traj = kb("ideation", "trajectory", kb.idea)
    kinds = [e["kind"] for e in traj["events"]]
    assert "code" in kinds and kinds.index("code") < kinds.index("result")
    (code_event,) = [e for e in traj["events"] if e["kind"] == "code"]
    assert code_event["head_commit"] == code_commit and code_event["run_count"] == 4 and code_event["plan"] == "plan-deeper-k3x9q2"
    (result_event,) = [e for e in traj["events"] if e["kind"] == "result"]
    assert result_event["experiment"] == {"id": "sweep", "configurations": 2, "metrics": ["acc", "loss"]}
    text = subprocess.run([*kb.program, "ideation", "trajectory", kb.idea], cwd=kb.root, env=kb.env, capture_output=True, text=True)
    assert text.returncode == 0 and "code" in text.stdout and "experiment sweep" in text.stdout
