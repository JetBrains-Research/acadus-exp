"""Implementation records, `.acadus/implementations/<id>.json` (format `acadus-implementation/1`).

The Acadus plugin writes a record for each implement job and commits it; acadus-exp only reads them.
`find_for_run` answers the one question an export asks: which implementation is behind this run's
producer. See `docs/implementations.md`.
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

from . import runformat
from .fingerprint import normalize_commit

IMPLEMENTATION_FORMAT = "acadus-implementation/1"
SCHEMA = "implementation-1.schema.json"
STATES = ("running", "done", "failed", "abandoned")
ID = re.compile(r"^impl-[a-z0-9-]+-[a-z0-9]{6}$")


def implementations_dir(root: Path) -> Path:
    return Path(root) / ".acadus" / "implementations"


def idea_ref(idea: dict) -> str:
    """`idea@version`, or `acadus-kb:<kb id>/idea@version` when the record names the knowledge base."""
    ref = f"{idea['idea']}@{idea['version']}"
    return f"acadus-kb:{idea['kb']}/{ref}" if idea.get("kb") else ref


def read_implementation(path: str | Path) -> dict:
    """The record at `path`, validated against `schema/implementation-1.schema.json` and against its file
    name. Raises `ValueError` with the first problem."""
    path = Path(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"{path.name}: {e}") from e
    if not isinstance(data, dict):
        raise ValueError(f"{path.name}: the record is not a JSON object")
    problems = runformat.schema_problems(data, SCHEMA)
    if problems:
        raise ValueError(f"{path.name}: {problems[0]}")
    if data["id"] != path.stem:
        raise ValueError(f"{path.name}: the id '{data['id']}' differs from the file name")
    return data


def list_implementations(root: Path) -> tuple[list[dict], list[str]]:
    """Every readable record under the project, sorted by id, and a message for each file that is not."""
    found: list[dict] = []
    problems: list[str] = []
    folder = implementations_dir(root)
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else []:
        try:
            found.append(read_implementation(path))
        except ValueError as e:
            problems.append(str(e))
    return found, problems


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """`git merge-base --is-ancestor`: true when `ancestor` is `descendant` or reachable from it (through any parent)."""
    try:
        p = subprocess.run(["git", "--no-optional-locks", "merge-base", "--is-ancestor", ancestor, descendant], cwd=repo,
                           capture_output=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return p.returncode == 0


def _newest_key(rec: dict) -> tuple[str, str, str]:
    return (rec.get("ended_at") or "", rec.get("created_at") or "", rec["id"])


def find_for_run(root: Path, producer_id: str, commit: str | None, records: list[dict] | None = None) -> dict | None:
    """The implementation behind a run of `producer_id` made at `commit`: the newest `done` record whose
    `producers` include the producer and whose `head_commit` is `commit` or an ancestor of it in the
    project's repository. Newest is by `ended_at`, then `created_at`, then id. None when `commit` is not a
    full object id (the run was not in git), the repository does not know a commit, or nothing matches.
    `records` is the list `list_implementations` returned, to avoid reading the folder again."""
    commit = normalize_commit(commit)
    if commit is None:
        return None
    if records is None:
        records, _ = list_implementations(root)
    candidates = [r for r in records if r["state"] == "done" and producer_id in r["producers"] and r.get("head_commit")]
    for rec in sorted(candidates, key=_newest_key, reverse=True):
        if rec["head_commit"] == commit or is_ancestor(Path(root), rec["head_commit"], commit):
            return rec
    return None


def export_block(rec: dict) -> dict:
    """The `run.implementation` object of an `acadus-run/2` export."""
    return {"id": rec["id"], "plan": rec["plan"], "idea": idea_ref(rec["idea"]),
            "base_commit": rec["base_commit"], "head_commit": rec["head_commit"]}
