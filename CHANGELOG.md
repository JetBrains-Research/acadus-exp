# Changelog

## Unreleased

### The local run pipeline

- `acadus-exp run PRODUCER [--target] [--param k=v] [--seed] [--wait | --detach] [--timeout] [--no-wait-lock]`, `status [RUN]`, `logs RUN [--follow] [--stderr]`, `cancel RUN`, `runs [--producer] [--state] [--limit]`, and `targets check [NAME]`. Their JSON is documented in `docs/cli.md`, and `docs/running.md` is the new page on running a producer locally (run directory, states, logs, cancel, locks, what is recorded).
- Host `local` (`run`, `put`, `get`, `exists`), scheduler `direct` (a detached host helper per job; state, exit code, and hashes from `status.json`; `lost` when the helper dies without a final state; SIGTERM, then SIGKILL after a grace period, for `cancel`), and the environments `bare`, `venv`, and `uv` (`uv run --frozen` with a lock), all built in and registered as entry points.
- A run takes a per-producer lock (waits by default, `--no-wait-lock` fails at once, `--detach` never waits; stale locks are taken over), claims its run id, records `queued` then `running`, and is finalized by `run --wait` or by the first `status`, `runs`, `logs`, or `cancel` that sees the job ended: logs copied to `.acadus/runs/<run id>.out` and `.err`, outputs hash, inputs hash, and the final record written atomically. Ctrl-C or SIGTERM of `run --wait` cancels the job.
- Job handles live in `.acadus/jobs/` and run directories in `.acadus/work/` unless the target sets `workdir`; both are created with a `.gitignore` of `*`.
- The host helper gained `--detach`, which starts the run in a new session and prints its process id.
- `JobSpec` gained optional `code_dir`, `artifacts`, and `timeout`; environments may offer `code_dir`, `project_python()`, and `check()`. `Target.from_dict` and the spec `from_dict` methods read back what `to_dict` wrote.
- `interfaces.JobState` and the lifecycle constants of `runformat` are one definition.
- `acadus_exp.artifact` writes no run record when `ACADUS_RUN_ID` is set, since `acadus-exp run` writes it.
- `ExpError` moved to `acadus_exp.errors` (still importable from `acadus_exp.cli`). The `slow` pytest marker is registered.

### The run format

- `docs/run-format.md` specifies run record v2 (every field with its type, requirement, meaning, and default), the lifecycle (`queued`, `running`, `finished`, `failed`, `cancelled`, `lost`) and its transitions, run ids, the fingerprint rules written so that a second implementation reproduces them byte for byte, the `acadus-run/2` export, and how a version 1 record is read. It replaces the interpreter path in the inputs hash with an environment identity, and adds params and the seed.
- JSON Schemas (draft 2020-12) `run-record-2.schema.json` and `acadus-run-2.schema.json` in `acadus_exp/schema/`. `jsonschema` becomes a dependency.
- The reference implementation: `acadus_exp.fingerprint` (inputs hash, output hashes, selectors and formats of version 1, canonical JSON, environment identity, dirty patch hash) and `acadus_exp.runformat` (records, atomic writes, run id claims, lifecycle checks, the export with the refusals of the plugin's `RunExportService`).
- The host helper `acadus_exp/helper/acadus_helper.py`: one standard-library file for Python 3.8 or later that runs a command on a host, writes `status.json` atomically at each state change, captures and hashes stdout and stderr, stops the process group on SIGTERM or SIGINT, and hashes the outputs the run wrote. `--hash-files` hashes files on their own.
- Fixtures in `fixtures/run-format/` for the plugin's tests, with a Kotlin check (`kotlin-check/`) that recomputes the parts version 1 defined with the plugin's own code.
- `acadus-exp export RUN` writes the `acadus-run/2` export of a finished run.
- `ExpError` can carry extra keys, which the failure line prints.

### Manifest version 2, compute configuration, and extension interfaces

- `acadus_exp.manifest` reads `.acadus/manifest.yaml` versions 1 and 2 into one model. Version 1 follows the plugin's parser: the same defaults, and the same skip-and-report problems and messages. Version 2 adds a producer's `run:` block (`python` or `command`), declared `params`, a default `target`, and `params_style`. `script:` stays as shorthand for the Python runner.
- `resolve_params` coerces `--param` strings to the declared types, checks `choices`, and reports unknown names and missing values together, in name order.
- `acadus-exp manifest check` prints problems as JSON. `acadus-exp manifest migrate [--dry-run]` changes the version line and keeps everything else as it was, so it needs no round-trip YAML dependency. The plugin does not read version 2 yet. A JSON Schema for version 2 ships in `acadus_exp/schema/`.
- `acadus_exp.compute` loads the three configuration layers (`~/.config/acadus/compute.yaml`, `.acadus/compute.yaml`, `.acadus/compute.local.yaml`), merges them key by key with `null` deletion, expands `$USER` and `${VAR}` for the machine that uses the setting, and validates every host, scheduler, environment, and setting combination with located messages. `acadus-exp targets list` and `targets show` print the result, with the layer of each key.
- `acadus_exp.interfaces` defines the Runner, Host, Scheduler, Environment, and Tracker protocols with `api_version` 1. `acadus_exp.registry` discovers built-ins and the entry points of the five groups, checks versions and operations, and reports broken plugins without failing. The `python` and `command` runners are built in.
- `doctor` reports the registry, manifest and configuration problems, and the API version.

### Repository scaffold

- A Python package, `acadus-exp` (import name `acadus_exp`, Python 3.12 or later, `src/` layout, Hatch build), with the console script `acadus-exp`, the extras `dev` and `mcp`, and a committed `uv.lock`. The entry point groups `acadus_exp.runners`, `acadus_exp.hosts`, `acadus_exp.schedulers`, `acadus_exp.environments`, and `acadus_exp.trackers` are declared as commented placeholders in `pyproject.toml`.
- A command line with the global flags `--project PATH`, `-q`, and `--version`, and a JSON line as the last line of every command's output. `doctor` reports the Python and package versions, the project, and whether `ssh`, `rsync`, `git`, `docker`, `podman`, `apptainer`, and `sbatch` are on `PATH`.
- Project discovery: the nearest folder with `.acadus/`, from `--project`, then `ACADUS_PROJECT_ROOT`, then the working directory.

### The artifact helper moves here

- `acadus_exp.artifact` (`run_context`, `figure`, `value`) takes over `acadus.artifact` from the plugin's `acadus-provenance` package, writing the same run records into `.acadus/runs/` and reading the same `ACADUS_PROJECT_ROOT` variable. `acadus-exp emit-manifest [PROJECT_ROOT]` (and `acadus_exp.manifest_emit.emit_manifest`) takes over `python -m acadus.runner emit-manifest`.
- The `acadus` package stays in this distribution as a shim that re-exports the helper and emits a `DeprecationWarning` on import.
- Edge cases that changed: a function ending in `SystemExit` records its exit code instead of 0, the outer run context stays active after a nested one ends, and `emit-manifest` skips run records that are not JSON objects and stops with an error on a manifest that is not a YAML mapping or lists a producer without an `id`.

### Project files

- CI on Python 3.12 and 3.13 that skips documentation-only changes, a docs workflow that publishes `docs/` to GitHub Pages through the `gh-pages` branch, and `site/build.py` with the acadus-kb site's style.
- Documentation: getting started, artifacts, commands, and architecture (planned layers, marked as planned), plus `CONTRIBUTING.md`, `CLAUDE.md`, and an MIT `LICENSE`.
