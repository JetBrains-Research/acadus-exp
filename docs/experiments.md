# Experiments

An experiment is a sweep of one producer over parameters and seeds. It is a file in git,
`.acadus/experiments/<id>.yaml`, that names the producer, the idea version it tests, the parameter
sets, the seeds, a target, a concurrency, and a budget. `acadus-exp experiment run` expands the file
into runs, starts them within the limits, and records each as an ordinary run record with
`experiment_id` set. `compare` summarises the runs per configuration, `aggregate` writes the summary as
a file with provenance, and `export` prepares one result for acadus-kb that cites every run.

## The experiment file

```yaml
id: lr-depth
description: Learning rate against depth, five seeds each
producer: train
tests:
  idea: idea-trust-calibration-probe-k3x9q2
  version: 2
  kb: kb-0123456789abcdefghjkmnpqrs      # optional
params:
  grid:
    lr: [0.1, 0.01]
    depth: [2, 4]
  list:
    - {lr: 0.5, depth: 2}
seeds: {count: 5, start: 0}
target: gpu-box
concurrency: 1
budget:
  max_runs: 30
  max_hours: 12
```

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | Letters, digits, `_` and `-`, at most 100 characters. Equal to the file name without `.yaml` |
| `producer` | yes | The id of a producer in the manifest |
| `budget` | yes | `max_runs` (required): the most runs one invocation of `experiment run` starts. `max_hours` (optional): the wall-clock time one invocation may take |
| `tests` | no | The idea version the experiment tests: `idea`, `version`, and optionally `kb`, the shape of a producer's `tests` entry. A list of such entries is accepted. Each run's record gets these `tests` in place of the producer's |
| `params` | no | `grid`, `list`, or both. Without `params` the experiment runs the producer's defaults once |
| `seeds` | no | A list of integers (`[0, 1, 2]`) or `{count: N, start: S}` (`start` defaults to 0). Without `seeds` each configuration runs once with no seed |
| `target` | no | The target. `--target` overrides it, and without either the producer's target and then the configured default apply |
| `concurrency` | no | How many runs are in progress at once. Default 1. See [Concurrent runs](#concurrent-runs) |
| `description` | no | Free text |

An unknown field is a problem, with a suggestion for a near miss. The JSON Schema is
`acadus_exp/schema/experiment-1.schema.json`. It checks the shape; the names, types, and choices of
parameters are checked against the producer's declarations by `acadus-exp`.

### Problems

Reading an experiment never stops at the first problem. Each problem has a severity, a message, the file
(`source`), the experiment id (`scope`), and the dotted `field`, for example `params.grid.depth[1]` or
`budget.max_runs`:

```json
{"severity": "error", "message": "'params.grid.depth[1]': parameter 'depth': 'x' is not a valid int",
 "source": ".../lr-depth.yaml", "scope": "lr-depth", "field": "params.grid.depth[1]"}
```

`experiment list` shows the problems of every file, and `experiment run` fails with `code:
invalid-experiment` and the list in `problems`. Warnings do not block a run: a configuration that
appears twice (it runs once), and a `max_runs` below the number of planned runs (one invocation starts
that many, and running it again continues).

## Expansion and order

The parameter sets are expanded into configurations in a fixed order, so two invocations plan the same
runs in the same sequence.

1. The grid first. Its parameters are sorted by name, and the cartesian product is taken with the last
   name varying fastest and each name's values in the order the file lists them. With
   `grid: {lr: [0.1, 0.01], depth: [2, 4]}` the order is `depth=2,lr=0.1`, `depth=2,lr=0.01`,
   `depth=4,lr=0.1`, `depth=4,lr=0.01`.
2. Then the `list` entries in file order.
3. Every configuration holds all of the producer's declared parameters, with defaults filled in. A
   configuration that equals an earlier one is dropped.

The runs are the configurations times the seeds, configuration by configuration, with the seeds in the
order listed. A partial sweep therefore holds complete configurations. A configuration has a key
(`depth=2,lr=0.1`, parameters sorted by name, `default` when the producer has none), an `index`, and an
`id`, the key reduced to letters, digits, and underscores (`depth_2_lr_0_1`) so that a JSON selector can
name it. At most 1000 configurations and 10000 runs are allowed, and at most 1000 seeds.

`experiment run ID --dry-run` prints the plan: each run with its configuration, seed, and an action,
`run`, `skip` (finished at this commit), or `deferred` (beyond the budget of this invocation).

## Running

```sh
acadus-exp experiment run ID [--target NAME] [--dry-run] [--detach] [--rerun]
```

The command checks the experiment, resolves the target, and becomes the experiment's driver. It starts
the pending runs in plan order through the same pipeline as `acadus-exp run` (so each run has its own
record, run directory, logs, and fingerprint), keeps at most `concurrency` of them in progress, and
follows them until the plan is done or a limit stops it. Ctrl-C or SIGTERM cancels the runs in progress
and ends the invocation.

Each run's record has `experiment_id`, `params` (every declared parameter), `seed`, and the experiment's
`tests`. A run that cannot start (a missing script, a failed submission) is counted as failed in the
experiment and the sweep goes on, except that three starts in a row failing ends the invocation with
`stopped: start-failures`.

### State

The experiment's state is `.acadus/experiments/<id>.state.json`. It is local, and
`.acadus/experiments/.gitignore` (created on first use) keeps it, the driver's lock, the cancel marker,
and the driver's log out of git. The state holds one item per planned run (index, configuration, params,
seed, run id, state, whether it was reused, and the values of the producer's value artifacts) and the
latest invocation (process id, start and end times, runs started, why it stopped). It is the single
picture that `status`, `compare`, `aggregate`, and `export` read, from any process, so
`run --detach` followed by `status` works. The records in `.acadus/runs/` stay the source of truth for
the runs themselves.

The driver is the one writer of the state while it lives. `status` from another process reads the
records without finalizing runs, and a process that finds no live driver finalizes the runs itself and
updates the state. A driver that died leaves its runs going; the next `status` ends its invocation with
`stopped: driver-lost`.

### Resume

An experiment run again at the same commit continues where it stopped. A planned run is skipped when
an earlier run of the same experiment, producer, target, parameters, and seed finished at the commit
that is `HEAD` now. The newest such run is used. Rules:

- Failed, cancelled, and lost runs are run again.
- Uncommitted changes are not compared. A dirty tree prints a warning, and the matching uses the commit
  only. Commit before a sweep you intend to resume, or use `--rerun`.
- A new commit starts the experiment over. The old runs stay in `.acadus/runs/` and no longer count.
- `--rerun` plans every run again, also those that finished at this commit.
- Outside git, every finished run of the same parameters and seed matches.

After each invocation the state holds, for every planned run, the run that counts now: a reused run, a
new run, or none yet (`pending`).

### Budget

`budget.max_runs` bounds the runs one invocation starts. Reused runs do not count. When the bound is
reached the runs in progress finish, the invocation ends with `stopped: budget-runs`, and the rest stay
`pending` for the next invocation. This is an expected stop, so the command's `status` is `success`
when nothing failed.

`budget.max_hours` is a wall-clock limit for the invocation. When it passes, no run starts and the runs
in progress are cancelled (`stopped: budget-hours`, `status` `failure`).

### Concurrent runs

Runs of one producer take turns today: a producer's lock is held from the start of a run to its end
([Running a producer](running.md#locks)). A sweep needs overlapping runs of one producer, and outputs
at declared paths would collide if two runs worked in the same folder. The rule:

- `concurrency: 1` runs through the producer's lock like any run. It works with every target.
- `concurrency` above 1 needs a target that gives each run its own code directory, `code: sync` or
  `clone` ([Remote hosts](remote.md)). The sweep then starts its runs without the producer's lock. With
  `code: shared` the command fails before starting anything, with `code:
  concurrency-needs-isolation`, and says to use `sync` or `clone` or to set `concurrency` to 1.

An ordinary `acadus-exp run` of the producer is not blocked by a sweep with concurrency above 1, and
does not block it. Declared artifacts are placed in the project at their declared paths when a run is
finalized, so concurrent runs replace each other's files there. The driver finalizes the runs and reads
each run's value artifacts right after it ends, checking the file against the record's `outputs_hash`;
the values live in the state, so `compare` is exact. The paths in the project hold the file of the run
that was finalized last.

### Detach, status, and cancel

`--detach` checks the experiment and starts the driver as a background process (its own session, its
output in `.acadus/experiments/<id>.log`), then returns once the state names it. A second `run` of the
same experiment, detached or not, fails with `code: experiment-busy` while a driver lives.

```sh
acadus-exp experiment status ID
acadus-exp experiment cancel ID
acadus-exp experiment list
```

`status` prints the state of the experiment and of each planned run (below). `cancel` creates a marker
that the driver reads, stops starting runs, and cancels those in progress; without a live driver,
`cancel` cancels the runs itself. Cancelling an experiment with nothing in progress or pending is a
`no-op`.

The state of an experiment is `not-started`, `running` (a driver lives), `complete` (every planned run
finished), or `incomplete`.

```json
{"status": "success", "experiment_id": "lr-depth", "producer": "train", "state": "running",
 "driver": {"alive": true, "pid": 48211}, "stopped": null, "target": "gpu-box", "commit": "0123...",
 "concurrency": 1, "budget": {"max_runs": 30, "max_hours": 12.0}, "tests": [{"idea": "idea-...", "version": 2}],
 "started_at": "2026-10-31T12:00:00.000Z", "ended_at": null, "started_runs": 7,
 "counts": {"planned": 30, "pending": 22, "queued": 0, "running": 1, "finished": 7, "failed": 0, "cancelled": 0, "lost": 0},
 "runs": [{"index": 0, "configuration": "depth=2,lr=0.1", "params": {"depth": 2, "lr": 0.1}, "seed": 0,
           "run_id": "train-2026-10-31T12-00-01-123", "state": "finished", "reused": false}],
 "warnings": []}
```

`stopped` is `null`, `budget-runs`, `budget-hours`, `cancelled`, `interrupted`, `start-failures`, or
`driver-lost`. A run that did not start has `state: failed`, no `run_id`, and an `error`.

## Compare

```sh
acadus-exp experiment compare ID [--metric ARTIFACT]... [--format json|table]
```

For each configuration and each value artifact of the producer (or the `--metric` ones), the mean, the
sample standard deviation (`n - 1`, `null` for fewer than two values), the minimum, the maximum, and the
count `n` of finished runs that have a number for the artifact. A value that is not a finite number is
left out. The run counts of the configuration say how many runs finished, failed, were cancelled, were
lost, are running, or are pending. With `--format table` a text table is printed before the JSON line
(and also returned as `table`); `-q` hides the printed copy.

```json
{"status": "success", "experiment_id": "lr-depth", "producer": "train", "commit": "0123...",
 "tests": [], "metrics": ["acc"],
 "configurations": [
   {"index": 0, "id": "depth_2_lr_0_1", "key": "depth=2,lr=0.1", "params": {"depth": 2, "lr": 0.1},
    "runs": {"planned": 5, "pending": 0, "running": 0, "finished": 4, "failed": 1, "cancelled": 0, "lost": 0},
    "run_ids": ["train-..."],
    "metrics": {"acc": {"n": 4, "mean": 0.81, "std": 0.02, "min": 0.78, "max": 0.83, "run_ids": ["train-..."]}}}],
 "warnings": []}
```

## Aggregate

```sh
acadus-exp experiment aggregate ID [--metric ARTIFACT]...
```

Writes `.acadus/experiments/<id>/aggregate.json`, a plain JSON file with the numbers of `compare` and no
timestamp, so the same runs give the same bytes:

```json
{"format": "acadus-aggregate/1", "experiment_id": "lr-depth", "producer": "train", "commit": "0123...",
 "target": "gpu-box", "tests": [], "seeds": [0, 1, 2, 3, 4], "metrics": ["acc"],
 "configurations": [
   {"id": "depth_2_lr_0_1", "key": "depth=2,lr=0.1", "params": {"depth": 2, "lr": 0.1},
    "runs": {"planned": 5, "pending": 0, "running": 0, "finished": 5, "failed": 0, "cancelled": 0, "lost": 0},
    "run_ids": ["train-..."],
    "metrics": {"acc": {"n": 5, "mean": 0.81, "std": 0.02, "min": 0.78, "max": 0.84, "run_ids": ["train-..."]}}}],
 "by_id": {"depth_2_lr_0_1": {"acc": {"n": 5, "mean": 0.81, "std": 0.02, "min": 0.78, "max": 0.84, "run_ids": ["train-..."]}}}}
```

### Provenance: a record for the aggregate

The aggregate gets its own run record, so a number in a manuscript traces to the runs behind it. It is
the record of a pseudo-producer, `<experiment id>-aggregate`:

| Field | Value |
|---|---|
| `runner` | `acadus-exp` |
| `producer_id` | `<experiment id>-aggregate` |
| `state`, `exit_code` | `finished`, 0 |
| `script` | `.acadus/experiments/<id>.yaml`, the definition the aggregate comes from |
| `inputs` | the experiment file and `.acadus/runs/<run id>.json` of every finished run cited |
| `artifacts` | one value artifact `aggregate` at `.acadus/experiments/<id>/aggregate.json` |
| `inputs_hash`, `outputs_hash` | computed with the rules of [Run format](run-format.md), so a changed run record or a changed aggregate changes them |
| `experiment_id`, `tests` | those of the experiment |
| `aggregate_of` | the experiment id (an extra key that readers keep) |

When the newest aggregate record has the same inputs hash and outputs hash, it is kept and no record is
written (`reused: true` in the command's JSON). Aggregating after a rerun writes a new one.
`emit-manifest` skips these records, because the pseudo-producer has no script to run.

### Binding values from the aggregate

A manifest producer can point a value artifact at the file with a selector. The selector language is the
one of every value artifact (dotted keys and `[index]` after `$`), so a configuration is addressed by its
`id` under `by_id`, which does not move when the grid changes, or by position under `configurations`:

```yaml
producers:
  - id: lr_depth_summary
    run:
      kind: command
      argv: [acadus-exp, experiment, aggregate, lr-depth]
    artifacts:
      - id: acc_depth2_lr01
        kind: value
        path: .acadus/experiments/lr-depth/aggregate.json
        selector: $.by_id.depth_2_lr_0_1.acc.mean
        format: ".1%"
      - id: acc_depth2_lr01_std
        kind: value
        path: .acadus/experiments/lr-depth/aggregate.json
        selector: $.by_id.depth_2_lr_0_1.acc.std
        format: ".1%"
      - id: acc_first_configuration
        kind: value
        path: .acadus/experiments/lr-depth/aggregate.json
        selector: $.configurations[0].metrics.acc.mean
```

The plugin binds `acc_depth2_lr01` in the manuscript like any value. Regenerating the producer runs
`experiment aggregate`, which reads the current state. The `tests` and `run_ids` inside the file let a
reader check what the number rests on. A script, or the plugin's Experiments view, can also read the
file directly as JSON.

## Export for acadus-kb

```sh
acadus-exp experiment export ID [--outcome supports|contradicts|mixed|inconclusive] [--statement TEXT]
                                [--out DIR] [--run-format acadus-run/2|acadus-run/1] [--allow-incomplete]
```

Writes, in `.acadus/exports/<id>/` (or `--out`):

- `<run id>.json`, the export of each finished run ([Run format](run-format.md#the-export)),
- `<aggregate run id>.json`, the export of the aggregate record (listed in the bundle, not cited),
- `bundle.json`, which lists the runs (file, configuration, seed, params), the runs left out and their
  states, the aggregate (path, run id, export file, and its numbers), the experiment id, `tests`, the
  commit, the sizes, and the command. Its format is `acadus-experiment-bundle/1`, see
  [The bundle manifest](#the-bundle-manifest).

It also writes the aggregate first (as `experiment aggregate` does) and prints the exact command that
records one result citing every run:

```sh
acadus-kb ideation result add --tests idea-trust-calibration-probe-k3x9q2@2 --outcome supports \
  --statement 'Depth 4 beat depth 2 at every learning rate.' \
  --run /abs/proj/.acadus/exports/lr-depth/train-2026-10-31T12-00-01-123.json --run ... \
  --experiment /abs/proj/.acadus/exports/lr-depth/bundle.json
```

`--tests` comes from the experiment (`acadus-kb:<kb id>/<idea>@<n>` when the experiment names a
knowledge base). With no `--outcome` or `--statement` the command holds the placeholders `OUTCOME` and
`WHAT THE RESULT SHOWS`, and a warning says to replace them: the outcome and the statement are the
person's words. The JSON has the command as `command` (one shell line) and `argv` (a list). Run it from
the knowledge base's folder, or add `--kb PATH` after `acadus-kb`. The command is verified in the test
suite against a scratch knowledge base made with acadus-kb (`acadus-kb init`, `extensions enable
ideation`, `ideation new`): the result records every run.

Limits that acadus-kb sets for one result, checked before anything is written:

| Limit | Value | Code |
|---|---|---|
| Runs in one result | 50 | `too-many-runs` |
| Size of all exports together (as `json.dumps` measures it) | 1,000,000 bytes | `bundle-too-large` |
| One export | 1,000,000 bytes | `too-large` |

Only finished runs are exported, so no `--allow-failed-runs` is needed. An experiment with unfinished
planned runs is refused with `code: experiment-incomplete`; `--allow-incomplete` exports the finished
ones and lists the others under `excluded`. A run that cannot be exported (no fingerprint, no commit on
a clean tree) is refused with the code of [Run format](run-format.md#the-export).

Each run export carries `run.implementation` when an [implementation record](implementations.md) is
behind the producer.

The bundle files carry the name `acadus-run/2`. `--run-format acadus-run/1` writes the version 1 name for
an acadus-kb build that reads only version 1; it ignores the version 2 keys. `--experiment` needs an
acadus-kb build that reads the bundle manifest; `--omit-experiment` leaves it out of the printed command
for an older build, and the result then has no experiment block.

### The bundle manifest

`bundle.json` has the format name `acadus-experiment-bundle/1` and the JSON Schema
`schema/acadus-experiment-bundle-1.schema.json`. acadus-kb keeps a copy of the schema and reads the file
through `ideation result add --experiment`. Its keys:

| Key | Holds |
|---|---|
| `format`, `experiment_id`, `project`, `producer`, `tests`, `target`, `commit`, `run_format` | The experiment and how it ran |
| `runs` | One entry per cited run: `run_id`, `file`, `configuration`, `seed`, `params` |
| `excluded` | The planned runs left out, with their states |
| `aggregate` | `null`, or `path`, `run_id`, `export` (the aggregate record's export file), `metrics` (the value artifacts), and `configurations`: per configuration `id`, `key`, `params`, `run_ids`, and for each metric `n`, `mean`, `std` (`null` for one value), `min`, and `max` |
| `total_bytes`, `limits`, `kb_command` | The size of the exports, the limits checked, and the printed command |

The numbers are those of `aggregate.json` over the finished runs. acadus-kb stores `experiment_id` and
the `aggregate`, and checks that every cited run has that `experiment_id`.

Limits of the manifest, checked before it is written:

| Limit | Value | Code |
|---|---|---|
| Configurations in the aggregate | 50 | `aggregate-too-large` |
| Metrics in the aggregate | 50 | `aggregate-too-large` |
| Size of `bundle.json` | 200,000 bytes | `manifest-too-large` |

## Job arrays on Slurm

On a target with `scheduler: {kind: slurm}` the driver does not start the runs one by one. When the plan has more than one run, it prepares
every pending run (the code is shipped to each run's own directory, the record is written in `queued`, with `experiment_id` and `tests`) and
submits them all with one `sbatch --array=0-N-1%CONCURRENCY`. `concurrency` becomes the array's throttle (`%2` runs two tasks at a time; no
`%` when it is as large as the array), so Slurm, not the driver, decides when each task starts. `budget.max_runs` limits how many of the
pending runs go into the array in this invocation.

- Each task is a run: its own run id, run directory, code directory, helper, `status.json`, logs, and record. The job id is `ARRAY_TASK` (`4711_2`). The task's script (`task.sh` in its run directory) exports the variables that differ between tasks (`ACADUS_RUN_ID`, `ACADUS_SEED`, the parameters, the project root) and starts the helper. Variables that are the same for all tasks, among them the target's `env_vars`, travel through sbatch's environment and are never written to a file. [Remote hosts](remote.md#job-arrays-for-experiments) has the layout of the array folder.
- Following works as for any run: the driver polls every 2 seconds or more, with one `squeue` and one `sacct` call for the whole array, finalizes each run that ended (fetching its artifacts and reading its values right away, since all tasks write the same declared paths in the project), and records the states in the state file.
- `experiment status` lists, for each run, `job_id`, `scheduler_state` (`PENDING`, `RUNNING`, or the final Slurm state), and, for a task that waits, `scheduler_detail` (`Priority`, `Resources`, `JobArrayTaskLimit`, ...). A task that waits is `queued` in `counts`.
- `experiment cancel` (and the budget of hours, and Ctrl-C of a foreground driver) runs one `scancel` for the array, which removes the queued tasks at once and signals the running ones, and then finalizes every run as `cancelled`.
- A task that ends with TIMEOUT or OUT_OF_MEMORY is a `failed` run with that `scheduler_state`, like a single job. `experiment run` again resubmits the runs that did not finish, as one new array.
- If `sbatch` refuses the array, every run of it is `failed` with the reason and the invocation stops with `start-failures`.
- The producer's lock is not taken for the runs of an array. With `code: shared` (allowed at concurrency 1) the tasks share the project folder, so do not start another run of the producer by hand while they run.

The seam is `sweep.submit_array(root, plan, items, reg=, manifest=, cfg=)`, the batch variant of `sweep.submit_one`: it calls `runs.start_run(..., batch=)`
for each item (prepare, no submission) and `runs.submit_batch` once, which asks the scheduler's `submit_array(specs, concurrency=)` for one handle per run.
`sweep.execute` uses it when `sweep.uses_arrays(plan)` is true (a `slurm` target and more than one run). Another scheduler with arrays would implement `submit_array` and `cancel_array(handles)` and be added to that test.

## Edge cases

| Case | Result |
|---|---|
| No experiment file for the id | `experiment-not-found`, with the experiments that exist |
| `status`, `compare`, `aggregate`, `export`, or `cancel` before any run | `experiment-not-run` |
| Experiment file invalid | `invalid-experiment` with `problems` |
| Producer missing from the manifest, or a parameter it does not declare | a problem in the file, `invalid-experiment` |
| `--metric` names an artifact the producer does not declare as a value | `unknown-metric` |
| A configuration with one finished run | `std` is `null` |
| `aggregate` with no finished run | `nothing-to-aggregate` |
| A second driver for one experiment | `experiment-busy` |
| A driver killed with `SIGKILL` | its runs go on; `status` shows `stopped: driver-lost`, and `cancel` stops the runs |
