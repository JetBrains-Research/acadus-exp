"""`experiment export`: one run export per finished run, a bundle manifest, and the acadus-kb command.

The files go to `.acadus/exports/<experiment id>/`: `<run id>.json` for each finished run,
`<aggregate run id>.json` for the aggregate, and `bundle.json` listing them. The command printed is
`acadus-kb ideation result add` with one `--run` per run, so one result cites every run. acadus-kb
accepts at most 50 runs and 1,000,000 bytes of exports per result, and reads the format name
`acadus-run/1` or `acadus-run/2`; the files carry `acadus-run/2` by default (`run_format`), and `acadus-run/1` is there for older acadus-kb builds, which ignore the version 2 keys.
See `docs/experiments.md`.
"""
from __future__ import annotations

import json
import shlex
from pathlib import Path

import yaml

from . import runformat, runstore
from .errors import ExpError

BUNDLE_FORMAT = "acadus-experiment-bundle/1"
KB_MAX_RUNS = 50
KB_MAX_BYTES = 1_000_000
RUN_FORMATS = ("acadus-run/1", "acadus-run/2")
OUTCOMES = ("supports", "contradicts", "mixed", "inconclusive")


def bundle_dir(root: Path, experiment_id: str) -> Path:
    return runstore.acadus_dir(root) / "exports" / experiment_id


def project_label(root: Path) -> str:
    """The manifest's `project` when it names one, else the folder's name (as `acadus-exp export` does)."""
    manifest = root / ".acadus" / "manifest.yaml"
    if manifest.is_file():
        try:
            declared = (yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}).get("project")
        except (yaml.YAMLError, AttributeError, OSError):
            declared = None
        if isinstance(declared, str) and declared.strip():
            return declared
    return root.name


def _export_of(root: Path, run_id: str, project: str, run_format: str) -> dict:
    rec = runstore.read_run(root, run_id)
    if rec is None:
        raise ExpError(f"run '{run_id}' has no record", code="run-not-found")
    try:
        export = runformat.build_export(rec, project)
    except runformat.ExportRefused as e:
        raise ExpError(f"run '{run_id}' cannot be exported: {e}", code=e.code, run_id=run_id) from e
    export["format"] = run_format
    return export


def kb_tests_ref(tests: list[dict]) -> str | None:
    """`idea@version`, or `acadus-kb:<kb id>/idea@version` when the experiment names the knowledge base."""
    if len(tests) != 1:
        return None
    t = tests[0]
    ref = f"{t['idea']}@{t['version']}"
    return f"acadus-kb:{t['kb']}/{ref}" if t.get("kb") else ref


def kb_command(files: list[Path], tests: list[dict], outcome: str | None, statement: str | None) -> list[str]:
    argv = ["acadus-kb", "ideation", "result", "add", "--tests", kb_tests_ref(tests) or "IDEA@N",
            "--outcome", outcome or "OUTCOME", "--statement", statement or "WHAT THE RESULT SHOWS"]
    for f in files:
        argv += ["--run", str(f)]
    return argv


