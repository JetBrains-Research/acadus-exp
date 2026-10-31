"""The `acadus-exp` command. Every command prints one machine-readable JSON
line as the last line of its output, so a shell script and an agent can
both drive it."""
from __future__ import annotations

import argparse
import json
import platform
import shutil
import sys

from . import __version__, project
from .manifest_emit import ManifestError, merge_run_records

QUIET = False

TOOLS = ("ssh", "rsync", "git", "docker", "podman", "apptainer", "sbatch")


class ExpError(Exception):
    """A failure to report as `{"status": "failure", "reason": ...}`, with `extra` keys added."""

    def __init__(self, message: str, **extra):
        super().__init__(message)
        self.extra = extra


def say(text: str = "") -> None:
    if not QUIET:
        print(text)


def emit(result: dict) -> int:
    print(json.dumps(result, ensure_ascii=False, default=str))
    return 0 if result.get("status") in ("success", "ok", "no-op", "nothing-to-do") else 1


def _project(args):
    """The project root for a command, or None. A `--project` that is not a folder is an error."""
    explicit = getattr(args, "project", None)
    if explicit:
        from pathlib import Path
        if not Path(explicit).is_dir():
            raise ExpError(f"--project {explicit} is not a folder")
    return project.resolve(explicit)


def cmd_doctor(args) -> dict:
    root = _project(args)
    tools = {}
    for name in TOOLS:
        path = shutil.which(name)
        tools[name] = {"found": path is not None, "path": path}
    say(f"python        {platform.python_version()} ({sys.executable})")
    say(f"acadus-exp    {__version__}")
    say(f"project       {root if root else 'not found (no .acadus/ folder at or above here)'}")
    for name, info in tools.items():
        say(f"{name:<13} {info['path'] if info['found'] else 'missing'}")
    return {
        "status": "success",
        "python": platform.python_version(),
        "interpreter": sys.executable,
        "acadus_exp": __version__,
        "project": str(root) if root else None,
        "tools": tools,
    }


def cmd_emit_manifest(args) -> dict:
    if args.project_root:
        from pathlib import Path
        if not Path(args.project_root).is_dir():
            raise ExpError(f"{args.project_root} is not a folder")
        root = args.project_root
    else:
        # Like the helper's own lookup: the project if there is one, else the working directory.
        found = _project(args)
        root = str(found) if found else "."
    try:
        res = merge_run_records(root)
    except ManifestError as e:
        raise ExpError(str(e)) from e
    say(f"wrote {res['manifest']}: {len(res['added'])} added, {len(res['updated'])} updated, {res['producers']} producers")
    return {"status": "success", **res}


def cmd_export(args) -> dict:
    """Writes `.acadus/exports/<run id>.json` (acadus-run/2) for a finished run."""
    from pathlib import Path

    import yaml

    from . import runformat

    root = _project(args)
    if root is None:
        raise ExpError("no project found (no .acadus/ folder at or above here)")
    if not runformat.NAME.match(args.run):
        raise ExpError(f"'{args.run}' is not a run id (letters, digits, and . _ : + -)", code="invalid-name")
    found = None
    for path in sorted((root / ".acadus" / "runs").glob("*.json")):
        try:
            record = runformat.read_record(path)
        except runformat.RecordError:
            continue
        if path.stem == args.run or record.run_id == args.run:
            found = record
            break
    if found is None:
        raise ExpError(f"No run '{args.run}' in .acadus/runs. A run id is the name of its .json file.", code="run-not-found")
    name = root.name
    manifest = root / ".acadus" / "manifest.yaml"
    if manifest.is_file():
        try:
            declared = (yaml.safe_load(manifest.read_text(encoding="utf-8")) or {}).get("project")
        except (yaml.YAMLError, AttributeError):
            declared = None
        if isinstance(declared, str) and declared.strip():
            name = declared
    try:
        out = runformat.write_export(found, name, Path(root) / ".acadus" / "exports")
    except runformat.ExportRefused as e:
        raise ExpError(str(e), code=e.code) from e
    say(f"wrote {out}")
    return {"status": "success", "export": str(out), "run_id": found.run_id, "format": runformat.EXPORT_FORMAT}


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="acadus-exp", description="Run a project's experiments and record every run as provenance.")
    p.add_argument("--project", help="project root (default: nearest directory with .acadus/, from ACADUS_PROJECT_ROOT or the working directory)")
    p.add_argument("-q", "--quiet", action="store_true", help="print only the final JSON line")
    p.add_argument("--version", action="version", version=f"acadus-exp {__version__}")
    # The same flags after the subcommand name; SUPPRESS keeps a value given before it.
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--project", default=argparse.SUPPRESS, help=argparse.SUPPRESS)
    common.add_argument("-q", "--quiet", action="store_true", default=argparse.SUPPRESS, help="print only the final JSON line")
    sub = p.add_subparsers(dest="command", required=True)

    d = sub.add_parser("doctor", parents=[common], help="report the Python and package versions, the project, and the tools on PATH")
    d.set_defaults(func=cmd_doctor)

    e = sub.add_parser("emit-manifest", parents=[common],
                       help="merge the run records in .acadus/runs/ into .acadus/manifest.yaml")
    e.add_argument("project_root", nargs="?", help="project root (default: --project, else the nearest project, else the working directory)")
    e.set_defaults(func=cmd_emit_manifest)

    x = sub.add_parser("export", parents=[common], help="write the acadus-run/2 export of a finished run into .acadus/exports/")
    x.add_argument("run", help="run id (the name of its .json file in .acadus/runs/)")
    x.set_defaults(func=cmd_export)
    return p


def main(argv: list[str] | None = None) -> int:
    global QUIET
    args = build_parser().parse_args(argv)
    QUIET = args.quiet
    try:
        result = args.func(args)
    except ExpError as e:
        return emit({"status": "failure", "reason": str(e), **e.extra})
    except KeyboardInterrupt:
        return emit({"status": "failure", "reason": "interrupted"})
    return emit(result if isinstance(result, dict) else {"status": "success"})


if __name__ == "__main__":
    sys.exit(main())
