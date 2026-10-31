"""Mirroring finished runs to experiment trackers, `track push`, `track status`, and `track import`.

The records in `.acadus/runs/` stay the source of truth. A tracker gets a copy: tags, parameters, numeric value
artifacts, and optionally figure files. Nothing is read back into a record, and a tracker failure never fails a run.

What a mirror leaves behind is a note per run, `.acadus/jobs/trackers/<run id>.json` (git-ignored with the rest of
`jobs/`; the job file itself ends when the run is finalized). The note keeps the numbers that were mirrored (the
project's files may be replaced by a later run), where each tracker put the run, and `tracker_errors`, the failures
that `track push` retries.
"""
from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import compute, fingerprint, runformat, runstore, sweep
from .errors import ExpError
from .interfaces import AcadusExpPluginError, JobState, RunInfo
from .trackers import TrackerUnreachable, public_uri, scrub

MIRRORABLE = (*runformat.TERMINAL, "lost")
# Trackers that did not answer in this process, by (project, kind): later runs do not wait for the same timeout again.
_UNREACHABLE: dict[tuple[str, str], str] = {}


# Notes -----------------------------------------------------------------------------------------

def notes_dir(root: Path) -> Path:
    return runstore.private_dir(runstore.jobs_dir(root) / "trackers")


def note_path(root: Path, run_id: str) -> Path:
    return runstore.jobs_dir(root) / "trackers" / f"{run_id}.json"


