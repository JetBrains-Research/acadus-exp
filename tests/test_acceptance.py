"""Phase 3 acceptance: a sweep of 3 configurations with 5 seeds, testing one idea version, runs as one Slurm job array
with a uv environment, is compared and aggregated, mirrored to MLflow, exported, and recorded as ONE result in
acadus-kb that cites all 15 runs.

Marker `live`. It needs `ACADUS_EXP_LIVE_HOST` (a host with Slurm and uv; the owner's `werver-test`) and an acadus-kb
program (`ACADUS_KB_BIN`, for example `/tmp/acadus-kb-e6/.venv/bin/acadus-kb`, a venv of a throwaway worktree of
acadus-kb's origin/main; the knowledge base itself is a scratch one under `tmp_path`). The MLflow part needs the
`mlflow` extra and is skipped without it. The compare table and the stored result are printed, so run with `-s` to see them.
"""
import json
import os
import subprocess

import pytest
from test_experiment_kb import kb  # noqa: F401  (a fixture: a scratch knowledge base with one idea)
from test_live import BASE, HOST

import remote_ssh
import slurm_scenarios as ss
from acadus_exp import runformat, runs, tracking
from remote_scenarios import cli_json

pytestmark = [pytest.mark.live, pytest.mark.skipif(not HOST, reason="ACADUS_EXP_LIVE_HOST is not set")]

MANIFEST = """\
version: 2
producers:
  - id: train
    run: {kind: python, script: scripts/train.py}
    params:
      lr: {default: 0.1, type: float}
    artifacts:
      - {id: acc, kind: value, path: out.json, selector: "$.acc"}
      - {id: loss, kind: value, path: out.json, selector: "$.loss"}
"""

TRAIN = """\
import json, os, time
seed = int(os.environ.get("ACADUS_SEED", "0"))
lr = float(os.environ["ACADUS_PARAM_LR"])
time.sleep(2)
json.dump({"acc": round(0.60 + 0.5 * lr + 0.01 * seed, 4), "loss": round(1.0 / (1 + 10 * lr + seed), 4)}, open("out.json", "w"))
print("trained lr", lr, "seed", seed, "task", os.environ.get("SLURM_ARRAY_TASK_ID"), flush=True)
"""

EXPERIMENT = """\
id: lr-sweep
description: Three learning rates, five seeds each
producer: train
tests: {idea: %s, version: 1}
params:
  grid: {lr: [0.1, 0.2, 0.3]}
seeds: {count: 5, start: 0}
concurrency: 5
budget: {max_runs: 30}
"""

PYPROJECT = '[project]\nname = "acceptance"\nversion = "0"\nrequires-python = ">=3.8"\n'


@pytest.fixture
def remote(exp, monkeypatch):
    r = remote_ssh.make_remote(exp, monkeypatch, HOST, BASE, scheduler=ss.sched(partition="cpu", time="00:05:00", mem="1G", cpus=1))
    if r.host.run(["bash", "-lc", "command -v sbatch"]).returncode != 0:
        r.cleanup()
        pytest.skip(f"{HOST} has no sbatch")
    yield r
    r.cleanup()
    runs._HOSTS.clear()


