# Running a producer

`acadus-exp run PRODUCER` runs a producer from the manifest on a target and writes a run
record (version 2, see [Run format](run-format.md)) into `.acadus/runs/`. This page covers the
pipeline for hosts `local` and `ssh` with the schedulers `direct` and `slurm`, and the environments `bare`, `venv`, `uv`, `conda`, `modules`, `docker`, `podman`, and `apptainer`.
[Remote hosts](remote.md) covers what an ssh host adds (code shipping, data mappings, locks, and fetching results) and has the sections on Slurm, Apptainer, modules, and reconnecting.

```sh
acadus-exp run train --param lr=0.01 --seed 7        # waits, prints the result as JSON
acadus-exp run train --detach                        # returns once the job has started
acadus-exp status                                    # runs in progress, finalizing those that ended
acadus-exp logs RUN --follow
acadus-exp cancel RUN
acadus-exp runs --producer train --limit 5
acadus-exp runs --active                             # runs that are queued or running
```

## Choosing the target

The target is `--target`, else the producer's `target:`, else `default:` in the
[configuration](configuration.md), else an implicit target named `local`: host `local`,
scheduler `direct`, environment `bare` with `python3`. The name `local` works in `--target`, `targets show`, and `targets check` without configuration, and `targets list` shows it as implicit; a target that the configuration calls `local` replaces it. A `python` producer with
`interpreter: project` uses the interpreter the environment reports: the configured one for `bare`,
`<path>/bin/python` for `venv`, and `python` inside `uv run` for `uv`. An explicit `interpreter` in
the manifest bypasses that choice, and the recorded environment identity still describes the environment.

## What a run does

1. Reads the manifest and the configuration, resolves the parameters, builds the command with the producer's runner, and checks that the working directory, the script, and an explicit interpreter path exist. A failure here is reported and nothing is recorded.
2. Takes the producer's lock (see below).
3. Asks the environment for its identity (this starts `python`, or `uv run`, which installs the environment on first use) and reads the git state of the repository that holds the script.
4. Claims the run id, writes the record in `queued`, copies `acadus_helper.py` into the run directory, and starts it detached with the wrapped command. The helper writes `status.json`.
5. Writes the record in `running`, with the helper's start time as `started_at`, and `.acadus/jobs/<run id>.json` with the scheduler's handle.
6. In wait mode, polls the job. When it has ended, or when a later `status`, `runs`, `logs`, or `cancel` sees that it has, the run is finalized (below).

Anything that goes wrong after the run id exists is a run in the state `failed`, with the reason in
its `.err` file when the command never started.

## Where the code runs

