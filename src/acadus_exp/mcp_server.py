"""`acadus-exp serve mcp`: the run commands for any MCP client, over stdio.

Every tool calls the command of the same name in `cli.py` and returns the JSON that command prints
as its last line, so an agent and a person see the same answers. The project is fixed when the server
starts. A tool never prints: stdout carries the protocol, so the commands run with `cli.QUIET` set.
A run started here is always detached; the agent follows it with `status` and `logs`.

The tools live in a small registry (`REGISTRY`) with a `writes` flag. `run`, `cancel`, `export`, and the
experiment tools `experiment_run`, `experiment_cancel`, and `experiment_export` change state; those
that start or stop work on a machine tell the agent to confirm with the person first. Annotations are real objects (no `from __future__ import annotations`)
because the MCP framework reads them at registration.
"""
import inspect
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Annotated, Any, Callable

from pydantic import Field

from . import __version__, cli
from .errors import ExpError

INSTRUCTIONS = """\
acadus-exp: runs a research project's experiments and records every run as provenance.

A project has a manifest (`.acadus/manifest.yaml`) that declares producers, each a script or command
with parameters and the artifacts it writes, and a compute configuration (`.acadus/compute.yaml`)
that names targets: where a producer runs (this machine or an ssh host), how it starts (direct or slurm), and
inside what (bare, venv, uv, conda, modules, docker, podman, apptainer). The project is fixed when this server starts.

Start with `doctor` and `manifest_check`, then `targets_list` and `targets_check` before a first run
on a target. `run` starts a producer and returns its run id at once; the run goes on without this
server. Follow it with `status` (every run in progress, or one run) and `logs` (read in pages with
`offset` and `limit`; pass the returned `next_offset` for the next page). `runs` lists the records,
newest first, and `export` writes the acadus-run/2 export of a finished run into `.acadus/exports/`.

An experiment is a sweep of one producer over parameters and seeds, declared in
`.acadus/experiments/<id>.yaml`. `experiment_list` shows them, `experiment_run` (with `dry_run` first) starts one
in the background, `experiment_status` and `experiment_compare` follow and compare it, and `experiment_export`
writes the run exports and returns the acadus-kb command that records one result citing every run.

`run`, `cancel`, `experiment_run`, and `experiment_cancel` start and stop work on a machine.
Confirm with the person before calling any of them, and name the producer or experiment, the target, and the
parameters. Every result has a `status`: `success`, `failure` with a `reason`, or `no-op`. A failed tool call returns that JSON; it does not raise."""

MAX_LOG_LIMIT = 200_000


@dataclass(frozen=True)
class Ctx:
    root: Path


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    handler: Callable
    writes: bool = False

    def params(self) -> list[inspect.Parameter]:
        """The handler's parameters after `ctx`."""
        return list(inspect.signature(self.handler).parameters.values())[1:]


REGISTRY: dict[str, Tool] = {}


def tool(description: str, writes: bool = False):
    def register(fn):
        REGISTRY[fn.__name__] = Tool(fn.__name__, description, fn, writes)
        return fn
    return register


def call_cli(ctx: Ctx, fn: Callable, **fields: Any) -> dict:
    """Runs a `cmd_*` function of the command line for the fixed project and returns its JSON."""
    cli.QUIET = True
    args = SimpleNamespace(project=str(ctx.root), quiet=True, **fields)
    try:
        result = fn(args)
    except ExpError as e:
        return {"status": "failure", "reason": str(e), **e.extra}
    return result if isinstance(result, dict) else {"status": "success"}


RunArg = Annotated[str, Field(description="A run id, as `run`, `status`, or `runs` returned it.")]


@tool("Report the Python and acadus-exp versions, the project, the tools on PATH (ssh, rsync, git, docker, podman, "
      "apptainer, sbatch), the registered runners, hosts, schedulers, and environments, and the configuration problems.")
def doctor(ctx) -> dict:
    return call_cli(ctx, cli.cmd_doctor)


@tool("Check `.acadus/manifest.yaml`: the producers it declares and its problems, each with a severity and a message.")
def manifest_check(ctx) -> dict:
    return call_cli(ctx, cli.cmd_manifest_check)


@tool("List the compute targets merged from the configuration layers, with the layer of each key and each target's problems.")
def targets_list(ctx) -> dict:
    return call_cli(ctx, cli.cmd_targets_list)