def export_bundle(root: Path, state: dict, *, aggregate: dict | None, out_dir: Path | None = None, run_format: str = "acadus-run/2",
                  outcome: str | None = None, statement: str | None = None, allow_incomplete: bool = False) -> dict:
    """Writes the bundle and returns its description (the JSON of the command)."""
    root = Path(root)
    exp_id = state["experiment_id"]
    if run_format not in RUN_FORMATS:
        raise ExpError(f"--run-format must be one of {', '.join(RUN_FORMATS)}", code="invalid-arguments")
    if outcome is not None and outcome not in OUTCOMES:
        raise ExpError(f"--outcome must be one of {', '.join(OUTCOMES)}", code="invalid-arguments")
    items = state["items"]
    finished = [i for i in items if i["state"] == "finished" and i.get("run_id")]
    others = [i for i in items if i not in finished]
    if others and not allow_incomplete:
        counts = {}
        for i in others:
            counts[i["state"]] = counts.get(i["state"], 0) + 1
        detail = ", ".join(f"{n} {s}" for s, n in sorted(counts.items()))
        raise ExpError(f"experiment '{exp_id}' is not complete: {detail} of {len(items)} planned runs did not finish. "
                       f"Run it again to finish them, or pass --allow-incomplete to export the {len(finished)} finished runs",
                       code="experiment-incomplete", unfinished=counts)
    if not finished:
        raise ExpError(f"experiment '{exp_id}' has no finished run to export", code="nothing-to-export")
    if len(finished) > KB_MAX_RUNS:
        raise ExpError(f"experiment '{exp_id}' has {len(finished)} finished runs, and acadus-kb records at most {KB_MAX_RUNS} in one result. "
                       f"Split the experiment (fewer seeds or configurations per file)", code="too-many-runs", runs=len(finished), limit=KB_MAX_RUNS)
    project = project_label(root)
    exports = [(i, _export_of(root, i["run_id"], project, run_format)) for i in finished]
    texts = [runformat.encode_export(e) for _, e in exports]
    for (i, _), text in zip(exports, texts, strict=True):
        size = len(text.encode("utf-8"))
        if size > runformat.MAX_EXPORT_BYTES:
            raise ExpError(f"the export of run '{i['run_id']}' is {size} bytes, over the {runformat.MAX_EXPORT_BYTES}-byte limit of the format",
                           code="too-large", run_id=i["run_id"])
    total = sum(len(json.dumps(e, default=str)) for _, e in exports)  # acadus-kb's own measure
    if total > KB_MAX_BYTES:
        raise ExpError(f"the run exports are {total} bytes together, and acadus-kb accepts at most {KB_MAX_BYTES} for one result. "
                       f"Split the experiment or declare fewer artifacts and inputs", code="bundle-too-large", bytes=total, limit=KB_MAX_BYTES)

    directory = out_dir or bundle_dir(root, exp_id)
    previous = directory / "bundle.json"
    stale: set[str] = set()
    if previous.is_file():
        try:
            old = json.loads(previous.read_text(encoding="utf-8"))
            stale = {r["file"] for r in old.get("runs", [])} | ({old["aggregate"]["export"]} if (old.get("aggregate") or {}).get("export") else set())
        except (ValueError, KeyError, TypeError, OSError):
            stale = set()
    files: list[Path] = []
    runs_listed = []
    for (item, _), text in zip(exports, texts, strict=True):
        path = directory / f"{item['run_id']}.json"
        runformat.atomic_write(path, text)
        files.append(path)
        runs_listed.append({"run_id": item["run_id"], "file": path.name, "configuration": item["configuration"], "seed": item["seed"],
                            "params": item["params"]})
    warnings: list[str] = []
    agg_entry = None
    if aggregate is not None:
        agg_entry = {"path": str(aggregate["path"].relative_to(root).as_posix()), "run_id": aggregate["run_id"], "export": None}
        try:
            agg_export = _export_of(root, aggregate["run_id"], project, run_format)
            agg_path = directory / f"{aggregate['run_id']}.json"
            runformat.atomic_write(agg_path, runformat.encode_export(agg_export))
            agg_entry["export"] = agg_path.name
        except ExpError as e:
            warnings.append(f"the aggregate record could not be exported: {e}")
    keep = {r["file"] for r in runs_listed} | ({agg_entry["export"]} if agg_entry and agg_entry["export"] else set())
    for name in stale - keep:
        (directory / name).unlink(missing_ok=True)

    tests = state.get("tests") or []
    argv = kb_command(files, tests, outcome, statement)
    if kb_tests_ref(tests) is None:
        warnings.append("the experiment names no single idea version in 'tests', so the command has the placeholder IDEA@N for --tests")
    if outcome is None or statement is None:
        warnings.append("replace OUTCOME and the statement in the command with your own words (pass --outcome and --statement to fill them in)")
    manifest = {"format": BUNDLE_FORMAT, "experiment_id": exp_id, "project": project, "producer": state["producer"], "tests": tests,
                "target": state.get("target"), "commit": state.get("commit"), "run_format": run_format, "runs": runs_listed,
                "excluded": [{"run_id": i.get("run_id"), "configuration": i["configuration"], "seed": i["seed"], "state": i["state"]} for i in others],
                "aggregate": agg_entry, "total_bytes": total, "limits": {"max_runs": KB_MAX_RUNS, "max_bytes": KB_MAX_BYTES},
                "kb_command": shlex.join(argv)}
    bundle_file = directory / "bundle.json"
    runformat.atomic_write(bundle_file, json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    return {"experiment_id": exp_id, "bundle": str(bundle_file), "directory": str(directory), "runs": len(files), "excluded": len(others),
            "total_bytes": total, "run_format": run_format, "aggregate": agg_entry, "files": [str(f) for f in files],
            "command": shlex.join(argv), "argv": argv, "warnings": warnings}
