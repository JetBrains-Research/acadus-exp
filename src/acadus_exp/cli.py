"""The `acadus-exp` command. Every command prints one machine-readable JSON
line as the last line of its output, so a shell script and an agent can
both drive it."""
from __future__ import annotations

import argparse
import contextlib
import json
import platform
import shutil
import signal
import sys
import time

from . import __version__, compute, interfaces, manifest, project, registry, runs, runstore
from .errors import ExpError
from .manifest_emit import ManifestError, merge_run_records

QUIET = False

TOOLS = ("ssh", "rsync", "git", "docker", "podman", "apptainer", "sbatch")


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
            raise ExpError(f"--project {explicit} is not a folder; pass the folder that contains .acadus/", code="no-project")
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
        raise ExpError(project.not_found_message(getattr(args, "project", None)), code="no-project")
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
    if cfg.is_implicit(compute.IMPLICIT_TARGET.name):
        t = compute.IMPLICIT_TARGET
        item = {"name": t.name, "valid": True, "default": cfg.default == t.name, "implicit": True, "layers": {}, "problems": [],
                "summary": {"host": t.host.kind, "scheduler": t.scheduler.kind, "env": t.env.kind}}
        targets.append(item)
        say(f"{t.name:<16} ok  {item['summary']}  (implicit)")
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
    if name is None and not cfg.targets:
        name = compute.IMPLICIT_TARGET.name
    elif name is None:
        raise ExpError(f"name a target or set 'default' in the configuration (defined: {cfg.defined()})", code="unknown-target")
    entry = cfg.entry(name)
    if entry is None:
        raise ExpError(f"no target named '{name}' (defined: {cfg.defined()}); name one of these, or add '{name}' under `targets:` in .acadus/compute.yaml", code="unknown-target")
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
        raise ExpError(project.not_found_message(getattr(args, "project", None)), code="no-project")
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
        raise ExpError(f"No run '{args.run}' in .acadus/runs. A run id is the name of its .json file; `acadus-exp runs` lists the ones that exist.", code="run-not-found")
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
        out = runformat.write_export(found, name, Path(root) / ".acadus" / "exports", root=root)
    except runformat.ExportRefused as e:
        raise ExpError(str(e), code=e.code) from e
    say(f"wrote {out}")
    return {"status": "success", "export": str(out), "run_id": found.run_id, "format": runformat.EXPORT_FORMAT}


def interfaces_states() -> list[str]:
    return [s.value for s in interfaces.JobState]