@tool("Check a target against this machine: the host, scheduler, and environment kinds, the working directory, git, "
      "and what the environment needs (an interpreter, uv and its lock, a conda environment, a container tool, its "
      "daemon, the image, GPU support). Starts nothing, but may contact a registry to look for an image.")
def targets_check(ctx, name: Annotated[str | None, Field(description="The target's name. Default: the configured default.")] = None) -> dict:
    return call_cli(ctx, cli.cmd_targets_check, name=name)


@tool("Start a producer on a target and return its run id at once; the run goes on without this server (follow it with "
      "`status` and `logs`). This starts work on a machine, so confirm with the person first: name the producer, the "
      "target, and the parameters. Runs of one producer take turns; a busy producer is a failure.", writes=True)
def run(ctx, producer: Annotated[str, Field(description="The producer's id in the manifest.")],
        target: Annotated[str | None, Field(description="The target. Default: the producer's target, then the configured default, then local.")] = None,
        params: Annotated[dict[str, str | int | float | bool] | None, Field(description="Values for the producer's declared parameters, by name.")] = None,
        seed: Annotated[int | None, Field(description="The random seed, recorded and passed as ACADUS_SEED.")] = None,
        timeout: Annotated[float | None, Field(description="Stop the command after this many seconds and record the run as failed.")] = None) -> dict:
    items = [f"{k}={str(v).lower() if isinstance(v, bool) else v}" for k, v in (params or {}).items()]
    return call_cli(ctx, cli.cmd_run, producer=producer, target=target, param=items, seed=seed, timeout=timeout,
                    wait=False, detach=True, no_wait_lock=True)


@tool("The state of one run, or of every run in progress when `run` is left out. Finalizes a run whose job has ended.")
def status(ctx, run: Annotated[str | None, Field(description="A run id. Default: every run in progress.")] = None) -> dict:
    return call_cli(ctx, cli.cmd_status, run=run)


@tool("Read a run's stdout or stderr in pages. Returns `text` and `next_offset`; pass `next_offset` as `offset` to read on. "
      "An empty `text` with the run still active means nothing new yet.")
def logs(ctx, run: RunArg,
         stream: Annotated[str, Field(description="`stdout` or `stderr`.")] = "stdout",
         offset: Annotated[int, Field(ge=0, description="The byte to start at.")] = 0,
         limit: Annotated[int, Field(ge=1, le=MAX_LOG_LIMIT, description="At most this many bytes.")] = 20_000) -> dict:
    if stream not in ("stdout", "stderr"):
        return {"status": "failure", "reason": "stream must be stdout or stderr"}
    return call_cli(ctx, cli.cmd_logs, run=run, stderr=stream == "stderr", follow=False, offset=offset, limit=limit)


@tool("Ask a run in progress to stop and wait for it to end (SIGTERM, then SIGKILL after a grace period; a container is "
      "removed). This stops work on a machine, so confirm with the person first. Cancelling a run that has ended does nothing.",
      writes=True)
def cancel(ctx, run: RunArg) -> dict:
    return call_cli(ctx, cli.cmd_cancel, run=run)


@tool("List run records in `.acadus/runs/`, newest first, with state, exit code, hashes, and target.")
def runs(ctx, producer: Annotated[str | None, Field(description="Only this producer's runs.")] = None,
         state: Annotated[str | None, Field(description="Only runs in this state: queued, running, finished, failed, cancelled, or lost.")] = None,
         limit: Annotated[int, Field(ge=0, description="At most this many runs; 0 for all.")] = 50,
         active: Annotated[bool, Field(description="Only runs in progress (queued or running).")] = False) -> dict:
    return call_cli(ctx, cli.cmd_runs, producer=producer, state=state, limit=limit, active=active)


@tool("Write the acadus-run/2 export of a finished run into `.acadus/exports/` and return its path.", writes=True)
def export(ctx, run: RunArg) -> dict:
    return call_cli(ctx, cli.cmd_export, run=run)


ExperimentArg = Annotated[str, Field(description="An experiment id: the name of its file in `.acadus/experiments/` without `.yaml`.")]


@tool("List the experiment files in `.acadus/experiments/` with their producer, planned runs, problems, and state.")
def experiment_list(ctx) -> dict:
    return call_cli(ctx, cli.cmd_experiment_list)


