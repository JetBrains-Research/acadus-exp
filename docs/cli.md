# Commands

Every command finds its project by walking up from the current directory to
the nearest folder with an `.acadus/` folder. `--project PATH` or the
`ACADUS_PROJECT_ROOT` environment variable overrides that, and the flag wins.
Every command prints one machine-readable JSON line as the last line of its
output, so scripts and agents can drive it; `-q` (`--quiet`) prints only that line.
`--project` and `-q` work before or after the command name. `--version` prints
the installed version. The exit code is 0 when the status is `success`, `ok`, `no-op`, or `nothing-to-do`, and 1 otherwise.

A failure prints `{"status": "failure", "reason": "..."}` and, for the mistakes a person can fix, a stable `code`.
The reason says what is wrong and what to do about it. A command run outside a project, or with a `--project`
that is not a folder, fails with `code: no-project`; the reason says where it looked. An argument that argparse
rejects (an unknown command, a flag that wants a number) prints argparse's usage message and exits 2, with no JSON line.

| Command | What it does |
|---|---|
| `doctor` | Reports the Python and package versions, the project, and the tools on `PATH` |
| `emit-manifest [PROJECT_ROOT]` | Merges the run records in `.acadus/runs/` into `.acadus/manifest.yaml` |
| `export RUN` | Writes the `acadus-run/2` export of a finished run into `.acadus/exports/` |
| `manifest check` | Prints the manifest's problems as JSON |
| `manifest migrate [--dry-run]` | Rewrites a version 1 manifest as version 2 |
| `targets list` | Lists the merged targets with the layer of each key and their problems |
| `targets show [NAME]` | Prints one resolved target |
| `targets check [NAME]` | Checks a target against this machine |
| `run PRODUCER` | Runs a producer on a target and records the run |
| `status [RUN]` | The state of a run, or of every run in progress |
| `logs RUN` | Prints a run's stdout or stderr |
| `cancel RUN` | Stops a run in progress |
| `runs` | Lists the run records |
| `experiment run\|status\|cancel\|list\|compare\|aggregate\|export` | Runs and reads an experiment, a sweep of one producer over parameters and seeds ([Experiments](experiments.md)) |
| `track push\|status\|import` | Mirrors runs to an experiment tracker and lists a tracker's runs ([Trackers](trackers.md)) |
| `serve mcp` | Serves the run commands to an MCP client over stdio ([MCP server](mcp.md)) |
| `agent install\|uninstall claude\|codex` | Registers or removes the MCP server in Claude Code or Codex |

The run commands are described in [Running a producer](running.md). More commands arrive with the pieces in [Architecture](architecture.md).

## doctor

```sh
acadus-exp doctor
```

Prints one line each for the Python version and interpreter, the acadus-exp
version, the project, and each of `ssh`, `rsync`, `git`, `docker`, `podman`,
`apptainer`, and `sbatch`, with its path or `missing`. A missing tool and a
missing project do not fail the command.

The JSON line:

```json
{"status": "success", "python": "3.12.8", "interpreter": "/usr/bin/python3",
 "acadus_exp": "0.1.0", "project": "/home/me/my-project",
 "tools": {"ssh": {"found": true, "path": "/usr/bin/ssh"},
           "sbatch": {"found": false, "path": null}}}
```

`project` is null when no `.acadus/` folder is found. `tools` has one entry for
each tool named above.

The line also holds `registry` (each built-in and third-party runner, host,
scheduler, environment, and tracker with its `status`: `ok`, `incompatible`,
`broken`, or `shadowed`, and the reason), `api_version`, `manifest` (path, version, and
producer count), `config` (the three layers and whether each exists), and `problems`
with the counts `errors` and `warnings`. A broken plugin, a manifest problem, or a
configuration problem is listed there and does not fail the command.

## emit-manifest

```sh
acadus-exp emit-manifest [PROJECT_ROOT]
```

