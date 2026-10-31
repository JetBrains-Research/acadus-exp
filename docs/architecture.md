# Architecture

acadus-exp runs a project's producers and records every run in one format. This
page describes the design. Each part is marked **built** or **planned**; the
plan is in the Acadus plugin repository's
`docs/implementation-experimentation-plan.md`.

## Targets

A target is a combination of three independent choices, plus settings. They
nest: the scheduler starts the environment, which runs the producer.

| Layer | Options | Entry point group | Status |
|---|---|---|---|
| Runner | `python`, `command` | `acadus_exp.runners` | built |
| Host | `local`, `ssh` | `acadus_exp.hosts` | built |
| Scheduler | `direct`, `slurm` | `acadus_exp.schedulers` | both built |
| Environment | `bare`, `venv`, `uv`, `conda`, `modules`, `docker`, `podman`, `apptainer` | `acadus_exp.environments` | all built |
| Tracker | MLflow, W&B (optional) | `acadus_exp.trackers` | `mlflow` built; W&B planned |

- A **runner** turns a producer into a command.
- A **host** is where commands run and files go: `run`, `put`, `get`, `exists`.
  `ssh` uses a host alias from `~/.ssh/config`, OpenSSH with one shared control connection, and `rsync`; see [Remote hosts](remote.md).
- A **scheduler** starts a job and tracks it on one set of job states: `submit`,
  `status`, `cancel`, `logs`. `direct` starts a detached process; `slurm` writes
  an `sbatch` script.
- An **environment** wraps the command and reports its identity (image digest,
  lockfile hash, interpreter version).
- A **tracker** mirrors parameters and metrics to an experiment tracker. `mlflow` is built, see [Trackers](trackers.md).

The five interfaces are typing Protocols in `acadus_exp.interfaces`, each with an
`api_version` (currently 1) and docstrings that fix argument and return types, error
behaviour, cancellation, and idempotency. `acadus_exp.registry` finds the built-in
implementations and the entry points of the five groups, and loads one only when its
`api_version` matches and it has the interface's operations. An implementation that fails to
import, declares another version, or lacks an operation is recorded with its reason and left
out, and `doctor` reports it. The built-in implementations are registered in `pyproject.toml`
and listed in the registry itself, so they load from a source checkout too. Nothing needs root on a host,
and acadus-exp is never installed on one.

Targets are configured in layers, later ones overriding earlier ones key by
key: `~/.config/acadus/compute.yaml`, `.acadus/compute.yaml` (in git), and
`.acadus/compute.local.yaml` (git-ignored). **Built:** the layers, the merge, the target
model, its static validation ([Compute configuration](configuration.md)), and `targets check` against this
machine and against an ssh host.

The manifest has two versions. **Built:** the reader for both, parameter resolution, and
`manifest migrate` ([The manifest](manifest.md)). The plugin reads version 1 only.

## The run record

Every run, local or remote, ends as a JSON file in `.acadus/runs/` that the
Acadus plugin and acadus-kb read.

- **Built:** run record v2 and the `acadus-run/2` export, specified in
  [Run format](run-format.md), with JSON Schemas, a reference implementation
  (`acadus_exp.runformat`, `acadus_exp.fingerprint`), the stdlib-only host
  helper, and shared fixtures. Version 1 records keep loading. acadus-exp owns
  the format, and the plugin conforms to it through the fixtures.
- **Built:** the record the artifact helper writes (`producer_id`, `script`,
  `inputs`, `artifacts`, `exit_code`, `env_signature`, `timestamp`; see
  [Artifacts](artifacts.md)), a version 1 record, and the merge of those
  records into the manifest.
- **Built:** the commands that write version 2 records on a local or ssh target: `run`, `status`,
  `logs`, `cancel`, `runs`, described in [Running a producer](running.md). A run
  starts the host helper detached through the `direct` scheduler, and the record
  is finalized from the helper's `status.json`. On an ssh host the code is shipped first (`code: sync`, `clone`, or
`shared`), the artifacts come back after the job, and their hashes are checked against the helper's
([Remote hosts](remote.md)). The `slurm` scheduler writes an `sbatch` script that runs the same helper, maps `squeue` and `sacct` states onto the run states, records the final Slurm state, and starts an experiment's runs as one job array. The `apptainer` and `modules` environments run on a cluster login node's tools.

## Interfaces

