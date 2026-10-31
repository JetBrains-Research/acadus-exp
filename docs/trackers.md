# Trackers

A tracker is an experiment tracking service that a team already uses to compare runs. acadus-exp can mirror
each finished run to one, so the runs show up next to the team's other experiments. The run records in
`.acadus/runs/` stay the source of truth: they carry the fingerprints that acadus-kb checks, and a tracker holds a copy.
The built-in tracker is MLflow. The `Tracker` interface and the entry point group `acadus_exp.trackers` let a package add
another one ([Architecture](architecture.md)); a Weights & Biases adapter is not built.

## Install and configure

```sh
pip install 'acadus-exp[mlflow]'     # installs mlflow-skinny
```

The extra installs `mlflow-skinny`, which reads and writes `http(s)://` servers and `file://` stores. A `sqlite:///` or
`postgresql://` location needs a full `mlflow` in the same environment.

A top-level `trackers:` block in any layer of `compute.yaml` ([Compute configuration](configuration.md)) turns the mirror on:

```yaml
trackers:
  mlflow:
    tracking_uri: https://mlflow.example.org
    experiment_name: lr-study        # optional
    artifacts: false                 # optional: upload figure files
    enabled: true
```

| Option | Default | Meaning |
|---|---|---|
| `enabled` | `true` | `false` keeps the block and turns the mirror off |
| `tracking_uri` | the environment variable `MLFLOW_TRACKING_URI` | Where MLflow runs. There is no local default, so a missing location is a warning on each run |
| `experiment_name` | the acadus-exp experiment id, else the producer id | The MLflow experiment that every run goes to |
| `artifacts` | `false` | Upload the figure files of the run, under `figures/` |
| `timeout` | `10` | Seconds before one HTTP request gives up |
| `retries` | `1` | HTTP retries per request |

The layers merge key by key like targets do, so a team can commit the block to `.acadus/compute.yaml` and each person can
set `tracking_uri` in `.acadus/compute.local.yaml`.

Credentials only come from the environment: `MLFLOW_TRACKING_USERNAME` and `MLFLOW_TRACKING_PASSWORD`, or
`MLFLOW_TRACKING_TOKEN`, which MLflow reads itself. A block that has a `token`, `password`, or similar key, or a
`tracking_uri` with a password in it, is an error and the tracker is left out. Messages, notes, tags, and records never hold the
value of an environment variable that looks like a secret, and a location is shown without user information and query string.

MLflow versions that keep file stores in maintenance mode refuse a `file://` location unless `MLFLOW_ALLOW_FILE_STORE=true` is set.
The tests of acadus-exp use a file store this way.

## What a run mirrors

A run is mirrored when it ends in `finished`, `failed`, or `cancelled`, at the moment it is finalized (by `run`, `status`, the
driver of an experiment, or any command that finalizes runs). One acadus-exp run becomes one MLflow run, named after the run id.

| MLflow | Content |
|---|---|
| Tags | `acadus.run_id`, `acadus.producer`, `acadus.state`, `acadus.dirty`, and when the record has them `acadus.experiment_id`, `acadus.commit`, `acadus.target`, `acadus.environment` (the kind of the environment identity), and `acadus.tests` (the idea versions tested, `idea@version`, comma separated) |
| Parameters | The resolved parameters of the run, and `seed` (`acadus.seed` when a parameter is already called `seed` with another value). Values are strings of at most 500 characters |
| Metrics | Every value artifact of the run whose content parses as a finite number, under the artifact id (characters MLflow does not allow become `_`). Text and null values are left out |
| Artifacts | With `artifacts: true`, the figure files, under `figures/`. A figure that is missing or no longer the file this run wrote (its hash differs from the record's) is skipped with a warning |
| Status and times | `FINISHED`, `FAILED` (also for a lost run), or `KILLED` (cancelled); the start and end times are those of the run |

The numbers are read from the project's files right after the run is finalized and checked against the record's output hashes,
the same way `experiment compare` does. They are kept in the run's tracker note, so a later `track push` sends the same numbers.

### Experiment mapping

An acadus-exp experiment maps to one MLflow experiment named after the experiment id (`lr-sweep`). A run outside an experiment
goes to an MLflow experiment named after its producer. `experiment_name` overrides both. A missing MLflow experiment is created.

### Idempotent mirroring

The MLflow run is found by the tag `acadus.run_id` inside its experiment. Mirroring a run again updates that MLflow run: tags and
parameters are set to the same values, a metric whose value is unchanged adds no point to its history, and the run is closed again.
`track push` can therefore be repeated.

## When the tracker is unreachable

A tracker failure never fails a run. The run ends as it would without a tracker, and the command prints
`warning: tracker mlflow: RUN was not mirrored: REASON` (the `warnings` of the command's JSON hold the same line).
After one answer that shows the server is down, the other runs finalized by the same process skip that tracker (`skipped: ...`), so a
sweep of fifteen runs does not wait for fifteen timeouts.

The failure is kept in the run's tracker note, `.acadus/jobs/trackers/RUN.json`, as `tracker_errors`. The job file named
in the plan does not exist after a run ends, so the note sits in the same git-ignored `jobs/` folder. Retry with:

```sh
acadus-exp track push RUN
acadus-exp track push --experiment ID
acadus-exp track push --all
```

A named run is always mirrored. `--experiment` and `--all` mirror the runs that never reached the tracker or have a recorded
error, and `--force` mirrors them all again. `--tracker NAME` limits the push to one tracker. The command fails (`status` `failure`)
while any selected run could not be mirrored, so a script can retry.

`acadus-exp track status` prints each configured tracker (`kind`, `enabled`, the sanitized `tracking_uri`, `experiment_name`,
whether the adapter is `available` and its `version`), the number of runs it received (`mirrored_runs`), the number with an
error (`runs_with_errors`), and `last_mirror` (`ok`, `run_id`, `at`, and the `message` of a failure). It also lists the configuration
`problems` of the `trackers` block.

## Listing runs from a tracker

```sh
acadus-exp track import --experiment NAME [--tracker mlflow] [--limit 100]
```

Prints the runs of an MLflow experiment as JSON (`external_id`, `name`, `state`, `start_time`, `params`, `metrics`, `tags`, and
`acadus_run_id` for a run that acadus-exp mirrored), newest first, for comparison with a sweep's `compare` output.

The command creates no run records. A record is provenance: its fingerprint names the inputs, the commit, and the output hashes of a
run that acadus-exp itself started and observed, and acadus-kb checks a cited run against it. A run in MLflow has no such
fingerprint, and a record built from its parameters and metrics would claim a reproducibility it does not have. Runs that should
count as evidence are made with `acadus-exp run` or `experiment run`.

## Writing a tracker

A package registers a class under `acadus_exp.trackers` that implements `acadus_exp.interfaces.Tracker`: `start(run)`,
`log_params`, `log_metrics`, `finish`, and `import_run`, each safe to call twice. The mirror calls them in that order and raises no
error to the person for a failure, so an adapter raises `AcadusExpPluginError` (`TrackerUnreachable` from `acadus_exp.trackers`
for a server that did not answer). Optional methods are `log_artifact`, `list_runs` (needed by `track import`), and `describe`.
The `trackers:` block of the adapter's kind reaches its constructor as a mapping, and any key is accepted for a kind other than `mlflow`.
