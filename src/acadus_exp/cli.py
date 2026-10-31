"""The `acadus-exp` command. Every command prints one machine-readable JSON
line as the last line of its output, so a shell script and an agent can
both drive it."""
from __future__ import annotations

import argparse
import json
import platform
import shutil
import sys

from . import __version__, compute, interfaces, manifest, project, registry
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


def _kinds(reg) -> dict:
    """The kinds the registry offers per axis, for the validation of configuration."""
    return {"host": reg.kinds("host"), "scheduler": reg.kinds("scheduler"), "environment": reg.kinds("environment")}


def _counts(problems) -> dict:
    errs = sum(1 for p in problems if p.is_error)
    return {"errors": errs, "warnings": len(problems) - errs}


def cmd_doctor(args) -> dict:
    root = _project(args)
    reg = registry.discover()
    problems = list(reg.problems())
    manifest_info = None
    if root is not None:
        m = manifest.load_manifest(root, reg.kinds("runner"))
        problems += m.problems
        manifest_info = {"path": m.path, "exists": m.exists, "version": m.version, "producers": len(m.producers)}
    cfg = compute.load_config(root, kinds=_kinds(reg))
    problems += cfg.all_problems()
    tools = {}
    for name in TOOLS:
        path = shutil.which(name)
        tools[name] = {"found": path is not None, "path": path}
    say(f"python        {platform.python_version()} ({sys.executable})")
    say(f"acadus-exp    {__version__}")
    say(f"project       {root if root else 'not found (no .acadus/ folder at or above here)'}")
    for name, info in tools.items():
        say(f"{name:<13} {info['path'] if info['found'] else 'missing'}")
    for interface, plugins in reg.plugins.items():
        for p in plugins:
            say(f"{interface:<13} {p.name} ({p.source}): {p.status}" + (f", {p.reason}" if p.reason else ""))
    for prob in problems:
        say(f"{prob.severity:<13} {prob.message}")
    return {
        "status": "success",
        "python": platform.python_version(),
        "interpreter": sys.executable,
        "acadus_exp": __version__,
        "project": str(root) if root else None,
        "tools": tools,
        "registry": reg.to_dict(),
        "api_version": interfaces.API_VERSION,
        "manifest": manifest_info,
        "config": {"layers": [{"layer": l.name, "path": str(l.path), "exists": l.exists} for l in cfg.layers],
                   "targets": len(cfg.targets), "default": cfg.default},
        "problems": [p.to_dict() for p in problems],
        **_counts(problems),
    }


def _require_project(args):
    root = _project(args)
    if root is None:
        raise ExpError("no project found: no .acadus/ folder at or above here (use --project)")
    return root


def cmd_manifest_check(args) -> dict:
    root = _require_project(args)
    reg = registry.discover()
    m = manifest.load_manifest(root, reg.kinds("runner"))
    if not m.exists:
        raise ExpError(f"no manifest at {m.path}")
    counts = _counts(m.problems)
    for prob in m.problems:
        say(f"{prob.severity}: {prob.message}")
    say(f"{m.path}: version {m.version}, {len(m.producers)} producers, {counts['errors']} errors, {counts['warnings']} warnings")
    return {
        "status": "success" if not counts["errors"] else "failure",
        "manifest": m.path,
        "version": m.version,
        "producers": [p.id for p in m.producers],
        "problems": [p.to_dict() for p in m.problems],
        **counts,
    }


def cmd_manifest_migrate(args) -> dict:
    import difflib
    import os
    import tempfile
    from pathlib import Path
    root = _require_project(args)
    path = manifest.manifest_path(root)
    if not path.is_file():
        raise ExpError(f"no manifest at {path}")
    text = path.read_text(encoding="utf-8")
    try:
        mig = manifest.migrate_v1_to_v2(text, str(path))
    except manifest.MigrationError as e:
        raise ExpError(str(e)) from e
    base = {"manifest": str(path), "from": mig.from_version, "to": 2, "dry_run": args.dry_run,
            "problems": [p.to_dict() for p in mig.problems]}
    if not mig.changed:
        say(f"{path} is already version 2")
        return {"status": "no-op", **base, "changed": False}
    diff = "".join(difflib.unified_diff(text.splitlines(True), mig.text.splitlines(True), "manifest.yaml (version 1)", "manifest.yaml (version 2)"))
    if args.dry_run:
        say(diff.rstrip())
        return {"status": "success", **base, "changed": False, "would_change": True, "diff": diff}
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".manifest-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(mig.text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    say(f"migrated {path} to version 2")
    return {"status": "success", **base, "changed": True}


def _config(args):
    root = _project(args)
    reg = registry.discover()
    return compute.load_config(root, kinds=_kinds(reg))


def cmd_targets_list(args) -> dict:
    cfg = _config(args)
    targets = []
    for name, entry in cfg.targets.items():
        item = {"name": name, "valid": entry.valid, "default": name == cfg.default,
                "layers": cfg.origin_of_target(name), "problems": [p.to_dict() for p in entry.problems]}
        if entry.target is not None:
            t = entry.target
            item["summary"] = {"host": t.host.ssh or t.host.kind, "scheduler": t.scheduler.kind, "env": t.env.kind}
        targets.append(item)
        say(f"{name:<16} {'ok' if entry.valid else 'invalid'}" + (f"  {item['summary']}" if "summary" in item else ""))
    return {
        "status": "success",
        "default": cfg.default,
        "layers": [{"layer": l.name, "path": str(l.path), "exists": l.exists} for l in cfg.layers],
        "targets": targets,
        "problems": [p.to_dict() for p in cfg.problems],
        **_counts(cfg.all_problems()),
    }


def cmd_targets_show(args) -> dict:
    cfg = _config(args)
    name = args.name or cfg.default
    if name is None:
        raise ExpError("name a target, or set 'default' in the configuration")
    entry = cfg.targets.get(name)
    if entry is None:
        raise ExpError(f"no target named '{name}' (defined: {', '.join(cfg.targets) or 'none'})")
    problems = [p.to_dict() for p in entry.problems]
    if entry.target is None:
        say(f"target {name} is invalid")
        for p in entry.problems:
            say(f"{p.severity}: {p.message}")
        return {"status": "failure", "reason": f"target '{name}' is invalid", "name": name, "problems": problems,
                "layers": cfg.origin_of_target(name)}
    say(f"target {name}")
    return {"status": "success", "name": name, "target": entry.target.to_dict(), "layers": cfg.origin_of_target(name), "problems": problems}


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

    m = sub.add_parser("manifest", help="check or migrate .acadus/manifest.yaml")
    msub = m.add_subparsers(dest="manifest_command", required=True)
    mc = msub.add_parser("check", parents=[common], help="print the manifest's problems as JSON")
    mc.set_defaults(func=cmd_manifest_check)
    mm = msub.add_parser("migrate", parents=[common], help="rewrite a version 1 manifest as version 2")
    mm.add_argument("--dry-run", action="store_true", help="print the change and write nothing")
    mm.set_defaults(func=cmd_manifest_migrate)

    t = sub.add_parser("targets", help="list and show the compute targets")
    tsub = t.add_subparsers(dest="targets_command", required=True)
    tl = tsub.add_parser("list", parents=[common], help="the merged targets, the layer of each key, and their problems")
    tl.set_defaults(func=cmd_targets_list)
    ts = tsub.add_parser("show", parents=[common], help="one resolved target")
    ts.add_argument("name", nargs="?", help="the target (default: the configured default)")
    ts.set_defaults(func=cmd_targets_show)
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