def test_a_sweep_of_3_configurations_with_5_seeds_becomes_one_result_citing_15_runs(exp, remote, kb, capsys, tmp_path, monkeypatch):  # noqa: F811
    store = tmp_path / "mlruns"
    monkeypatch.setenv("MLFLOW_ALLOW_FILE_STORE", "true")
    exp.manifest(MANIFEST)
    exp.write("scripts/train.py", TRAIN)
    exp.write("pyproject.toml", PYPROJECT)
    exp.write(".acadus/experiments/lr-sweep.yaml", EXPERIMENT % kb.idea)
    exp.write(".gitignore", ".venv/\nuv.lock\nout.json\n.acadus/jobs/\n.acadus/work/\n.acadus/runs/\n.acadus/exports/\n.acadus/experiments/lr-sweep/\n")
    remote.set_target("", "{kind: uv}")
    mirror = False
    try:
        import mlflow  # noqa: F401
        mirror = True
        compute = exp.root / ".acadus" / "compute.yaml"
        compute.write_text(compute.read_text() + f"trackers:\n  mlflow: {{tracking_uri: 'file://{store}'}}\n")
    except ImportError:
        pass
    exp.commit_all()

    # 1. The sweep: one job array with 5 tasks at a time.
    code, out = cli_json(capsys, "experiment", "run", "lr-sweep", "--target", "rt")
    assert code == 0 and out["state"] == "complete" and out["counts"]["finished"] == 15, out
    recs = [exp.record(r["run_id"]) for r in out["runs"]]
    assert len({r["run_id"] for r in recs}) == 15 and all(r["state"] == "finished" for r in recs)
    assert all(r["scheduler_state"] == "COMPLETED" and r["environment_identity"]["kind"] == "uv" for r in recs)
    assert {r["experiment_id"] for r in recs} == {"lr-sweep"} and {r["tests"][0]["idea"] for r in recs} == {kb.idea}
    arrays = {r["job_id"].split("_")[0] for r in recs}
    assert len(arrays) == 1 and sorted(int(r["job_id"].split("_")[1]) for r in recs) == list(range(15))
    run_dir = recs[0]["cwd"].rsplit("/code", 1)[0]
    script = remote.sh(f'cat "{run_dir.rsplit("/", 1)[0]}"/array-*/job.sbatch')
    assert "#SBATCH --array=0-14%5" in script
    assert all(runformat.schema_problems(r, "run-record-2.schema.json") == [] for r in recs)

    # 2. Compare and aggregate.
    code, cmp_ = cli_json(capsys, "experiment", "compare", "lr-sweep", "--format", "table")
    assert code == 0 and [c["metrics"]["acc"]["n"] for c in cmp_["configurations"]] == [5, 5, 5]
    means = [c["metrics"]["acc"]["mean"] for c in cmp_["configurations"]]
    assert means == pytest.approx([0.67, 0.72, 0.77])  # 0.60 + 0.5 * lr + 0.01 * mean(seed), and mean(seed) is 2
    code, agg = cli_json(capsys, "experiment", "aggregate", "lr-sweep")
    assert code == 0 and agg["status"] == "success"

    # 3. MLflow mirror, in the same sweep.
    if mirror:
        from mlflow import MlflowClient
        client = MlflowClient(tracking_uri=f"file://{store}")
        found = client.search_runs([client.get_experiment_by_name("lr-sweep").experiment_id], max_results=100)
        assert len(found) == 15 and {r.info.status for r in found} == {"FINISHED"}
        assert {r.data.tags["acadus.run_id"] for r in found} == {r["run_id"] for r in recs}
        assert {r.data.tags["acadus.environment"] for r in found} == {"uv"} and {r.data.tags["acadus.target"] for r in found} == {"rt"}
        assert all({"acc", "loss"} <= set(r.data.metrics) for r in found)
        code, status = cli_json(capsys, "track", "status")
        assert status["trackers"][0]["mirrored_runs"] == 15 and status["trackers"][0]["runs_with_errors"] == 0

    # 4. Export and ONE result in the scratch knowledge base.
    statement = "Higher learning rates scored higher accuracy at every seed (0.1 < 0.2 < 0.3)."
    code, exported = cli_json(capsys, "experiment", "export", "lr-sweep", "--outcome", "supports", "--statement", statement)
    assert code == 0 and exported["runs"] == 15, exported
    p = subprocess.run([*kb.program, "-q", *exported["argv"][1:]], cwd=kb.root, env=kb.env, capture_output=True, text=True)
    last = json.loads(p.stdout.strip().splitlines()[-1])
    assert p.returncode == 0 and last["status"] == "success", p.stdout + p.stderr
    assert last["result"]["runs"] == 15 and last["result"]["tests"] == f"{kb.idea}@1" and last["result"]["experiment"] == "lr-sweep"
    shown = kb("ideation", "result", "show", last["result"]["id"])
    fm = shown["frontmatter"]
    assert len(fm["runs"]) == 15 and {r["run_id"] for r in fm["runs"]} == {r["run_id"] for r in recs}
    assert all(r["ref"].startswith("acadus:") and r["experiment_id"] == "lr-sweep" for r in fm["runs"])
    configs = fm["experiment"]["aggregate"]["configurations"]
    assert [c["metrics"]["acc"]["n"] for c in configs] == [5, 5, 5]
    assert [os.path.basename(f) for f in exported["files"]] and len(set(exported["files"])) == 15

    with capsys.disabled():
        print("\n--- compare table ---\n" + cmp_["table"])
        print("--- stored result ---")
        print(json.dumps({"id": last["result"]["id"], "tests": fm["tests"], "outcome": fm["outcome"], "statement": fm.get("statement"),
                          "runs_cited": len(fm["runs"]), "experiment": fm["experiment"]["id"],
                          "aggregate": [{"key": c["key"], "acc_mean": c["metrics"]["acc"]["mean"], "acc_std": c["metrics"]["acc"]["std"], "n": c["metrics"]["acc"]["n"]} for c in configs]},
                         indent=2))
    assert not tracking.all_notes(exp.root) or all("tracker_errors" not in n for n in tracking.all_notes(exp.root).values())
