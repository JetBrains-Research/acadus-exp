"""The `acadus-exp experiment ...` commands. Each `cmd_*` takes the parsed arguments and returns the JSON
the command prints; `cli.py` registers the parsers (`add_parsers`) and `mcp_server.py` calls the same functions."""
from __future__ import annotations

from pathlib import Path

from . import aggregate, bundle, compute, manifest, registry, sweep
from . import experiment as exp_mod
from .errors import ExpError


def _say(text: str = "") -> None:
    from . import cli
    cli.say(text)


def _context(args):
    from . import cli
    root = cli._require_project(args)
    reg = registry.discover()
    m = manifest.load_manifest(root, reg.kinds("runner"))
    return root, reg, m


def _need_manifest(m) -> None:
    if not m.exists:
        raise ExpError(f"no manifest at {m.path}; an experiment needs a producer declared in it")


def _config(root, reg):
    from . import cli
    return compute.load_config(root, kinds=cli._kinds(reg))


def _producer(m, state: dict):
    return m.producer(state["producer"])


def _load_state(root: Path, experiment_id: str) -> dict:
    from . import runformat
    if not runformat.NAME.match(experiment_id):
        raise ExpError(f"'{experiment_id}' is not an experiment id", code="invalid-experiment")
    state = sweep.read_state(root, experiment_id)
    if state is None:
        if exp_mod.experiment_path(root, experiment_id).is_file():
            raise ExpError(f"experiment '{experiment_id}' has not been run: run `acadus-exp experiment run {experiment_id}` first", code="experiment-not-run")
        known = ", ".join(exp_mod.list_experiment_ids(root)) or "none"
        raise ExpError(f"no experiment '{experiment_id}' (experiments: {known})", code="experiment-not-found")
    return state


def _result_status(state: dict, view: dict) -> dict:
    c = view["counts"]
    bad = c["failed"] + c["cancelled"] + c["lost"]
    stopped = view["stopped"]
    if view["state"] == "complete":
        return {"status": "success"}
    if view["state"] == "running":
        return {"status": "success"}
    if bad == 0 and stopped in (None, "budget-runs"):
        return {"status": "success"}
    parts = [f"{c[k]} {k}" for k in ("failed", "cancelled", "lost", "pending") if c[k]]
    reason = f"{c['finished']} of {c['planned']} runs finished ({', '.join(parts)})"
    if stopped:
        reason += f"; stopped: {stopped}"
    return {"status": "failure", "reason": reason}


# run -----------------------------------------------------------------------------------------

def _dry_run(root: Path, plan: sweep.Plan, items: list[dict]) -> dict:
    budget = plan.experiment.budget.max_runs
    started = 0
    rows = []
    for item in items:
        if item["reused"]:
            action = "skip"
        elif started < budget:
            action, started = "run", started + 1
        else:
            action = "deferred"
        rows.append({"index": item["index"], "configuration": item["configuration"], "params": item["params"], "seed": item["seed"],
                     "action": action, **({"run_id": item["run_id"]} if item["reused"] else {})})
    n = {a: sum(1 for r in rows if r["action"] == a) for a in ("run", "skip", "deferred")}
    for r in rows:
        _say(f"{r['index'] + 1:>4}  {r['action']:<8} {r['configuration']}  seed {r['seed']}")
    _say(f"{len(rows)} planned runs in {len(plan.configs)} configurations: {n['run']} to run, {n['skip']} already finished, {n['deferred']} beyond the budget")
    return {"status": "success", "dry_run": True, "experiment_id": plan.experiment.id, "producer": plan.producer.id, "target": plan.target.name,
            "concurrency": plan.experiment.concurrency, "parallel": plan.parallel, "commit": plan.git.commit,
            "configurations": [{"index": c.index, "key": c.key, "params": dict(c.params)} for c in plan.configs],
            "runs": rows, "to_run": n["run"], "skipped": n["skip"], "deferred": n["deferred"], "warnings": plan.warnings}