On an ssh host with `code: sync` or `code: clone`, each run gets its own copy of the code under the work directory, and the
job runs there; see [Remote hosts](remote.md#code-shipping). On the rest of this page, a local target is described.

A local target uses `code: shared`, the default for a local host: the project folder is the working
directory (`cwd` of the producer is relative to it), and the job reads and writes the project's own
files. The run directory holds the job's own files: `acadus_helper.py`, `status.json`,
`stdout.log`, `stderr.log`. It is `<workdir>/<project folder name>/<run id>/` when the target sets
`workdir`, and `.acadus/work/<run id>/` otherwise.

`.acadus/jobs/` and `.acadus/work/` are created with a `.gitignore` that contains `*`, so they stay out
of git whatever the project's ignore rules say. `.acadus/runs/` is the plugin's folder and its ignore
rule is the plugin's.

## Environment variables of the job

The job inherits the environment of the command that started it, plus the producer's `env`, the
parameters as `ACADUS_PARAM_<NAME>` (with `params_style` `env` or `both`), and:

| Variable | Value |
|---|---|
| `ACADUS_PROJECT_ROOT` | the project root; on an ssh host with `sync` or `clone`, the run's code directory on the host |
| `ACADUS_RUN_ID` | the run id; `acadus_exp.artifact` writes no record of its own when it is set, since the run's record is written here |
| `ACADUS_PRODUCER_ID` | the producer id |
| `ACADUS_SEED` | the `--seed`, when given |

Values reach the job through its environment and never through its argument list.

## Running in a container

With `env: {kind: docker, image: ...}` or `podman`, the job's command is `docker run --rm ...` (see
[Compute configuration](configuration.md#containers-docker-and-podman) for every setting). The helper stays on
the host, so the state, logs, and hashes are those of any other run. The project folder is mounted at `/work`
and is the working directory, which means a script's relative paths and its outputs land in the project, owned
by the invoking user, and the client hashes them where they are. The run directory is mounted at `/acadus/run`.
Inside the container `ACADUS_PROJECT_ROOT` is `/work`. The image is pulled when it is missing (`pull: missing`),
and the record's environment identity is `image=<digest>`.

```yaml
targets:
  box:
    host: local
    scheduler: direct
    env: {kind: docker, image: "python:3.12-slim", mounts: ["/data/corpus:/corpus:ro"]}
```

A conda environment works the same way from the outside: `env: {kind: conda, name: exp}` runs the command
through `conda run`.

## States

`queued`, `running`, `finished`, `failed`, `cancelled`, `lost`: one definition, `acadus_exp.interfaces.JobState`,
which is also the lifecycle of the record, with the transitions in [Run format](run-format.md#lifecycle).

| State | How a local job gets there |
|---|---|
| `finished` | exit code 0 |
| `failed` | a nonzero exit code, including 127 for a command that cannot start and 128 plus N when a signal N killed the command (a `kill -9` of the command gives 137); a timeout (`timed_out: true`) |
| `cancelled` | `cancel`, or Ctrl-C of `run --wait` |
| `lost` | the helper process is gone and `status.json` has no final state (the helper was killed with SIGKILL, or the machine restarted) |

With the `slurm` scheduler `queued` means that Slurm holds the job (the record stays `queued` until Slurm starts it, however long that takes),
`failed` includes the Slurm states TIMEOUT, OUT_OF_MEMORY, NODE_FAIL, and the like, and `lost` means that neither `squeue` nor `sacct` knows the
job and `status.json` has no final state. The table is in [Remote hosts](remote.md#states). The record's optional `scheduler_state` holds the
final Slurm state, and `status` of a run in progress shows `scheduler_state` and, for a queued job, `scheduler_detail` (Slurm's reason).

A `lost` run keeps its job file. If a final `status.json` turns up later, the next `status` moves the
record on to `finished`, `failed`, or `cancelled`. A command whose helper was killed may still be running: its process id is
`pid` in `status.json`, and acadus-exp does not signal it, since the process id could belong to something else by then.

## Finalizing

When the job has ended, the record gets: the state, `exit_code`, `ended_at`, `duration_ms`, `timed_out`,
`stdout_hash`, and `stderr_hash` (all from `status.json`); the logs copied to `.acadus/runs/<run id>.out`
and `.err` (left out when empty, as `stdout_file` and `stderr_file`); `outputs_hash`; and `inputs_hash`.

- `outputs_hash` holds the artifacts the helper reported as written since the start. The helper hashes the files, and acadus-exp hashes the file again and drops the entry, with a warning, when it differs (the file changed after the run). A value artifact with a `selector` is hashed on its formatted value.
- `inputs_hash` follows the [fingerprint rules](run-format.md#the-inputs-hash) with the environment identity of the record, the resolved `params`, and the seed. It is computed when the run is finalized. For a detached run that is the first command that sees the end, so editing an input between the end of the run and that command changes the hash. `run --wait` finalizes at once.
- `in_git`, `produced_at_commit`, `produced_dirty`, and `patch_hash` are taken before the job starts, from the repository that holds the script. A project that is not in git has `in_git: false`. A dirty tree has `produced_dirty: true` and a `patch_hash`. Both give a warning in the output.
- The final record replaces the old one atomically. Two processes that finalize the same run take turns, and the second sees the finished record.

A `lost` run has no `inputs_hash`, so it cannot be exported.

## Logs

`logs RUN` prints stdout, `--stderr` the other stream, `--follow` keeps printing until the run
ends. A run in progress is read from its run directory, an ended one from `.acadus/runs/`.

## Cancelling

With `slurm`, `cancel` runs `scancel` (see [Remote hosts](remote.md#cancel)), and a queued job is cancelled at once. With `direct`, `cancel RUN` sends SIGTERM to the helper, which sends SIGTERM to the command's process group, waits
the grace period (10 s; the variable `ACADUS_EXP_GRACE` sets it in seconds for the runs a command starts), sends SIGKILL, and records `cancelled`. If the helper itself does not answer within the grace
period plus 5 s, acadus-exp kills the helper and the command's group, and the run is recorded as
`cancelled`. For a container run the container is stopped through the same signal: `docker run` forwards SIGTERM to the container's init process, which stops the command, and the finalizer removes the container by name (`acadus-<run id>`) if the grace period ran out. `cancel` returns after the run has ended. Cancelling a run that has ended does nothing and
prints `{"status": "no-op", ...}`, so cancelling twice is safe. A lost run cannot be cancelled and gives `no-op` too.

In `--wait` mode, SIGINT (Ctrl-C) or SIGTERM sent to the `acadus-exp run` process cancels the job
in the same way, finalizes the record, and prints the result with `"interrupted": true` and exit
code 1. A second Ctrl-C skips the grace period. In `--detach` mode, nothing a terminal does reaches
the job: the helper runs in its own session.

## Locks

Runs of one producer take turns, through the file `.acadus/jobs/<producer id>.lock`. A run takes the lock
before it checks the environment and holds it until the run reaches a final state or is found lost.

- By default `run` waits for the lock and prints which run it waits for.
- `--no-wait-lock` fails at once with the code `lock-held` and the holder's run id.
- `--detach` never waits: it returns a failure with `lock-held`, since it must return at once.
- Different producers do not block each other.
- A sweep of an [experiment](experiments.md#concurrent-runs) with `concurrency` above 1 starts its runs without the lock, on a target that gives each run its own code directory.

A lock is stale, and the next run takes it over, when the run that holds it has ended (finalizing that run as a side effect), when its job is lost, or when
the process that took it died before submitting a job (that run is recorded as `failed` with an explanation
in its `.err`). The check that finds the dead process uses the process id and the helper's command line, so a
recycled id does not keep a lock alive.

## What is not recorded

Environment variable values, host paths in the export, and secrets never reach the record. The
`target` object holds the kinds and settings of the target and no `workdir`, no variable
values.

## Edge cases

| Case | Result |
|---|---|
| Unknown producer or target, invalid parameters, missing script, missing or broken interpreter or virtual environment, missing `uv` | failure with a `code`, no record |
| The scheduler cannot start the job | failure `submit-failed`; a record in `failed` with the reason in its `.err` |
| Command exits nonzero | record in `failed` with the exit code; the CLI exits 1 |
| `--timeout S` exceeded | `failed`, `timed_out: true`, after the grace period |
| Output not written, or written before the run started | no entry in `outputs_hash` |
| Killed command (SIGKILL) | `failed`, exit code 137 |
| Killed helper | `lost` at the next `status` |
| Run id taken (two runs in the same millisecond) | `-2`, `-3`, and so on |