| Part | Status |
|---|---|
| Command line: `doctor`, `emit-manifest`, `export`, `manifest check`, `manifest migrate`, `targets list`, `targets show`, `targets check`, `run`, `status`, `logs`, `cancel`, `runs` (with `--active`), `serve mcp`, `agent install`, `track push`, `track status`, `track import` | built |
| Artifact helper `acadus_exp.artifact`, and the `acadus` import shim | built |
| Host helper `acadus_exp/helper/acadus_helper.py` (Python 3.8 or later, standard library only) | built |
| Experiments: sweeps over parameters and seeds on one target, concurrency and budget, aggregation, export to acadus-kb ([Experiments](experiments.md)) | built, with job arrays on Slurm |
| MCP server `acadus-exp serve mcp` and `agent install` | built |
| Tracker adapter MLflow ([Trackers](trackers.md)) | built |
| Tracker adapter Weights & Biases | planned |

## Status against the plan, Phases 0 to 3

Everything in the acadus-exp parts of Phases 0 to 3 is built, with these exceptions.

| Planned | State |
|---|---|
| Tracker adapter for Weights & Biases (Phase 3) | Not built. The MLflow adapter ships as the extra `mlflow`; a W&B adapter would register under `acadus_exp.trackers` the same way |
| Plugin work of each phase (runner setting, Runs tab, target picker, Experiments view) | Not part of this repository |
| acadus-kb accepting `acadus-run/2` (Phase 0) | Not part of this repository; the export is tested against a scratch acadus-kb when one is installed |
| "Done when" checks on a GPU machine and a cluster (Phase 2, Phase 3) | Run on the owner's testbed, a single-node Slurm machine with a GPU, and not on a multi-node cluster. The Phase 3 sweep (3 configurations with 5 seeds, one idea version, one Slurm job array with a `uv` environment, compared, mirrored to MLflow, and recorded as one result citing 15 runs in a scratch acadus-kb) ran on that testbed; see the [support matrix](support.md#phase-3-acceptance-sweep) |
| Phase 1's Regenerate on a `uv` target and a Docker target | Plugin work; the `uv` and `docker` targets themselves are tested here |

## Layout of the code

| Module | What it holds |
|---|---|
| `acadus_exp.cli` | The argparse command line and its JSON output |
| `acadus_exp.project` | Finding the folder that holds `.acadus/` |
| `acadus_exp.artifact` | `run_context`, `figure`, `value`, and the run record writer |
| `acadus_exp.manifest_emit` | The merge of run records into the manifest |
| `acadus_exp.runformat` | Run record v2: reading, writing, lifecycle, the `acadus-run/2` export |
| `acadus_exp.fingerprint` | The inputs hash, output hashes, canonical JSON, environment identity, the patch hash |
| `acadus_exp.schema` | The JSON Schemas of the record, the export, the experiment, the implementation record, and the bundle manifest |
| `acadus_exp.implementations` | The reader of implementation records and the match from a run to the implementation behind its producer |
| `acadus_exp.helper` | The host helper, one file for a remote host |
| `acadus_exp.manifest` | The manifest reader for versions 1 and 2, migration, and parameter resolution |
| `acadus_exp.compute` | The configuration layers, the merge, the target model, and its validation |
| `acadus_exp.interfaces` | The Runner, Host, Scheduler, Environment, and Tracker protocols and their value types |
| `acadus_exp.registry` | Discovery of built-in and entry point implementations |
| `acadus_exp.runners` | The `python` and `command` runners |
| `acadus_exp.tracking`, `acadus_exp.trackers` | The mirror to trackers (notes, `track` commands) and the adapters, `mlflow` among them |
| `acadus_exp.runs` | The run pipeline: start, track, finalize, cancel, logs |
| `acadus_exp.runstore` | Records, job files, and producer locks under `.acadus/` |
| `acadus_exp.experiment` | The experiment file: reading, problems, expansion into configurations and planned runs |
| `acadus_exp.sweep` | The driver of an experiment: plan, state file, concurrency, budget, status, cancel, detach |
| `acadus_exp.aggregate` | `compare` statistics and the aggregate artifact with its run record |
| `acadus_exp.bundle` | The export bundle and the `acadus-kb` command |
| `acadus_exp.experiment_cmds` | The `experiment` commands, shared by the command line and the MCP server |
| `acadus_exp.codeship` | Shipping a run's code to a host: the tree at the commit, the dirty patch, data links, the sync lock, `clone` |
| `acadus_exp.checks` | `targets check` |
| `acadus_exp.hosts`, `schedulers`, `environments` | `local`, `ssh`; `direct`, `slurm`; `bare`, `venv`, `uv`, `conda`, `modules`, `docker`, `podman`, `apptainer` |
| `acadus_exp.mcp_server`, `acadus_exp.agents` | The MCP tools and server; registering the server with Claude Code and Codex |
| `acadus_exp.errors` | `ExpError`, the failure of the command line |
| `acadus_exp.problems` | The located problem record shared by the checks |
| `acadus` | The deprecated import shim |