def cmd_run(args) -> dict:
    from . import cli
    root, reg, m = _context(args)
    _need_manifest(m)
    cfg = _config(root, reg)
    plan = sweep.prepare(root, args.experiment, manifest=m, cfg=cfg, target_name=args.target)
    if args.dry_run:
        previous = sweep.read_state(root, args.experiment)
        return _dry_run(root, plan, sweep.build_items(root, plan, previous, args.rerun))
    if args.detach:
        pid = sweep.driver_pid(root, args.experiment)
        if pid is not None:
            raise ExpError(f"experiment '{args.experiment}' is already running (process {pid})", code="experiment-busy", pid=pid)
        extra = (["--target", args.target] if args.target else []) + (["--rerun"] if args.rerun else [])
        pid = sweep.spawn_driver(root, args.experiment, extra)
        state = sweep.read_state(root, args.experiment) or {}
        _say(f"experiment {args.experiment} started in the background (process {pid}); follow it with `experiment status {args.experiment}`")
        out = sweep.view(root, state, pid) if state else {"experiment_id": args.experiment}
        return {"status": "success", "detached": True, "pid": pid, **out, "warnings": plan.warnings}
    sweep.take_driver(root, args.experiment)
    try:
        previous = sweep.read_state(root, args.experiment)
        items = sweep.build_items(root, plan, previous, args.rerun)
        state = sweep.new_state(plan, items, rerun=args.rerun)
        reused = sum(1 for i in items if i["reused"])
        _say(f"experiment {args.experiment}: {len(items)} planned runs in {len(plan.configs)} configurations on target {plan.target.name}"
             + (f"; {reused} already finished at this commit" if reused else ""))
        with cli._stop_signals():
            warnings = sweep.execute(root, plan, state, reg, m, cfg, progress=_say)
    finally:
        sweep.drop_driver(root, args.experiment)
    for w in warnings:
        _say(f"warning: {w}")
    view = sweep.view(root, state, None)
    out = {**_result_status(state, view), **view, "warnings": warnings}
    c = view["counts"]
    _say(f"experiment {args.experiment}: {c['finished']} finished, {c['failed']} failed, {c['cancelled']} cancelled, {c['pending']} pending")
    return out


# status, cancel, list ------------------------------------------------------------------------

def cmd_status(args) -> dict:
    root, reg, m = _context(args)
    from . import runformat
    if not runformat.NAME.match(args.experiment):
        raise ExpError(f"'{args.experiment}' is not an experiment id", code="invalid-experiment")
    state = sweep.read_state(root, args.experiment)
    if state is None:
        loaded = exp_mod.load_experiment(root, args.experiment, m)
        if not loaded.exists:
            known = ", ".join(exp_mod.list_experiment_ids(root)) or "none"
            raise ExpError(f"no experiment '{args.experiment}' (experiments: {known})", code="experiment-not-found")
        planned = None
        if loaded.usable:
            producer = m.producer(loaded.experiment.producer)
            planned = len(exp_mod.planned_runs(loaded.experiment, exp_mod.expand(loaded.experiment, producer)))
        _say(f"experiment {args.experiment}: not started")
        return {"status": "success", "experiment_id": args.experiment, "state": "not-started", "planned": planned,
                "problems": [p.to_dict() for p in loaded.problems]}
    warnings: list[str] = []
    pid = sweep.observe(root, reg, state, _producer(m, state), warnings)
    view = sweep.view(root, state, pid)
    c = view["counts"]
    _say(f"experiment {args.experiment}: {view['state']}; {c['finished']} finished, {c['running'] + c['queued']} running, "
         f"{c['pending']} pending, {c['failed']} failed, {c['cancelled']} cancelled of {c['planned']}")
    return {"status": "success", **view, "warnings": warnings}