def _parse_params(items: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for item in items or []:
        name, sep, value = item.partition("=")
        if not sep or not name:
            raise ExpError(f"--param wants NAME=VALUE, got '{item}'", code="invalid-params")
        if name in out:
            raise ExpError(f"--param {name} is given twice", code="invalid-params")
        out[name] = value
    return out


@contextlib.contextmanager
def _stop_signals():
    """SIGINT and SIGTERM raise KeyboardInterrupt for the duration, also when the parent process left SIGINT ignored."""
    def handler(signum, frame):
        raise KeyboardInterrupt

    try:
        old = {sig: signal.signal(sig, handler) for sig in (signal.SIGINT, signal.SIGTERM)}
    except ValueError:  # not the main thread (an embedding program); it handles its own signals
        yield
        return
    try:
        yield
    finally:
        for sig, previous in old.items():
            signal.signal(sig, previous)


def _reason(rec) -> str:
    slurm = f" (Slurm state {rec.scheduler_state})" if rec.scheduler_state and rec.scheduler_state not in ("COMPLETED", "CANCELLED") else ""
    if rec.state == "cancelled":
        return "the run was cancelled"
    if rec.timed_out:
        return "the run exceeded its time limit" + slurm
    if rec.state == "lost":
        return "the run is lost: its job is gone and its outcome is unknown"
    if rec.state == "failed":
        return (f"the run failed with exit code {rec.exit_code}" if rec.exit_code is not None else "the run failed") + slurm
    return f"the run is {rec.state}"


def _tail(root, rec, stream: str = "stderr", lines: int = 10) -> str:
    name = rec.stderr_file if stream == "stderr" else rec.stdout_file
    if not name:
        return ""
    try:
        text = (runstore.runs_dir(root) / name).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    return "\n".join(text.rstrip("\n").splitlines()[-lines:])


def cmd_run(args) -> dict:
    root = _require_project(args)
    reg = registry.discover()
    m = manifest.load_manifest(root, reg.kinds("runner"))
    if not m.exists:
        raise ExpError(f"no manifest at {m.path}; a run needs a producer declared in it")
    if m.producer(args.producer) is None:
        own = [p.message for p in m.problems if p.scope == args.producer]
        if own:
            raise ExpError(f"producer '{args.producer}' is declared but unusable: {'; '.join(own)}", code="invalid-producer", problems=own)
    cfg = compute.load_config(root, kinds=_kinds(reg))
    overrides = _parse_params(args.param)
    warnings: list[str] = []
    with _stop_signals():
        started = runs.start_run(root, args.producer, reg=reg, manifest=m, cfg=cfg, target_name=args.target, overrides=overrides,
                                 seed=args.seed, timeout=args.timeout, wait_lock=not (args.no_wait_lock or args.detach), progress=say)
        warnings += started.warnings
        rec = started.record
        for w in warnings:
            say(f"warning: {w}")
        say(f"run {rec.run_id} started on target {(rec.target or {}).get('name')} (job {rec.job_id})")
        interrupted = False
        if args.detach:
            return {"status": "success", "detached": True, **runs.summary(rec, root), "warnings": warnings}
        try:
            rec = runs.wait_run(root, rec.run_id, reg)
        except KeyboardInterrupt:
            interrupted = True
            say("interrupted: cancelling the run")
            try:
                result = runs.cancel_run(root, rec.run_id, reg)
            except KeyboardInterrupt:
                result = runs.cancel_run(root, rec.run_id, reg, hurry=lambda: True)
            rec = result.record
        final: list[str] = []
        rec = runs.reconcile(root, rec.run_id, reg, final) or rec
        from . import tracking
        final += [w for w in tracking.warnings_of(root, rec.run_id) if w not in final]  # a mirror that ran while the run was awaited
        warnings += final
    out = {"status": "success" if rec.state == "finished" else "failure", **runs.summary(rec, root)}
    if rec.state != "finished":
        out["reason"] = _reason(rec)
        tail = _tail(root, rec)
        if tail:
            say("stderr (last lines):\n" + tail)
    if interrupted:
        out["interrupted"] = True
    for w in final:
        say(f"warning: {w}")
    out["warnings"] = warnings
    say(f"run {rec.run_id}: {rec.state}")
    return out


def _context(args):
    root = _require_project(args)
    return root, registry.discover()


def cmd_status(args) -> dict:
    root, reg = _context(args)
    if args.run:
        warnings: list[str] = []
        try:
            rec = runs.reconcile(root, args.run, reg, warnings) if runformat_name_ok(args.run) else None
        except (interfaces.HostError, interfaces.JobError) as e:
            if not runs.is_connection_problem(e):
                raise
            raise ExpError(f"cannot reach the host to ask about run {args.run} ({e}); the job keeps running there, so try again when the connection is back",
                           code=getattr(e, "code", None) or "host-unreachable") from e
        if rec is None:
            raise ExpError(f"No run '{args.run}' in .acadus/runs. A run id is the name of its .json file; `acadus-exp runs` lists the ones that exist.", code="run-not-found")
        say(f"{rec.run_id}: {rec.state}")
        return {"status": "success", "active": rec.state in runs.ACTIVE, **runs.summary(rec, root), "warnings": warnings}
    out, problems, warnings = [], [], []
    for run_id in runstore.job_run_ids(root):
        try:
            rec = runs.reconcile(root, run_id, reg, warnings)
        except (ExpError, interfaces.AcadusExpPluginError) as e:
            problems.append({"run_id": run_id, "message": str(e)})
            continue
        if rec is not None:
            out.append(runs.summary(rec, root))
            say(f"{rec.run_id}: {rec.state}")
    if not out:
        say("no active runs")
    return {"status": "success", "runs": out, "active": sum(1 for r in out if r["state"] in runs.ACTIVE),
            "problems": problems, "warnings": warnings}


def runformat_name_ok(name: str) -> bool:
    from . import runformat
    return bool(runformat.NAME.match(name))


def cmd_cancel(args) -> dict:
    root, reg = _context(args)
    if not runformat_name_ok(args.run):
        raise ExpError(f"'{args.run}' is not a run id (letters, digits, and . _ : + -); `acadus-exp runs` lists the ones that exist", code="run-not-found")
    result = runs.cancel_run(root, args.run, reg)
    say(result.message)
    return {"status": "success" if result.requested else "no-op", "message": result.message, "requested": result.requested,
            **runs.summary(result.record, root)}


def cmd_logs(args) -> dict:
    root, reg = _context(args)
    if args.follow and QUIET:
        raise ExpError("--follow prints the log as it grows and cannot be combined with -q", code="invalid-arguments")
    if not runformat_name_ok(args.run):
        raise ExpError(f"'{args.run}' is not a run id (letters, digits, and . _ : + -); `acadus-exp runs` lists the ones that exist", code="run-not-found")
    rec = runs.reconcile(root, args.run, reg)
    if rec is None:
        raise ExpError(f"No run '{args.run}' in .acadus/runs. A run id is the name of its .json file; `acadus-exp runs` lists the ones that exist.", code="run-not-found")
    stream = "stderr" if args.stderr else "stdout"
    offset = args.offset
    limit = args.limit
    out = sys.stdout.buffer
    last = b"\n"
    interrupted = False
    collected = b""
    try:
        while True:
            data, offset_next = runs.read_log(root, rec, reg, stream, offset, limit)
            if data:
                if QUIET:
                    collected += data
                else:
                    out.write(data)
                    out.flush()
                    last = data[-1:]
            offset = offset_next
            if not args.follow or (limit is not None and data):
                break
            if not data:
                rec = runs.reconcile(root, rec.run_id, reg) or rec
                if rec.state not in runs.ACTIVE:
                    data, offset = runs.read_log(root, rec, reg, stream, offset, limit)
                    if data:
                        out.write(data)
                        out.flush()
                        last = data[-1:]
                    break
                time.sleep(0.3)
    except KeyboardInterrupt:
        interrupted = True
    if not QUIET and last != b"\n":
        out.write(b"\n")
        out.flush()
    res = {"status": "success", "run_id": rec.run_id, "state": rec.state, "stream": stream, "next_offset": offset}
    if QUIET:
        res["text"] = collected.decode("utf-8", "replace")
    if interrupted:
        res["interrupted"] = True
    return res


def cmd_runs(args) -> dict:
    root, reg = _context(args)
    warnings: list[str] = []
    for run_id in runstore.job_run_ids(root):
        try:
            runs.reconcile(root, run_id, reg, warnings)
        except (ExpError, interfaces.AcadusExpPluginError) as e:
            warnings.append(f"{run_id}: {e}")
    records, skipped = runstore.all_records(root)
    if args.producer:
        records = [r for r in records if r.producer_id == args.producer]
    if args.state:
        records = [r for r in records if r.state == args.state]
    if args.active:
        records = [r for r in records if r.state in runs.ACTIVE]
    records.sort(key=lambda r: (r.timestamp or "", r.run_id), reverse=True)
    total = len(records)
    if args.limit:
        records = records[: args.limit]
    items = [runs.summary(r, root) for r in records]
    for item in items:
        say(f"{item['run_id']:<48} {item['state']}")
    return {"status": "success", "runs": items, "total": total, "skipped": skipped, "warnings": warnings}


def cmd_targets_check(args) -> dict:
    from . import checks
    root = _require_project(args)
    reg = registry.discover()
    cfg = compute.load_config(root, kinds=_kinds(reg))
    name = args.name or cfg.default
    if name is None and not cfg.targets:
        name = compute.IMPLICIT_TARGET.name
    elif name is None:
        raise ExpError(f"name a target or set 'default' in the configuration (defined: {cfg.defined()})", code="unknown-target")
    entry = cfg.entry(name)
    if entry is None:
        raise ExpError(f"no target named '{name}' (defined: {cfg.defined()}); name one of these, or add '{name}' under `targets:` in .acadus/compute.yaml", code="unknown-target")
    results = checks.check_target(root, entry, reg)
    for c in results:
        say(f"{c['status']:<8} {c['check']:<17} {c['message']}")
    failed = sum(1 for c in results if c["status"] == "failed")
    return {"status": "success" if not failed else "failure", "target": name, "checks": results, "failed": failed,
            "warnings": sum(1 for c in results if c["status"] == "warning"),
            **({"reason": f"{failed} check{'s' if failed != 1 else ''} failed"} if failed else {})}


def cmd_experiment_run(args) -> dict:
    from . import experiment_cmds
    return experiment_cmds.cmd_run(args)


def cmd_experiment_status(args) -> dict:
    from . import experiment_cmds
    return experiment_cmds.cmd_status(args)


def cmd_experiment_cancel(args) -> dict:
    from . import experiment_cmds
    return experiment_cmds.cmd_cancel(args)


def cmd_experiment_list(args) -> dict:
    from . import experiment_cmds
    return experiment_cmds.cmd_list(args)


def cmd_experiment_compare(args) -> dict:
    from . import experiment_cmds
    return experiment_cmds.cmd_compare(args)


def cmd_experiment_export(args) -> dict:
    from . import experiment_cmds
    return experiment_cmds.cmd_export(args)


def cmd_track_push(args) -> dict:
    from . import tracking
    root, reg = _context(args)
    res = tracking.push(root, reg, run=args.run, experiment=args.experiment, all_=args.all, tracker=args.tracker, force=args.force, progress=say)
    for w in res["warnings"]:
        say(f"warning: {w}")
    return res


def cmd_track_status(args) -> dict:
    from . import tracking
    root, reg = _context(args)
    res = tracking.status(root, reg)
    for t in res["trackers"]:
        last = t["last_mirror"]
        say(f"{t['kind']:<8} {'enabled' if t['enabled'] else 'disabled':<9} {t['tracking_uri'] or 'no tracking_uri'}  mirrored {t['mirrored_runs']}, with errors {t['runs_with_errors']}"
            + (f", last {'ok' if last['ok'] else 'failed'} ({last['run_id']})" if last else ""))
    if not res["trackers"]:
        say("no tracker is configured (see docs/trackers.md)")
    return res


def cmd_track_import(args) -> dict:
    from . import tracking
    root, reg = _context(args)
    res = tracking.import_runs(root, reg, experiment=args.experiment, tracker=args.tracker, limit=args.limit)
    for r in res["runs"]:
        say(f"{r['external_id']}  {r['state']:<9} {r['name']}")
    return res


def cmd_serve(args) -> dict:
    root = _require_project(args)
    try:
        import mcp  # noqa: F401
    except ImportError as e:
        raise ExpError("the MCP server needs the `mcp` extra: pip install 'acadus-exp[mcp]'") from e
    from .mcp_server import serve
    serve(root)
    raise SystemExit(0)  # stdout carried the protocol; no closing JSON line


def cmd_agent(args) -> dict:
    from . import agents
    if args.agent_command == "install":
        res = agents.install(args.agent, scope=args.scope, root=_project(args), name=args.name, dry_run=args.dry_run)
    else:
        res = agents.uninstall(args.agent, scope=args.scope, name=args.name, dry_run=args.dry_run)
    for step in res["steps"]:
        say(step)
    return res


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
    tc = tsub.add_parser("check", parents=[common], help="check a target against this machine (interpreter, uv, virtual environment, working directory)")
    tc.add_argument("name", nargs="?", help="the target (default: the configured default, else the implicit local one)")
    tc.set_defaults(func=cmd_targets_check)

    tr = sub.add_parser("track", help="mirror runs to an experiment tracker and list a tracker's runs")
    trsub = tr.add_subparsers(dest="track_command", required=True)
    tp = trsub.add_parser("push", parents=[common], help="mirror runs to the configured trackers again (the ones that failed, or never went)")
    tp.add_argument("run", nargs="?", help="a run id (always mirrored)")
    tp.add_argument("--experiment", metavar="ID", help="every run of this experiment that was not mirrored or failed to be")
    tp.add_argument("--all", action="store_true", help="every run that was not mirrored or failed to be")
    tp.add_argument("--tracker", metavar="NAME", help="only this tracker (default: every enabled one)")
    tp.add_argument("--force", action="store_true", help="mirror the selected runs again even when they were mirrored")
    tp.set_defaults(func=cmd_track_push)
    ts_ = trsub.add_parser("status", parents=[common], help="the configured trackers, how many runs reached each, and the last mirror result")
    ts_.set_defaults(func=cmd_track_status)
    ti = trsub.add_parser("import", parents=[common], help="list a tracker experiment's runs as JSON, for comparison (creates no records)")
    ti.add_argument("--experiment", metavar="NAME", required=True, help="the experiment's name in the tracker")
    ti.add_argument("--tracker", metavar="NAME", help="the tracker (default: the first enabled one)")
    ti.add_argument("--limit", type=int, default=100, metavar="N", help="at most this many runs, newest first (default 100)")
    ti.set_defaults(func=cmd_track_import)

    r = sub.add_parser("run", parents=[common], help="run a producer on a target and record the run")
    r.add_argument("producer", help="the producer's id in the manifest")
    r.add_argument("--target", help="the target (default: the producer's target, then the configured default, then an implicit local one)")
    r.add_argument("--param", action="append", metavar="NAME=VALUE", help="a declared parameter (repeatable)")
    r.add_argument("--seed", type=int, help="the run's random seed, recorded and passed as ACADUS_SEED")
    mode = r.add_mutually_exclusive_group()
    mode.add_argument("--wait", action="store_true", help="wait for the run to end (the default); Ctrl-C or SIGTERM cancels it")
    mode.add_argument("--detach", action="store_true", help="return as soon as the run has started; `status` finalizes it later")
    r.add_argument("--timeout", type=float, metavar="SECONDS", help="stop the command after this long and record the run as failed")
    r.add_argument("--no-wait-lock", action="store_true", help="fail at once when the producer already has a run in progress, instead of waiting for it")
    r.set_defaults(func=cmd_run)

    st = sub.add_parser("status", parents=[common], help="the state of a run, or of every run in progress")
    st.add_argument("run", nargs="?", help="a run id (default: all runs in progress)")
    st.set_defaults(func=cmd_status)

    lg = sub.add_parser("logs", parents=[common], help="print a run's stdout (or stderr)")
    lg.add_argument("run", help="a run id")
    lg.add_argument("--stderr", action="store_true", help="the standard error stream instead of the standard output")
    lg.add_argument("--follow", "-f", action="store_true", help="keep printing as the log grows, until the run ends")
    lg.add_argument("--offset", type=int, default=0, metavar="BYTES", help="start at this byte")
    lg.add_argument("--limit", type=int, metavar="BYTES", help="print at most this many bytes")
    lg.set_defaults(func=cmd_logs)

    ca = sub.add_parser("cancel", parents=[common], help="stop a run in progress")
    ca.add_argument("run", help="a run id")
    ca.set_defaults(func=cmd_cancel)

    ru = sub.add_parser("runs", parents=[common], help="list the run records in .acadus/runs/, newest first")
    ru.add_argument("--producer", help="only this producer's runs")
    ru.add_argument("--state", choices=interfaces_states(), help="only runs in this state")
    ru.add_argument("--active", action="store_true", help="only runs in progress (queued or running), finalizing those that ended first")
    ru.add_argument("--limit", type=int, default=50, metavar="N", help="at most N runs (default 50, 0 for all)")
    ru.set_defaults(func=cmd_runs)

    from . import experiment_cmds
    experiment_cmds.add_parsers(sub, common)

    se = sub.add_parser("serve", help="serve mcp: the run commands as an MCP server on stdio, for the project given by --project")
    se.add_argument("what", choices=["mcp"])
    se.set_defaults(func=cmd_serve)

    ag = sub.add_parser("agent", help="register or remove the MCP server in Claude Code or Codex")
    asub = ag.add_subparsers(dest="agent_command", required=True)
    for verb, text in (("install", "register the MCP server for this project"), ("uninstall", "remove the registration")):
        a = asub.add_parser(verb, parents=[common], help=text)
        a.add_argument("agent", choices=["claude", "codex"])
        a.add_argument("--scope", choices=["user", "project", "local"], default="user", help="where the agent stores the registration (default user)")
        a.add_argument("--name", default="acadus-exp", help="the server's name in the agent (default acadus-exp)")
        a.add_argument("--dry-run", action="store_true", help="print the commands and run nothing")
        a.set_defaults(func=cmd_agent)
    return p


def main(argv: list[str] | None = None) -> int:
    global QUIET
    args = build_parser().parse_args(argv)
    QUIET = args.quiet
    try:
        result = args.func(args)
    except ExpError as e:
        return emit({"status": "failure", "reason": str(e), **e.extra})
    except interfaces.HostError as e:
        return emit({"status": "failure", "reason": str(e), "code": e.code or "host-error"})
    except interfaces.AcadusExpPluginError as e:
        return emit({"status": "failure", "reason": str(e)})
    except KeyboardInterrupt:
        return emit({"status": "failure", "reason": "interrupted"})
    return emit(result if isinstance(result, dict) else {"status": "success"})


if __name__ == "__main__":
    sys.exit(main())
