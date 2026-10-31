"""Merge run records into the project's manifest (`acadus-exp emit-manifest`)."""
from __future__ import annotations

import json
import os

import yaml


class ManifestError(Exception):
    """The existing manifest cannot be merged into."""


def _load_manifest(manifest_path: str) -> dict:
    if not os.path.exists(manifest_path):
        return {}
    try:
        with open(manifest_path) as f:
            existing = yaml.safe_load(f) or {}
    except (yaml.YAMLError, UnicodeDecodeError) as e:
        raise ManifestError(f"{manifest_path} is not valid YAML: {e}") from e
    if not isinstance(existing, dict):
        raise ManifestError(f"{manifest_path} must hold a mapping at the top level")
    producers = existing.get("producers", [])
    if not isinstance(producers, list) or not all(isinstance(p, dict) and "id" in p for p in producers):
        raise ManifestError(f"{manifest_path}: 'producers' must be a list of entries that each have an 'id'")
    return existing


def merge_run_records(project_root: str = ".") -> dict:
    """Merge the most recent successful run record of each producer into `.acadus/manifest.yaml`.

    Run records come from `acadus_exp.artifact` (and from the Acadus plugin's own runner)
    in `.acadus/runs/`. Nothing is scanned statically. A producer already in the manifest keeps
    the fields only the manifest knows (interpreter, args, env, cwd, tests); its script,
    inputs, and artifacts are replaced by the record's. Returns what was written.
    """
    manifest_path = os.path.join(project_root, ".acadus", "manifest.yaml")
    existing = _load_manifest(manifest_path)

    existing.setdefault("version", 1)
    existing.setdefault("producers", [])
    added: list[str] = []
    updated: list[str] = []

    runs_dir = os.path.join(project_root, ".acadus", "runs")
    if os.path.isdir(runs_dir):
        records_by_id = {}
        for fname in sorted(os.listdir(runs_dir)):
            if not fname.endswith(".json"):
                continue
            try:
                with open(os.path.join(runs_dir, fname)) as f:
                    record = json.load(f)
            except (ValueError, OSError):
                continue
            if not isinstance(record, dict):
                continue
            if record.get("aggregate_of"):
                continue  # the pseudo-producer of `experiment aggregate`, not a script
            if record.get("exit_code", 1) == 0:
                pid = record.get("producer_id")
                if pid:
                    records_by_id[pid] = record

        existing_ids = {p["id"] for p in existing["producers"]}
        for pid, record in records_by_id.items():
            fresh = {
                "script": record.get("script", ""),
                "inputs": record.get("inputs", []),
                "artifacts": record.get("artifacts", []),
            }
            if pid in existing_ids:
                # Keep what only the manifest knows (interpreter, args, env, cwd, tests).
                existing["producers"] = [
                    {**p, **fresh} if p["id"] == pid else p
                    for p in existing["producers"]
                ]
                updated.append(pid)
            else:
                producer = {"id": pid, **fresh}
                tests = [{k: v for k, v in t.items() if v is not None} for t in record.get("tests", []) if isinstance(t, dict)]
                if tests:
                    producer["tests"] = tests
                existing["producers"].append(producer)
                added.append(pid)

    os.makedirs(os.path.dirname(manifest_path), exist_ok=True)
    with open(manifest_path, "w") as f:
        yaml.dump(existing, f, default_flow_style=False, sort_keys=False)
    return {"manifest": manifest_path, "producers": len(existing["producers"]), "added": added, "updated": updated}


def emit_manifest(project_root="."):
    """Merge the most recent successful run records from .acadus/runs/ into .acadus/manifest.yaml.

    This does not perform a static scan; it relies on run records written by
    `acadus_exp.artifact` during script execution. To declare artifacts without running the
    script, use the IDE's 'Acadus: Declare as artifact' intention on the producing call site.
    """
    merge_run_records(project_root)