def read_note(root: Path, run_id: str) -> dict:
    try:
        data = json.loads(note_path(root, run_id).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_note(root: Path, run_id: str, note: dict) -> None:
    notes_dir(root)
    runformat.atomic_write(note_path(root, run_id), json.dumps(note, indent=2, ensure_ascii=False, sort_keys=True) + "\n")


def all_notes(root: Path) -> dict[str, dict]:
    directory = runstore.jobs_dir(root) / "trackers"
    out = {}
    if directory.is_dir():
        for p in sorted(directory.glob("*.json")):
            note = read_note(root, p.stem)
            if note:
                out[p.stem] = note
    return out


def _warning(run_id: str, kind: str, message: str) -> str:
    return f"tracker {kind}: {run_id} was not mirrored: {message}"


def warnings_of(root: Path, run_id: str) -> list[str]:
    """The warnings for the failed mirrors in the run's note, for a command that finalized the run without a warnings list."""
    return [_warning(run_id, e.get("tracker", "?"), e.get("message", "")) for e in read_note(root, run_id).get("tracker_errors", [])]


# Configuration ---------------------------------------------------------------------------------

@dataclass
class Setup:
    kind: str
    options: dict
    enabled: bool


def configured(cfg: compute.ComputeConfig) -> list[Setup]:
    return [Setup(kind, opts, opts.get("enabled", True)) for kind, opts in cfg.trackers.items()]


def _build(reg, setup: Setup):
    """The tracker object of `setup`. Raises AcadusExpPluginError when the kind is unknown, unusable, or cannot start."""
    try:
        cls = reg.get("tracker", setup.kind)
    except KeyError as e:
        raise AcadusExpPluginError(str(e.args[0])) from e
    return cls({k: v for k, v in setup.options.items() if k != "enabled"})


def _load_cfg(root: Path, reg) -> compute.ComputeConfig:
    kinds = {axis: reg.kinds(axis) for axis in ("host", "scheduler", "environment")}
    return compute.load_config(root, kinds=kinds)


# What is mirrored ------------------------------------------------------------------------------

def tags_of(rec: runformat.RunRecord) -> dict[str, str]:
    """Provenance tags. Only fields of the record, never values of the environment."""
    tags: dict[str, str] = {"acadus.run_id": rec.run_id, "acadus.producer": rec.producer_id, "acadus.state": rec.state,
                            "acadus.dirty": "true" if rec.produced_dirty else "false"}
    if rec.experiment_id:
        tags["acadus.experiment_id"] = rec.experiment_id
    if rec.produced_at_commit:
        tags["acadus.commit"] = rec.produced_at_commit
    name = (rec.target or {}).get("name")
    if name:
        tags["acadus.target"] = str(name)
    kind = (rec.environment_identity or {}).get("kind")
    if kind:
        tags["acadus.environment"] = str(kind)
    tests = [f"{t.get('idea')}@{t.get('version')}" for t in rec.tests if isinstance(t, dict) and t.get("idea")]
    if tests:
        tags["acadus.tests"] = ",".join(tests)
    return tags


def params_of(rec: runformat.RunRecord) -> dict[str, Any]:
    out = dict(rec.params or {})
    if rec.seed is not None:
        out["acadus.seed" if "seed" in out and out["seed"] != rec.seed else "seed"] = rec.seed
    return out


def info_of(rec: runformat.RunRecord) -> RunInfo:
    return RunInfo(run_id=rec.run_id, producer=rec.producer_id, target=(rec.target or {}).get("name"), params=params_of(rec),
                   experiment=rec.experiment_id, tags=tags_of(rec), started_at=rec.started_at, ended_at=rec.ended_at)


def metrics_of(root: Path, rec: runformat.RunRecord, note: dict) -> dict[str, float]:
    """The numeric value artifacts of the run: the ones the note holds, else those read from the files, else those
    that the experiment's state file captured when the run finished."""
    if note.get("metrics"):
        return {k: float(v) for k, v in note["metrics"].items()}
    values = sweep.capture_values(root, rec)
    if not values and rec.experiment_id:
        try:
            state = json.loads((root / ".acadus" / "experiments" / f"{rec.experiment_id}.state.json").read_text(encoding="utf-8"))
            for item in state.get("items", []):
                if item.get("run_id") == rec.run_id:
                    values = {k: float(v) for k, v in (item.get("values") or {}).items()}
        except (OSError, ValueError, TypeError):
            pass
    return values


def _figures(root: Path, rec: runformat.RunRecord, warnings: list[str]) -> list[Path]:
    out = []
    for art in rec.artifacts:
        if art.kind != "figure":
            continue
        full = root / art.path
        expected = rec.outputs_hash.get(art.id)
        try:
            ok = full.is_file() and expected and fingerprint.output_hash(root, art) == expected
        except OSError:
            ok = False
        if ok:
            out.append(full)
        else:
            warnings.append(f"figure '{art.id}' of {rec.run_id} was not uploaded: {art.path} is missing or no longer the file this run wrote")
    return out


# Mirroring -------------------------------------------------------------------------------------

def mirror_one(root: Path, rec: runformat.RunRecord, setup: Setup, tracker: Any, note: dict, warnings: list[str]) -> str:
    """Mirrors `rec` through `tracker` and returns the tracker's id for the run. Raises AcadusExpPluginError."""
    info = info_of(rec)
    external = tracker.start(info)
    tracker.log_params(external, dict(info.params))
    metrics = metrics_of(root, rec, note)
    note["metrics"] = metrics
    if metrics:
        tracker.log_metrics(external, metrics)
    if setup.options.get("artifacts") and hasattr(tracker, "log_artifact"):
        for path in _figures(root, rec, warnings):
            tracker.log_artifact(external, str(path), artifact_path="figures")
    tracker.finish(external, JobState(rec.state))
    return external


def mirror_run(root: Path, rec: runformat.RunRecord, reg, setups: list[Setup], warnings: list[str], *, trackers: dict | None = None,
               use_breaker: bool = True, only: str | None = None) -> dict[str, dict]:
    """Mirrors the run to each enabled tracker in `setups` and updates its note. Returns kind to result
    (`{"ok": true, "external_id": ...}` or `{"ok": false, "error": ...}`). Never raises for a tracker failure."""
    note = read_note(root, rec.run_id)
    results: dict[str, dict] = {}
    at = runformat.iso()
    for setup in setups:
        if not setup.enabled or (only and setup.kind != only):
            continue
        key = (str(root), setup.kind)
        try:
            if use_breaker and key in _UNREACHABLE:
                raise TrackerUnreachable(f"skipped: {_UNREACHABLE[key]}")
            tracker = (trackers or {}).get(setup.kind) or _build(reg, setup)
            if trackers is not None:
                trackers[setup.kind] = tracker
            external = mirror_one(root, rec, setup, tracker, note, warnings)
        except AcadusExpPluginError as e:
            message = scrub(str(e))
            if isinstance(e, TrackerUnreachable) and not message.startswith("skipped"):
                _UNREACHABLE[key] = message
            results[setup.kind] = {"ok": False, "error": message}
            note.setdefault("tracker_errors", [])
            note["tracker_errors"] = [x for x in note["tracker_errors"] if x.get("tracker") != setup.kind] + [{"tracker": setup.kind, "at": at, "message": message}]
            warnings.append(_warning(rec.run_id, setup.kind, message))
        except Exception as e:  # noqa: BLE001 - an adapter bug must not fail a run either
            message = scrub(f"{type(e).__name__}: {e}")
            results[setup.kind] = {"ok": False, "error": message}
            note["tracker_errors"] = [x for x in note.get("tracker_errors", []) if x.get("tracker") != setup.kind] + [{"tracker": setup.kind, "at": at, "message": message}]
            warnings.append(_warning(rec.run_id, setup.kind, message))
        else:
            results[setup.kind] = {"ok": True, "external_id": external}
            note["tracker_errors"] = [x for x in note.get("tracker_errors", []) if x.get("tracker") != setup.kind]
            describe = getattr(tracker, "describe", None)
            where = (describe() if describe else {}).get("tracking_uri")
            experiment = setup.options.get("experiment_name") or rec.experiment_id or rec.producer_id
            note.setdefault("trackers", {})[setup.kind] = {"external_id": external, "experiment": experiment, "tracking_uri": where, "mirrored_at": at}
    if not note.get("tracker_errors"):
        note.pop("tracker_errors", None)
    note.update(run_id=rec.run_id, last_attempt=at)
    try:
        write_note(root, rec.run_id, note)
    except OSError as e:
        warnings.append(f"tracker note of {rec.run_id} could not be written: {e}")
    return results


def mirror_finalized(root: Path, rec: runformat.RunRecord | None, reg, warnings: list[str] | None) -> None:
    """The hook of `runs.reconcile`: mirror a run that was just finalized. It never raises."""
    warnings = warnings if warnings is not None else []
    try:
        if rec is None or rec.state not in MIRRORABLE or "aggregate_of" in rec.extra:
            return
        cfg = _load_cfg(Path(root), reg)
        setups = [s for s in configured(cfg) if s.enabled]
        if not setups:
            return
        mirror_run(Path(root), rec, reg, setups, warnings)
    except Exception as e:  # noqa: BLE001
        warnings.append(f"tracker mirror skipped: {scrub(f'{type(e).__name__}: {e}')}")


# Commands --------------------------------------------------------------------------------------

def _select(root: Path, run: str | None, experiment: str | None, all_: bool) -> list[runformat.RunRecord]:
    chosen = sum(1 for x in (run, experiment, all_ or None) if x)
    if chosen != 1:
        raise ExpError("name what to push: a RUN id, --experiment ID, or --all", code="invalid-arguments")
    if run:
        if not runformat.NAME.match(run):
            raise ExpError(f"'{run}' is not a run id; `acadus-exp runs` lists the ones that exist", code="run-not-found")
        rec = runstore.read_run(root, run)
        if rec is None:
            raise ExpError(f"No run '{run}' in .acadus/runs. `acadus-exp runs` lists the ones that exist.", code="run-not-found")
        return [rec]
    records, _ = runstore.all_records(root)
    records = [r for r in records if "aggregate_of" not in r.extra and r.state in MIRRORABLE]
    if experiment:
        records = [r for r in records if r.experiment_id == experiment]
        if not records:
            raise ExpError(f"no finished run belongs to experiment '{experiment}'", code="experiment-not-found")
    records.sort(key=lambda r: (r.timestamp or "", r.run_id))
    return records


def _needs_push(root: Path, rec: runformat.RunRecord, setups: list[Setup]) -> bool:
    note = read_note(root, rec.run_id)
    done = note.get("trackers", {})
    return bool(note.get("tracker_errors")) or any(s.kind not in done for s in setups)


def push(root: Path, reg, *, run: str | None = None, experiment: str | None = None, all_: bool = False, tracker: str | None = None,
         force: bool = False, progress: Callable[[str], None] = lambda s: None) -> dict:
    """Mirrors runs again. A named run is always mirrored; `--experiment` and `--all` mirror the runs that were never
    mirrored or whose note holds an error, and with `force` every run."""
    cfg = _load_cfg(root, reg)
    setups = [s for s in configured(cfg) if s.enabled and (tracker is None or s.kind == tracker)]
    if not setups:
        if tracker and tracker not in cfg.trackers:
            raise ExpError(f"no tracker '{tracker}' is configured; add it under `trackers:` in .acadus/compute.yaml", code="no-tracker")
        raise ExpError("no tracker is enabled; add one under `trackers:` in .acadus/compute.yaml (see docs/trackers.md)", code="no-tracker")
    records = _select(root, run, experiment, all_)
    todo = [r for r in records if run or force or _needs_push(root, r, setups)]
    warnings: list[str] = []
    built: dict = {}
    pushed, failed, results = 0, 0, []
    for rec in todo:
        res = mirror_run(root, rec, reg, setups, warnings, trackers=built, use_breaker=False)
        ok = all(r["ok"] for r in res.values())
        pushed += ok
        failed += not ok
        results.append({"run_id": rec.run_id, "trackers": res})
        progress(f"{rec.run_id}: " + ", ".join(f"{k} {'ok' if v['ok'] else 'failed'}" for k, v in res.items()))
    return {"status": "success" if not failed else "failure", "selected": len(records), "pushed": pushed, "failed": failed,
            "skipped": len(records) - len(todo), "runs": results, "warnings": warnings,
            **({"reason": f"{failed} run(s) could not be mirrored; see warnings and `acadus-exp track status`"} if failed else {})}


def status(root: Path, reg) -> dict:
    cfg = _load_cfg(root, reg)
    notes = all_notes(root)
    out = []
    for setup in configured(cfg):
        uri = setup.options.get("tracking_uri") or (_env("MLFLOW_TRACKING_URI") if setup.kind == "mlflow" else None)
        item: dict[str, Any] = {"kind": setup.kind, "enabled": setup.enabled, "tracking_uri": public_uri(uri),
                                "experiment_name": setup.options.get("experiment_name"), "artifacts": bool(setup.options.get("artifacts", False))}
        try:
            reg.get("tracker", setup.kind)
            item["available"] = True
        except KeyError as e:
            item["available"] = False
            item["problem"] = str(e.args[0])
        if item["available"] and setup.kind == "mlflow":
            try:
                import mlflow  # noqa: F401
                item["version"] = mlflow.__version__
            except ImportError:
                item["available"] = False
                item["problem"] = "the mlflow package is not installed; run `pip install 'acadus-exp[mlflow]'`"
        mirrored = [(n["trackers"][setup.kind]["mirrored_at"], rid) for rid, n in notes.items() if setup.kind in n.get("trackers", {})]
        errors = [(e["at"], rid, e["message"]) for rid, n in notes.items() for e in n.get("tracker_errors", []) if e.get("tracker") == setup.kind]
        item["mirrored_runs"] = len(mirrored)
        item["runs_with_errors"] = len(errors)
        last_ok = max(mirrored, default=None)
        last_err = max(errors, default=None)
        item["last_mirror"] = None
        if last_ok or last_err:
            if last_err and (not last_ok or last_err[0] >= last_ok[0]):
                item["last_mirror"] = {"ok": False, "run_id": last_err[1], "at": last_err[0], "message": last_err[2]}
            else:
                item["last_mirror"] = {"ok": True, "run_id": last_ok[1], "at": last_ok[0]}
        out.append(item)
    problems = [{"message": p.message, "field": p.field} for p in cfg.problems if (p.field or "").startswith("trackers")]
    return {"status": "success", "trackers": out, "problems": problems, "retry": "acadus-exp track push --all" if any(t["runs_with_errors"] for t in out) else None}


def _env(name: str) -> str | None:
    import os
    return os.environ.get(name)


def import_runs(root: Path, reg, *, experiment: str, tracker: str | None = None, limit: int = 100) -> dict:
    cfg = _load_cfg(root, reg)
    setups = [s for s in configured(cfg) if s.enabled and (tracker is None or s.kind == tracker)]
    if not setups:
        raise ExpError("no tracker is enabled; add one under `trackers:` in .acadus/compute.yaml (see docs/trackers.md)", code="no-tracker")
    setup = setups[0]
    try:
        obj = _build(reg, setup)
        lister = getattr(obj, "list_runs", None)
        if lister is None:
            raise AcadusExpPluginError(f"tracker '{setup.kind}' cannot list runs")
        runs = lister(experiment, limit)
    except AcadusExpPluginError as e:
        raise ExpError(scrub(str(e)), code="tracker-failed") from e
    return {"status": "success", "tracker": setup.kind, "experiment": experiment, "count": len(runs), "runs": runs,
            "note": "Listed for comparison only. acadus-exp creates run records from its own runs, so these are not imported."}