For each producer, takes the latest run record in `.acadus/runs/` (by file
name) with `exit_code` 0 and merges it into `.acadus/manifest.yaml`:

- A producer that is not in the manifest is added with its `script`, `inputs`,
  and `artifacts`, and with `tests` if the record has them.
- A producer that is in the manifest has its `script`, `inputs`, and
  `artifacts` replaced and keeps everything else (interpreter, args, env, cwd,
  tests).
- Failed runs, records that are not valid JSON objects, and records without a
  `producer_id` are skipped.

The manifest is created, with `version: 1`, if it does not exist. `PROJECT_ROOT`
defaults to `--project`, then the nearest project, then the working directory.

The JSON line has `manifest` (the path written), `producers` (their count),
`added`, and `updated` (producer ids). The command fails, and leaves the
manifest as it was, when the manifest is not valid YAML, is not a mapping, or
lists a producer without an `id`.

## export

```sh
acadus-exp export RUN
```

`RUN` is a run id: the name of a record's `.json` file in `.acadus/runs/`, or
its `run_id`. Version 1 and version 2 records both export. The command writes
`.acadus/exports/<run id>.json` in the `acadus-run/2` format
([Run format](run-format.md)) and prints
`{"status": "success", "export": PATH, "run_id": ..., "format": "acadus-run/2"}`.
The project name is the manifest's `project:`, else the project folder's name.

A run that cannot be exported is a failure with the reason and a stable `code`,
for example `{"status": "failure", "reason": "...", "code": "path-absolute"}`.
The codes are in the [Run format](run-format.md#refusals) page, plus
`run-not-found` and `invalid-name` for the argument.
## manifest check

```sh
acadus-exp manifest check
```

Reads `.acadus/manifest.yaml` (versions 1 and 2) and prints its problems. Each problem has
`severity`, `message`, `source`, and, where they apply, `scope` (the producer id) and `field`.
The JSON line has `manifest`, `version`, `producers` (the ids that loaded), `problems`,
`errors`, and `warnings`. The status is `failure`, and the exit code 1, when there is an
error; warnings alone give `success`. See [The manifest](manifest.md).

## manifest migrate

```sh
acadus-exp manifest migrate [--dry-run]
```

Changes `version: 1` to `version: 2` and leaves the rest of the file as it was. `--dry-run`
prints the diff in the JSON line (`diff`, `would_change`) and writes nothing. A manifest that
is already version 2 gives `no-op`. The write replaces the file atomically. The plugin does not
read version 2 yet.

## targets list

```sh
acadus-exp targets list
```

Merges the three layers and prints, for each target: `name`, `valid`, `default`, `summary`
(host, scheduler, and environment kinds), `layers` (the layer that set each key, for
example `{"scheduler.partition": "local"}`), and `problems`. The line also has `default`,
the three `layers` with their paths and whether they exist, `problems` that belong to no
target, and the counts `errors` and `warnings`. It works outside a project, with the user
layer only.

The list ends with the implicit target `local` (host `local`, scheduler `direct`, environment
`bare`), marked `"implicit": true`, unless the configuration defines a target named `local`,
which replaces it. `show`, `check`, and `run --target` accept the name `local` with no
configuration at all.

## targets show

```sh
acadus-exp targets show [NAME]
```

Prints the resolved target (`target`), the layer of each key (`layers`), and its warnings
(`problems`). Without `NAME` it uses `default`, and with no targets configured, the implicit
`local`. An unknown name gives `failure` with `code` `unknown-target` and the names that exist.
An invalid target gives `failure` with its problems. The resolved target holds the names of `env_vars` and never their values. See
[Compute configuration](configuration.md).

## run

```sh
acadus-exp run PRODUCER [--target NAME] [--param NAME=VALUE ...] [--seed N]
               [--wait | --detach] [--timeout SECONDS] [--no-wait-lock]
```

Runs the producer and, by default, waits for it. `--param` is repeatable and checked against the
producer's declared parameters. `--seed` is recorded, enters the inputs hash, and reaches the job as
`ACADUS_SEED`. `--timeout` stops the command after that many seconds and records the run as failed.
`--detach` returns once the job has started. See [Running a producer](running.md) for the steps, the
locks, and Ctrl-C.

The JSON line of a run holds the fields of a run summary (below), `warnings` (a list of texts), and
`detached: true` after `--detach`. `status` is `success` when the run is `finished`. For a `failed`,
`cancelled`, or `lost` run it is `failure`, with a `reason`, and the exit code is 1. `interrupted: true`
marks a run that Ctrl-C or SIGTERM cancelled.

```json
{"status": "success", "run_id": "train-2026-10-31T12-30-45-123", "producer_id": "train",
 "state": "finished", "runner": "acadus-exp", "record_version": 2, "exit_code": 0, "target": "laptop",
 "job_id": "48211", "timestamp": "2026-10-31T12:30:45.123Z", "started_at": "...", "ended_at": "...",
 "duration_ms": 8500, "params": {"lr": 0.01}, "seed": 7, "inputs_hash": "sha256:...",
 "produced_at_commit": "0123...", "stdout_file": "train-2026-10-31T12-30-45-123.out", "stderr_file": "train-2026-10-31T12-30-45-123.err",
 "timed_out": false, "cancelled": false, "outputs_hash": {"acc": "sha256:..."},
 "produced_dirty": false, "in_git": true,
 "record": "/home/me/proj/.acadus/runs/train-2026-10-31T12-30-45-123.json", "warnings": []}
```

The run summary uses the record's own field names. Fields with no value are left out (`exit_code`
while a run is in progress, `stdout_file` or `stderr_file` for an empty stream). `target` is the target's name,
`record_version` is 1 or 2 as the file said, and `record` is the path of the record.

