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
| Runner | `python`, `command` | `acadus_exp.runners` | planned |
| Host | `local`, `ssh` | `acadus_exp.hosts` | planned |
| Scheduler | `direct`, `slurm` | `acadus_exp.schedulers` | planned |
| Environment | `bare`, `venv`, `uv`, `conda`, `modules`, `docker`, `podman`, `apptainer` | `acadus_exp.environments` | planned |
| Tracker | MLflow, W&B (optional) | `acadus_exp.trackers` | planned |

- A **runner** turns a producer into a command.
- A **host** is where commands run and files go: `run`, `put`, `get`, `exists`.
  `ssh` uses a host alias from `~/.ssh/config`, OpenSSH, and `rsync`.
- A **scheduler** starts a job and tracks it on one set of job states: `submit`,
  `status`, `cancel`, `logs`. `direct` starts a detached process; `slurm` writes
  an `sbatch` script.
- An **environment** wraps the command and reports its identity (image digest,
  lockfile hash, interpreter version).
- A **tracker** mirrors parameters and metrics to an experiment tracker.

Each group is declared as a commented placeholder in `pyproject.toml` and holds
no entry points yet. Nothing needs root on a host, and acadus-exp is never
installed on one.

Targets are configured in layers, later ones overriding earlier ones key by
key: `~/.config/acadus/compute.yaml`, `.acadus/compute.yaml` (in git), and
`.acadus/compute.local.yaml` (git-ignored). **Planned.**

## The run record

Every run, local or remote, ends as a JSON file in `.acadus/runs/` that the
Acadus plugin and acadus-kb read.

- **Built:** the record the artifact helper writes (`producer_id`, `script`,
  `inputs`, `artifacts`, `exit_code`, `env_signature`, `timestamp`; see
  [Artifacts](artifacts.md)) and the merge of those records into the manifest.
- **Planned:** run record v2, with a JSON Schema and written fingerprint rules.
  It adds the runner, the resolved target, the job id, the command, the host,
  parameters, the environment identity, output hashes, and a lifecycle state
  (`queued`, `running`, `finished`, `failed`, `cancelled`, `lost`). Version 1
  records keep loading. acadus-exp owns the format, and the plugin conforms to
  it through shared fixtures.

## Interfaces

| Part | Status |
|---|---|
| Command line: `doctor`, `emit-manifest` | built |
| Artifact helper `acadus_exp.artifact`, and the `acadus` import shim | built |
| Command line: `run`, `status`, `logs`, `cancel`, `runs`, `export`, `targets` | planned |
| Experiments: sweeps over parameters and seeds, aggregation, export | planned |
| MCP server (the `mcp` extra installs the SDK; there is no server yet) | planned |

## Layout of the code

| Module | What it holds |
|---|---|
| `acadus_exp.cli` | The argparse command line and its JSON output |
| `acadus_exp.project` | Finding the folder that holds `.acadus/` |
| `acadus_exp.artifact` | `run_context`, `figure`, `value`, and the run record writer |
| `acadus_exp.manifest_emit` | The merge of run records into the manifest |
| `acadus` | The deprecated import shim |