def cmd_cancel(args) -> dict:
    root, reg, m = _context(args)
    state = _load_state(root, args.experiment)
    state, warnings, busy = sweep.cancel_experiment(root, args.experiment, reg, _producer(m, state))
    view = sweep.view(root, state, sweep.driver_pid(root, args.experiment))
    _say(f"experiment {args.experiment}: " + ("cancelled" if busy else "nothing in progress or pending"))
    return {"status": "success" if busy else "no-op", "cancelled": busy, **view, "warnings": warnings}


def cmd_list(args) -> dict:
    root, reg, m = _context(args)
    out = []
    for exp_id in exp_mod.list_experiment_ids(root):
        loaded = exp_mod.load_experiment(root, exp_id, m if m.exists else None)
        item: dict = {"id": exp_id, "path": loaded.path, "valid": loaded.usable, "problems": [p.to_dict() for p in loaded.problems]}
        if loaded.experiment is not None:
            exp = loaded.experiment
            item.update(producer=exp.producer, target=exp.target, concurrency=exp.concurrency, budget=exp.budget.to_dict(),
                        tests=[t.to_dict() for t in exp.tests], description=exp.description)
            producer = m.producer(exp.producer)
            if producer is not None and loaded.usable:
                item["planned"] = len(exp_mod.planned_runs(exp, exp_mod.expand(exp, producer)))
        state = sweep.read_state(root, exp_id)
        if state is not None:
            pid = sweep.observe(root, reg, state, _producer(m, state), [])
            view = sweep.view(root, state, pid)
            item.update(state=view["state"], counts=view["counts"], stopped=view["stopped"])
        else:
            item["state"] = "not-started"
        out.append(item)
        _say(f"{exp_id:<24} {item['state']:<12} {item.get('planned', '?')} runs" + ("" if loaded.usable else "  invalid"))
    if not out:
        _say("no experiments in .acadus/experiments/")
    return {"status": "success", "experiments": out}


# compare, aggregate, export ------------------------------------------------------------------

def _observed(args):
    root, reg, m = _context(args)
    state = _load_state(root, args.experiment)
    producer = _producer(m, state)
    if producer is None:
        raise ExpError(f"producer '{state['producer']}' of experiment '{args.experiment}' is not in the manifest", code="unknown-producer")
    warnings: list[str] = []
    pid = sweep.observe(root, reg, state, producer, warnings)
    return root, state, producer, warnings, pid


def cmd_compare(args) -> dict:
    root, state, producer, warnings, _ = _observed(args)
    metrics = aggregate.metric_ids(producer, getattr(args, "metric", None))
    result = aggregate.compare(state, metrics)
    text = aggregate.table(result)
    if getattr(args, "format", "json") == "table":
        _say(text)
    return {"status": "success", **result, "warnings": warnings, **({"table": text} if getattr(args, "format", "json") == "table" else {})}


def cmd_aggregate(args) -> dict:
    root, state, producer, warnings, _ = _observed(args)
    metrics = aggregate.metric_ids(producer, getattr(args, "metric", None))
    res = aggregate.write_aggregate(root, state, producer, metrics)
    _say(f"wrote {res['path']} ({'kept record' if res['reused'] else 'record'} {res['run_id']})")
    return {"status": "success", "experiment_id": state["experiment_id"], "aggregate": str(res["path"]), "record": str(res["record"]),
            "run_id": res["run_id"], "producer_id": aggregate.aggregate_producer_id(state["experiment_id"]), "reused": res["reused"],
            "runs": len(res["run_ids"]), "configurations": len(res["document"]["configurations"]), "warnings": warnings}