A failure before a run exists has no run id and a stable `code`: `unknown-producer`,
`invalid-producer`, `unknown-target`, `invalid-target` (with `problems`), `invalid-params` (with
`problems`), `invalid-timeout`, `runner-error`, `cwd-missing`, `script-missing`, `interpreter-missing`,
`environment-error`, `not-available` (a scheduler or environment that is not built),
`lock-held` (with `holder`), and `submit-failed`. An ssh target adds `host-unreachable`, `auth-failed`,
`host-key`, `ssh-missing`, and `host-error` (a connection failure, with ssh's own message), `helper-python` (the
host's Python is missing or older than 3.8), `sync-failed` (the code on the host differs from the local files, or a
copy failed), `sync-lock-held` (another sync into the same work directory did not finish in 300 s), and
`clone-failed` (`code: clone` could not clone or check out). The same connection codes can come from `status`,
`logs`, `cancel`, and `runs` when the host cannot be reached; the run stays as it was and the command can be repeated.

## status

```sh
acadus-exp status [RUN]
```

With `RUN`: finalizes the run if its job has ended, then prints `{"status": "success", "active": BOOL,
...summary, "warnings": [...]}`. An unknown run is a failure with `code: run-not-found`.

Without it: looks at every run that has a job file (running, queued, or lost), finalizes those that
ended, and prints `{"status": "success", "runs": [summary, ...], "active": N, "problems": [...],
"warnings": [...]}`. A run that was finalized by this call is listed with its final state, and it is
gone from the next call. `active` counts the runs that are `queued` or `running`. A run whose host cannot
be reached is listed in `problems` and left as it was (its job keeps running).