@tool("Expand an experiment (a sweep of one producer over parameters and seeds) into runs and start it in a background "
      "process; returns at once, and the sweep goes on without this server (follow it with `experiment_status`). Runs already "
      "finished at this commit are skipped unless `rerun`. With `dry_run` it only lists what would run. This starts many "
      "runs on a machine, so confirm with the person first: name the experiment, the target, and how many runs it plans "
      "(a dry run tells).", writes=True)
def experiment_run(ctx, experiment: ExperimentArg,
                   target: Annotated[str | None, Field(description="The target. Default: the experiment's, then the producer's, then the configured default.")] = None,
                   dry_run: Annotated[bool, Field(description="List the planned runs and start nothing.")] = False,
                   rerun: Annotated[bool, Field(description="Run every planned run again, also those finished at this commit.")] = False) -> dict:
    return call_cli(ctx, cli.cmd_experiment_run, experiment=experiment, target=target, dry_run=dry_run, rerun=rerun, detach=True)


@tool("The state of an experiment: counts of planned, pending, running, finished, failed, and cancelled runs, whether its "
      "driver is alive, why it stopped, and each planned run with its run id. Finalizes runs whose job ended.")
def experiment_status(ctx, experiment: ExperimentArg) -> dict:
    return call_cli(ctx, cli.cmd_experiment_status, experiment=experiment)


@tool("Start no more runs of an experiment and cancel those in progress. This stops work on a machine, so confirm with the "
      "person first.", writes=True)
def experiment_cancel(ctx, experiment: ExperimentArg) -> dict:
    return call_cli(ctx, cli.cmd_experiment_cancel, experiment=experiment)


@tool("Compare the configurations of an experiment: per configuration and value artifact the mean, sample standard deviation "
      "(null for one run), min, max, and count of finished runs, and the counts of failed and cancelled runs.")
def experiment_compare(ctx, experiment: ExperimentArg,
                       metrics: Annotated[list[str] | None, Field(description="Value artifact ids of the producer. Default: all.")] = None) -> dict:
    return call_cli(ctx, cli.cmd_experiment_compare, experiment=experiment, metric=metrics, format="json")


@tool("Write `.acadus/experiments/<id>/aggregate.json` (and its run record) and one acadus-run export per finished run into "
      "`.acadus/exports/<id>/`, with a bundle manifest, and return the exact `acadus-kb ideation result add` command that "
      "records one result citing every run. The person writes the outcome and statement, so pass them only when they gave them.",
      writes=True)
def experiment_export(ctx, experiment: ExperimentArg,
                      outcome: Annotated[str | None, Field(description="supports, contradicts, mixed, or inconclusive, as the person judged.")] = None,
                      statement: Annotated[str | None, Field(description="What the result shows, in the person's words.")] = None,
                      allow_incomplete: Annotated[bool, Field(description="Export the finished runs although some planned runs did not finish.")] = False) -> dict:
    return call_cli(ctx, cli.cmd_experiment_export, experiment=experiment, outcome=outcome, statement=statement, out=None,
                    run_format="acadus-run/2", allow_incomplete=allow_incomplete)


def _load_server_class():
    try:
        from mcp.server.mcpserver import MCPServer
        return MCPServer, True
    except ImportError:
        from mcp.server.fastmcp import FastMCP
        return FastMCP, False


def _wrap(t: Tool, ctx: Ctx):
    """The MCP function for a registry tool: the handler's signature without `ctx`, so the framework derives the input schema."""
    def fn(**kwargs):
        return t.handler(ctx, **kwargs)

    sig = inspect.signature(t.handler)
    params = t.params()
    fn.__name__ = t.name
    fn.__doc__ = t.description
    fn.__signature__ = sig.replace(parameters=params)
    fn.__annotations__ = {p.name: p.annotation for p in params} | {"return": sig.return_annotation}
    return fn


def build_server(root: Path):
    from mcp.types import ToolAnnotations
    Server, v2 = _load_server_class()
    kwargs: dict[str, Any] = {"name": "acadus-exp", "instructions": INSTRUCTIONS}
    if v2:
        kwargs["version"] = __version__
    server = Server(**kwargs)
    ctx = Ctx(Path(root))
    for t in REGISTRY.values():
        server.tool(description=t.description,
                    annotations=ToolAnnotations(readOnlyHint=not t.writes, destructiveHint=t.name in ("cancel", "experiment_cancel")))(_wrap(t, ctx))
    return server


def serve(root: Path) -> None:
    cli.QUIET = True
    build_server(root).run("stdio")
