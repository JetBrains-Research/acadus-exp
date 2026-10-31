"""Comparing the configurations of an experiment, and the aggregate artifact.

`compare` groups the items of an experiment's state by configuration and computes, for each value
artifact, the mean, the sample standard deviation (null for one value), the minimum, the maximum, and the
count over the finished runs. `write_aggregate` writes the same numbers to
`.acadus/experiments/<id>/aggregate.json` and records the file as a run of the pseudo-producer
`<id>-aggregate`, so it has provenance. See `docs/experiments.md`.
"""
from __future__ import annotations

import json
import platform
import statistics
from pathlib import Path

from . import experiment as exp_mod
from . import fingerprint, runformat, runstore, sweep
from .errors import ExpError
from .manifest import Producer

AGGREGATE_FORMAT = "acadus-aggregate/1"
AGGREGATE_SUFFIX = "-aggregate"
STATUSES = ("finished", "failed", "cancelled", "lost")


def aggregate_path(root: Path, experiment_id: str) -> Path:
    return exp_mod.experiments_dir(root) / experiment_id / "aggregate.json"


def aggregate_producer_id(experiment_id: str) -> str:
    return experiment_id + AGGREGATE_SUFFIX


def stats(values: list[float]) -> dict:
    """`n`, `mean`, `std` (sample, `n - 1`; null for fewer than two values), `min`, and `max`. All but `n` are null for no values."""
    n = len(values)
    if n == 0:
        return {"n": 0, "mean": None, "std": None, "min": None, "max": None}
    return {"n": n, "mean": statistics.fmean(values), "std": statistics.stdev(values) if n >= 2 else None,
            "min": min(values), "max": max(values)}


def metric_ids(producer: Producer, chosen: list[str] | None) -> list[str]:
    declared = [a.id for a in sweep.value_artifacts(producer)]
    if not chosen:
        return declared
    unknown = [m for m in chosen if m not in declared]
    if unknown:
        raise ExpError(f"unknown metric {', '.join(repr(m) for m in unknown)}: producer '{producer.id}' declares the value artifacts "
                       f"{', '.join(declared) or 'none'}", code="unknown-metric", metrics=declared)
    return list(dict.fromkeys(chosen))


def compare(state: dict, metrics: list[str]) -> dict:
    """The comparison table as JSON: one entry per configuration, in plan order."""
    groups: dict[str, dict] = {}
    for item in state["items"]:
        g = groups.setdefault(item["configuration"], {"index": len(groups), "id": item["config_id"], "key": item["configuration"],
                                                      "params": item["params"], "items": []})
        g["items"].append(item)
    configurations = []
    for g in groups.values():
        items = g["items"]
        runs_info = {"planned": len(items), "pending": 0, "running": 0, **{s: 0 for s in STATUSES}}
        for it in items:
            st = it["state"]
            runs_info["running" if st in ("queued", "running") else st] += 1
        per_metric = {}
        for m in metrics:
            picked = [(it["run_id"], it["values"][m]) for it in items if it["state"] == "finished" and m in (it.get("values") or {})]
            per_metric[m] = {**stats([v for _, v in picked]), "run_ids": [r for r, _ in picked]}
        configurations.append({"index": g["index"], "id": g["id"], "key": g["key"], "params": g["params"], "runs": runs_info,
                               "run_ids": [it["run_id"] for it in items if it["state"] == "finished"], "metrics": per_metric})
    return {"experiment_id": state["experiment_id"], "producer": state["producer"], "commit": state.get("commit"),
            "tests": state.get("tests") or [], "metrics": metrics, "configurations": configurations}


def table(result: dict) -> str:
    """The comparison as aligned text: one row per configuration and metric."""
    header = ["configuration", "metric", "n", "mean", "std", "min", "max", "finished", "failed", "cancelled"]
    rows: list[list[str]] = []

    def num(x) -> str:
        return "-" if x is None else f"{x:.6g}"

    for c in result["configurations"]:
        r = c["runs"]
        tail = [str(r["finished"]), str(r["failed"] + r["lost"]), str(r["cancelled"])]
        if not result["metrics"]:
            rows.append([c["key"], "-", "-", "-", "-", "-", "-", *tail])
        for m in result["metrics"]:
            s = c["metrics"][m]
            rows.append([c["key"], m, str(s["n"]), num(s["mean"]), num(s["std"]), num(s["min"]), num(s["max"]), *tail])
    widths = [max(len(header[i]), *(len(row[i]) for row in rows)) if rows else len(header[i]) for i in range(len(header))]
    lines = ["  ".join(h.ljust(widths[i]) for i, h in enumerate(header)).rstrip()]
    lines += ["  ".join(cell.ljust(widths[i]) for i, cell in enumerate(row)).rstrip() for row in rows]
    return "\n".join(lines)