For a run in progress, the summary has `scheduler_state` (Slurm's state word, such as `PENDING` or `RUNNING`) and
`scheduler_detail` (Slurm's reason for a pending job, such as `Priority` or `Resources`). A finished run's summary has
`scheduler_state` as the record holds it: `COMPLETED`, `TIMEOUT`, `OUT_OF_MEMORY`, `NODE_FAIL`, and so on. With `RUN`, a host that
cannot be reached is a failure with `code: host-unreachable`, `auth-failed`, or `host-key`, and a `reason` that says the job keeps running.

## logs

```sh
acadus-exp logs RUN [--stderr] [--follow] [--offset BYTES] [--limit BYTES]
```

Prints the log, then the JSON line `{"status": "success", "run_id": ..., "state": ..., "stream":
"stdout", "next_offset": N}`. With `-q` the text is not printed and the JSON line has it as `text`, so
a program can read a log in pieces with `--offset` and `--limit`. `--follow` keeps going until the
run ends (Ctrl-C stops the following and leaves the run alone), and cannot be combined with `-q` (`code: invalid-arguments`).

## cancel

```sh
acadus-exp cancel RUN
```

Prints `{"status": "success", "requested": true, "message": ..., ...summary}` after it has stopped a
run. When the run had already ended (or is lost) it prints `"status": "no-op"` and `"requested": false`
with the current state, and exits 0. A run whose job file is missing (it is still starting, or the file is gone) fails with `code: no-job`. See [Running a producer](running.md#cancelling).

## runs

```sh
acadus-exp runs [--producer ID] [--state STATE] [--active] [--limit N]
```

Finalizes the detached runs that ended, then lists the records of `.acadus/runs/` (version 1 and 2),
newest first: `{"status": "success", "runs": [summary, ...], "total": N, "skipped": N, "warnings": [...]}`.
`--active` keeps the runs that are `queued` or `running` (the runs in flight, from `.acadus/jobs/`, after finalizing those that ended). `total` counts the matches before `--limit` (default 50, `0` for all). `skipped` counts files that are not
readable records. A version 1 record has `record_version: 1` and `runner: "built-in"`.

## targets check

```sh
acadus-exp targets check [NAME]
```

Checks one target (`NAME`, else `default`, else the implicit `local` target) against this machine and
prints `{"status": "success", "target": NAME, "checks": [...], "failed": N, "warnings": N}`. The
status is `failure`, with a `reason`, and the exit code 1 when a check failed. Each check is
`{"check": NAME, "status": "ok" | "warning" | "failed", "message": TEXT}`:

| Check | What it looks at |
|---|---|
| `config` | one entry per static problem of the configuration ([Compute configuration](configuration.md#validation)); an invalid target reports these and stops |
| `host`, `scheduler`, `environment-kind` | the kind is built in this version |
| `code` | the code mode fits the host (`sync` and `clone` need a remote host) |
| `workdir`, `records` | the run directory and `.acadus/runs/` accept a new file (for an ssh host, `workdir` is created on the host and a file is written and removed there) |
| `connection`, `helper-python`, `rsync`, `git`, `clone`, `data:PATH`, `code-dir` | for an ssh host, on the host: it answers (a failure carries the code `host-unreachable`, `auth-failed`, or `host-key`); `helper_python` is Python 3.8 or later; `rsync` exists on both sides (a warning: `scp` copies instead); `git` exists (a warning, a failure with `code: clone`); with `code: clone`, the host can read `origin`; each `data` path exists (a warning); a warning that settings relative to the code directory were checked against the work directory since no earlier run exists. See [Remote hosts](remote.md#targets-check) |
| `git` | `git` is on `PATH` (a warning when not) |
| `sbatch`, `squeue`, `scancel`, `sacct`, `partition`, `time`, `gpus`, `account` | for a `slurm` scheduler: the commands are found on the host (`sacct` is a warning), the partition is in `sinfo`, `time` is within its limit, `gpus` finds a gpu gres, and `account` is one of the user's. See [Remote hosts](remote.md#targets-check) |
| `apptainer`, `cache`, `image`, `gpus`, `mounts` | for `apptainer`: the program and version, a writable cache folder, the image (digest, or file) with a trivial `apptainer exec` that shows user namespaces work, `nvidia-smi` with `nv`, and the mount sources |
| `module-system`, `module:NAME` | for `modules`: Lmod or Environment Modules is found and its init file, and each module loads. The inner environment's checks follow |
| `interpreter` | for `bare`: the interpreter runs and its version |
| `environment`, `requirements` | for `venv`: the folder, its `bin/python`, and the requirements file |
| `conda`, `environment`, `python` | for `conda`: the tool is found and runs (`conda`, `mamba`, or `micromamba`), the named environment or the prefix exists, and Python runs in it |
| `docker` or `podman`, `daemon`, `image`, `gpus`, `mounts` | for a container: the binary, the daemon (`docker info`) or a working rootless podman, the image present or known to the registry (a warning when it cannot tell, a failure with `pull: never`), GPU support when `gpus` is set (a warning, never a failure), and the mount sources (a warning) |
| `uv`, `project`, `lock` | for `uv`: `uv` runs, the project folder and `pyproject.toml` exist, `uv.lock` exists (a warning without it, a failure with `frozen: true`) |

## experiment

```sh
acadus-exp experiment run ID [--target NAME] [--dry-run] [--detach] [--rerun]
acadus-exp experiment status ID
acadus-exp experiment cancel ID
acadus-exp experiment list
acadus-exp experiment compare ID [--metric ARTIFACT]... [--format json|table]
acadus-exp experiment aggregate ID [--metric ARTIFACT]...
acadus-exp experiment export ID [--outcome OUTCOME] [--statement TEXT] [--out DIR]
                                [--run-format acadus-run/2|acadus-run/1] [--allow-incomplete] [--omit-experiment]
```

An experiment is a sweep of one producer over parameters and seeds, declared in
`.acadus/experiments/ID.yaml`. [Experiments](experiments.md) specifies the file, the order of the planned runs,
resume, the budget, concurrent runs, the aggregate, and the export. The JSON of each command:

| Command | JSON line |
|---|---|
| `run` | the fields of `status` below after the invocation ended, `warnings`, and `status` `success` when every planned run finished or the budget of runs stopped the invocation with no failure, else `failure` with a `reason`. After `--detach`: `detached: true` and `pid`, with the driver's first state. With `--dry-run`: `dry_run: true`, `configurations`, `runs` (each with `index`, `configuration`, `params`, `seed`, `action`: `run`, `skip`, or `deferred`), `to_run`, `skipped`, `deferred` |
| `status` | `experiment_id`, `producer`, `state` (`not-started`, `running`, `complete`, `incomplete`), `driver` (`alive`, `pid`), `stopped`, `target`, `commit`, `concurrency`, `budget`, `tests`, `started_at`, `ended_at`, `started_runs`, `counts` (`planned`, `pending`, `queued`, `running`, `finished`, `failed`, `cancelled`, `lost`), `runs` (a list of `index`, `configuration`, `params`, `seed`, `run_id`, `state`, `reused`, and `error` for a run that did not start; on a `slurm` target also `job_id` as `ARRAY_TASK`, `scheduler_state`, and `scheduler_detail` for a queued task), `warnings` |
| `cancel` | the fields of `status` after the stop, and `cancelled` (`status` is `no-op` when nothing was in progress or pending) |
| `list` | `experiments`: for each file `id`, `path`, `valid`, `problems`, and when readable `producer`, `target`, `concurrency`, `budget`, `tests`, `description`, `planned`, plus `state`, `counts`, and `stopped` |
| `compare` | `experiment_id`, `producer`, `commit`, `tests`, `metrics`, `configurations` (each with `index`, `id`, `key`, `params`, `runs`, `run_ids`, and `metrics` of `n`, `mean`, `std`, `min`, `max`, `run_ids`), `warnings`, and `table` with `--format table` |
| `aggregate` | `aggregate` (the path), `record` (the path of the pseudo-producer's record), `run_id`, `producer_id`, `reused`, `runs`, `configurations` |
| `export` | `bundle`, `directory`, `runs`, `excluded`, `total_bytes`, `run_format`, `aggregate`, `files`, `command`, `argv`, `warnings` |

`--detach` starts the driver as a background process. Failures have a `code`: `experiment-not-found`,
`experiment-not-run`, `invalid-experiment` (with `problems`), `concurrency-needs-isolation`,
`experiment-busy`, `experiment-incomplete`, `invalid-arguments` (an unknown `--outcome` or `--run-format`), `driver-timeout` (a detached driver did not report in time), `unknown-metric`, `nothing-to-aggregate`, `nothing-to-export`,
`too-many-runs`, `bundle-too-large`, `driver-failed`, and the codes of `run` (`unknown-target`,
`invalid-target`, and so on).

## track push

```sh
acadus-exp track push [RUN | --experiment ID | --all] [--tracker NAME] [--force]
```

Mirrors finished runs to the trackers configured under `trackers:` ([Trackers](trackers.md)). Name exactly one of a run id,
`--experiment ID`, or `--all`. A named run is always mirrored. `--experiment` and `--all` mirror the runs that never reached a tracker
or whose note holds an error; `--force` mirrors every selected run again. `--tracker NAME` limits the push to one tracker.

JSON line: `selected`, `pushed`, `failed`, `skipped`, `runs` (each with `run_id` and `trackers`, a map of tracker kind to `ok` and `external_id` or `error`),
`warnings`, and `status` `success`, or `failure` with a `reason` while a run could not be mirrored. Failures have a `code`: `no-tracker` (none is
enabled, or `--tracker` names one that is not configured), `invalid-arguments` (not exactly one selection), `run-not-found`, and
`experiment-not-found` (no finished run belongs to the experiment).

## track status

```sh
acadus-exp track status
```

Prints the configured trackers. JSON line: `trackers` (each with `kind`, `enabled`, `tracking_uri` without credentials, `experiment_name`, `artifacts`,
`available`, `version`, `problem` when the adapter cannot load, `mirrored_runs`, `runs_with_errors`, and `last_mirror` with `ok`, `run_id`, `at`, and `message`),
`problems` (those of the `trackers` block), and `retry`, the command that retries the failed runs.

## track import

```sh
acadus-exp track import --experiment NAME [--tracker NAME] [--limit N]
```

Lists the runs of a tracker's experiment, newest first, and creates no run records ([why](trackers.md#listing-runs-from-a-tracker)).
JSON line: `tracker`, `experiment`, `count`, `runs` (each with `external_id`, `name`, `state`, `start_time`, `params`, `metrics`, `tags`, `acadus_run_id`), and `note`.
A tracker that cannot be reached, a missing experiment, and a missing adapter fail with `code: tracker-failed`, and `no-tracker` when none is enabled.

## serve mcp

```sh
acadus-exp --project PATH serve mcp
```

Starts the MCP server on stdio for the project. It needs the `mcp` extra (`pip install 'acadus-exp[mcp]'`) and
a project. It prints no JSON line; stdout carries the protocol. See [MCP server](mcp.md).

## agent

```sh
acadus-exp agent install claude|codex [--scope user|project|local] [--name NAME] [--dry-run]
acadus-exp agent uninstall claude|codex [--scope ...] [--name NAME] [--dry-run]
```

`install` runs `claude mcp add` (scope `user` by default; `project` writes `.mcp.json`, `local` is private to this
directory) or `codex mcp add` (which always writes `~/.codex/config.toml`) for `python -m acadus_exp --project
ROOT serve mcp`, after removing a registration of the same name. `--dry-run` prints the commands and runs
nothing. The result is `{"status": "success" | "partial", "agent", "scope", "server", "command", "steps"}`;
`partial` means the agent's CLI is missing or failed, and `steps` holds the command to run yourself.