def cmd_export(args) -> dict:
    root, state, producer, warnings, _ = _observed(args)
    metrics = aggregate.metric_ids(producer, None)
    agg = None
    if any(i["state"] == "finished" for i in state["items"]):
        agg = aggregate.write_aggregate(root, state, producer, metrics)
    out_dir = Path(args.out).resolve() if getattr(args, "out", None) else None
    res = bundle.export_bundle(root, state, aggregate=agg, out_dir=out_dir, run_format=getattr(args, "run_format", "acadus-run/2"),
                               outcome=getattr(args, "outcome", None), statement=getattr(args, "statement", None),
                               allow_incomplete=bool(getattr(args, "allow_incomplete", False)),
                               kb_experiment=not getattr(args, "omit_experiment", False))
    _say(f"wrote {res['runs']} run exports and {res['bundle']}")
    _say("record one result citing every run with:")
    _say(res["command"])
    for w in res["warnings"]:
        _say(f"warning: {w}")
    return {"status": "success", **res, "warnings": warnings + res["warnings"]}


# Parsers -------------------------------------------------------------------------------------

def add_parsers(sub, common) -> None:
    ex = sub.add_parser("experiment", help="run a sweep of a producer over parameters and seeds, and compare, aggregate, and export it")
    esub = ex.add_subparsers(dest="experiment_command", required=True)

    r = esub.add_parser("run", parents=[common], help="expand .acadus/experiments/ID.yaml into runs and run them")
    r.add_argument("experiment", help="the experiment's id (its file name without .yaml)")
    r.add_argument("--target", help="the target (default: the experiment's, then the producer's, then the configured default)")
    r.add_argument("--dry-run", action="store_true", help="print the planned runs and what would run, skip, or wait for the budget; start nothing")
    r.add_argument("--detach", action="store_true", help="run the sweep in a background process and return once it has started")
    r.add_argument("--rerun", action="store_true", help="run every planned run again, also those finished at this commit")
    r.set_defaults(func=cmd_run)

    s = esub.add_parser("status", parents=[common], help="the state of an experiment and of each planned run")
    s.add_argument("experiment")
    s.set_defaults(func=cmd_status)

    c = esub.add_parser("cancel", parents=[common], help="start no more runs and cancel those in progress")
    c.add_argument("experiment")
    c.set_defaults(func=cmd_cancel)

    ls = esub.add_parser("list", parents=[common], help="the experiment files, their problems, and their state")
    ls.set_defaults(func=cmd_list)

    cp = esub.add_parser("compare", parents=[common], help="mean, standard deviation, min, max, and counts per configuration")
    cp.add_argument("experiment")
    cp.add_argument("--metric", action="append", metavar="ARTIFACT", help="a value artifact of the producer (repeatable; default: all)")
    cp.add_argument("--format", choices=["json", "table"], default="json", help="table also prints a text table (not with -q)")
    cp.set_defaults(func=cmd_compare)

    ag = esub.add_parser("aggregate", parents=[common], help="write .acadus/experiments/ID/aggregate.json and record it")
    ag.add_argument("experiment")
    ag.add_argument("--metric", action="append", metavar="ARTIFACT", help="a value artifact of the producer (repeatable; default: all)")
    ag.set_defaults(func=cmd_aggregate)

    xp = esub.add_parser("export", parents=[common], help="write one run export per finished run and the acadus-kb command that records them as one result")
    xp.add_argument("experiment")
    xp.add_argument("--outcome", choices=list(bundle.OUTCOMES), help="the result's outcome, to fill into the printed command")
    xp.add_argument("--statement", help="the result's statement, to fill into the printed command")
    xp.add_argument("--out", metavar="DIR", help="the folder for the bundle (default: .acadus/exports/ID/)")
    xp.add_argument("--run-format", choices=list(bundle.RUN_FORMATS), default="acadus-run/2",
                    help="the format name in each export (default acadus-run/2; acadus-run/1 for older acadus-kb builds)")
    xp.add_argument("--omit-experiment", action="store_true",
                    help="leave --experiment out of the printed command, for an acadus-kb build that does not read the bundle manifest")
    xp.add_argument("--allow-incomplete", action="store_true", help="export the finished runs although some planned runs did not finish")
    xp.set_defaults(func=cmd_export)