# The aggregate artifact ----------------------------------------------------------------------

def aggregate_document(state: dict, metrics: list[str]) -> dict:
    """The content of `aggregate.json`. It holds no time, so the same runs give the same bytes."""
    result = compare(state, metrics)
    configurations = [{"id": c["id"], "key": c["key"], "params": c["params"], "runs": c["runs"], "run_ids": c["run_ids"],
                       "metrics": c["metrics"]} for c in result["configurations"]]
    return {"format": AGGREGATE_FORMAT, "experiment_id": state["experiment_id"], "producer": state["producer"],
            "commit": state.get("commit"), "target": state.get("target"), "tests": state.get("tests") or [],
            "seeds": state.get("seeds"), "metrics": metrics, "configurations": configurations,
            "by_id": {c["id"]: c["metrics"] for c in configurations}}


def _latest_aggregate_record(root: Path, experiment_id: str) -> runformat.RunRecord | None:
    pid = aggregate_producer_id(experiment_id)
    records, _ = runstore.all_records(root)
    mine = [r for r in records if r.producer_id == pid and r.state == "finished"]
    mine.sort(key=lambda r: (r.timestamp or "", r.run_id))
    return mine[-1] if mine else None


def write_aggregate(root: Path, state: dict, producer: Producer, metrics: list[str]) -> dict:
    """Writes `aggregate.json` and its run record. Returns `{path, record, run_id, reused, run_ids, document}`.

    The record is that of the pseudo-producer `<id>-aggregate`: runner `acadus-exp`, inputs the experiment
    file and the records of the runs it cites, one artifact `aggregate`, the experiment's `tests`, and
    `experiment_id`. When the newest record of the pseudo-producer has the same inputs and output hashes,
    it is kept and no new record is written (`reused`)."""
    root = Path(root)
    exp_id = state["experiment_id"]
    cited = sorted({i["run_id"] for i in state["items"] if i["state"] == "finished" and i.get("run_id")})
    if not cited:
        raise ExpError(f"experiment '{exp_id}' has no finished run to aggregate", code="nothing-to-aggregate")
    doc = aggregate_document(state, metrics)
    path = aggregate_path(root, exp_id)
    runformat.atomic_write(path, json.dumps(doc, indent=2, ensure_ascii=False) + "\n")
    rel = path.relative_to(root).as_posix()
    script = exp_mod.experiment_path(root, exp_id).relative_to(root).as_posix()
    inputs = [script] + [(runstore.runs_dir(root) / f"{r}.json").relative_to(root).as_posix() for r in cited]
    art = fingerprint.ArtifactDecl("aggregate", "value", rel, None, None)
    identity = {"kind": "bare", "identity": fingerprint.identity_string({"python": platform.python_version()})}
    decl = fingerprint.ProducerDecl(aggregate_producer_id(exp_id), script, inputs, [], [], {})
    inputs_hash = fingerprint.inputs_hash(root, decl, identity, None, None)
    outputs = fingerprint.outputs_hash(root, [art])
    previous = _latest_aggregate_record(root, exp_id)
    if previous is not None and previous.inputs_hash == inputs_hash and previous.outputs_hash == outputs:
        return {"path": path, "record": runstore.record_path(root, previous.run_id), "run_id": previous.run_id, "reused": True,
                "run_ids": cited, "document": doc}
    git = fingerprint.inspect_git(root / script, [script], root)
    run_id = runformat.reserve_run_id(runstore.runs_dir(root), aggregate_producer_id(exp_id))
    rec = runformat.RunRecord.new(run_id, aggregate_producer_id(exp_id), "acadus-exp", at=runformat._time_from_run_id(run_id))
    rec.script = script
    rec.inputs = inputs
    rec.artifacts = [art]
    rec.tests = [dict(t) for t in state.get("tests") or []]
    rec.experiment_id = exp_id
    rec.environment_identity = identity
    rec.env_signature = {"python_version": platform.python_version()}
    rec.in_git = git.in_git
    rec.produced_at_commit = git.commit
    rec.produced_dirty = git.dirty
    rec.patch_hash = git.patch_hash
    rec.inputs_hash = inputs_hash
    rec.outputs_hash = outputs
    rec.extra["aggregate_of"] = exp_id
    rec.transition("running")
    rec.transition("finished", exit_code=0)
    rec.produced_at = runformat.iso()
    rec.check()
    runstore.save_run(root, rec)
    return {"path": path, "record": runstore.record_path(root, run_id), "run_id": run_id, "reused": False, "run_ids": cited,
            "document": doc}
