# Remote hosts

A target with `host: {ssh: ALIAS}` runs a producer on another machine over SSH. The machine needs
`ssh`, `bash`, and Python 3.8 or later (for the [host helper](run-format.md#the-host-helper)). `rsync` and
`git` are used when they exist. Nothing needs root, and acadus-exp is never installed on the host.

```yaml
# .acadus/compute.yaml
targets:
  gpu-box:
    host: {ssh: gpu-box}
    workdir: /data/$USER/acadus
    scheduler: direct
    env: {kind: docker, image: ghcr.io/lab/train:2026-10, gpus: all}
    data: {data/imagenet: /data/shared/imagenet}
    sync: {exclude: ["checkpoints/", "*.ckpt"]}
```

`acadus-exp run train --target gpu-box` copies the code, starts the job detached, and returns when it
ends (or at once with `--detach`). `status`, `logs`, and `cancel` work from any shell later, because the
job's handle is in `.acadus/jobs/`. The commands and their JSON are those of [Running a producer](running.md).
With `scheduler: {kind: slurm, ...}` the job goes through `sbatch` instead (see [Slurm](#slurm)).
The combinations of host, scheduler, and environment that were run against real machines are in the [support matrix](support.md).

## The connection

The host uses the system `ssh`, so everything in `~/.ssh/config` applies to the alias: `HostName`, `User`,
`ProxyJump`, `IdentityFile`, and the agent.

- One control connection (`ControlMaster=auto`, a socket in a private folder under `/tmp`, `ControlPersist` of 5 minutes) serves every call of a command, and the `ssh` that `rsync` starts. It is closed when the command ends.
- `BatchMode=yes`: ssh never asks for a password, a passphrase, or a host key question. Load the key into `ssh-agent`, and connect once by hand so the host key is known (or set `StrictHostKeyChecking accept-new` for the host).
- `ConnectTimeout=20`, and keep-alive probes every 15 seconds.

A failure of the connection is a failure with a stable `code` and the last lines of ssh's own message:

| Code | Meaning |
|---|---|
| `host-unreachable` | the name does not resolve, the connection is refused or times out, or it closed during setup |
| `auth-failed` | the server refused every key (`Permission denied (publickey...)`) |
| `host-key` | the host key is unknown or changed |
| `ssh-missing` | no `ssh` on this machine |

A command that exits with status 255 on the host is not taken for a connection failure unless ssh's message says so.

## What a run does on a remote host

1. Connects, expands the path settings on the host (`workdir`, `shared_path`, `data` targets), and checks that the helper's Python is 3.8 or later. A failure here leaves no record.
2. Takes the producer's lock on this machine and claims the run id, as for a local run.
3. Ships the code to `<workdir>/<project>/<run id>/code/` (below) and writes `<run dir>/code.json`.
4. Asks the environment for its identity on the host, and wraps the command.
5. Copies `acadus_helper.py` into the run directory and starts it detached with `helper_python` (default `python3`). The job runs in `code/` (or in `cwd` below it), with `ACADUS_PROJECT_ROOT` set to that folder.
6. Finalizes when the job has ended: fetches `status.json`, the logs, and the declared artifacts that the job wrote, checks their hashes against the helper's, places the artifacts in the project at their declared paths, and writes the record.

Only the declared artifacts and the two logs come back. Other files the job wrote stay in the code directory on the host.

The record's `target.host` holds `kind` and the alias. The account, the port, and every path stay out of
it. The record's `cwd` is the code directory on the host, and `host_name` is what `hostname` printed there.

### Run directories

```
<workdir>/<project>/
  .acadus-sync.lock/        exists while a run copies its code
  <run id>/
    code/                   the run's own copy of the code
    code.json               what was shipped; its presence says the copy is complete
    dirty.patch             the uncommitted changes, when they were sent as a patch
    acadus_helper.py  status.json  stdout.log  stderr.log
```

Each run has its own copy of the code. A finished run's code cannot change when a later run starts, which
keeps it reproducible, and `code.json` and the record's commit and `patch_hash` say what it was. To keep the copies cheap,
`rsync` runs with `--link-dest` to the newest earlier run whose copy is complete, so files that did not change are
hard links and cost neither transfer nor space. A file that a patch changes is replaced by a private copy first, so a
patch never reaches an earlier run through a link. Delete old run directories by hand when the disk fills; nothing
needs them except `link-dest`, which looks only at the newest.

`<project>` is the name of the project folder, and may contain spaces.

## Code shipping

`code:` says how the code gets to the host. The default for an `ssh` host is `sync`.

### `code: sync`

The tree **at the run's commit** is copied, not the working tree: acadus-exp takes the committed files from
`git archive HEAD` (of the project folder, which may be a subfolder of the repository) into a temporary folder and
`rsync`s that. The alternative, a file list from `git ls-files` read from the working tree, would copy edits that no commit
holds and could change while the copy runs. The archive's file times are the commit's time, so unchanged files
compare equal between runs.

Left out of the copy: `.acadus/`, `.git/`, `__pycache__/`, `*.pyc`, `.DS_Store`, the target's `sync.exclude` patterns
(rsync syntax: `big/` matches a folder at any depth, `/data` only at the top), the paths of the `data` mappings, and the
paths of the producer's own declared artifacts (outputs are not inputs), unless the producer also lists them in `inputs`.
Folders that a declared artifact is written into are created, because git keeps no empty folders.

A project outside git, or in a repository with no commit, is copied from the working tree (the files that git would not ignore, in a repository), with a warning. Such a run records no commit, so it cannot be reproduced from one.

**The dirty state.** What the run used that no commit holds is applied on top, by the rule of
[Run format](run-format.md#the-dirty-flag-and-the-patch-hash): changes to tracked files, and the producer's own
untracked or ignored files (the script, the declared inputs, and arguments that name files).

- Changes to tracked files are sent as `git diff --binary --full-index HEAD` of the project folder and applied on the host with `git apply`. The host must have `git`. Without it, or when `git apply` fails, the changed files are copied as they are and deleted files are removed.
- The producer's untracked own files are always copied as files.
- Afterwards the files that were sent are hashed on the host with the helper and compared with the local files, and a deleted file must be gone. A mismatch is retried as a file copy; if it remains, the run does not start (`sync-failed`).

`code.json` and the warnings of the run say which way was used (`git-apply` or `files`), and how many files.

The patch hash in the record is computed over the whole repository, as the run format says, while the patch that is
shipped covers the project folder and leaves out the paths above.

### `code: clone`

`git clone` of the project's `origin` runs on the host, then `git checkout --detach COMMIT`, then the dirty state is applied as above (a
subfolder project runs in the matching subfolder of the clone). The host needs access to the remote, for example a deploy
key or an agent, and the commit has to be pushed. The URL travels over standard input, never in a command line, since it
may hold a token. Failures say `clone-failed`: no `origin`, the host cannot read it, or the commit is not on it.

### `code: shared`

The host sees the project folder already. `shared_path` says where, and `shared_acknowledged: true` says it is the same
path as here. Nothing is copied or patched, and runs write their files into that folder. The run directory with the helper and the logs
is still under `workdir`.

## The lock

A sync takes the lock directory `<workdir>/<project>/.acadus-sync.lock`, created with `mkdir`, which is atomic, so two
runs on one host never choose a link source and copy at the same moment (this includes runs from two machines
that use the same `workdir`). The run waits for the lock for up to 300 seconds and says whom it waits for; it fails with
`sync-lock-held` after that. A lock older than 15 minutes is stale, and the next run takes it over with a warning. Remove the
directory by hand when a copy was killed and you do not want to wait. The lock covers the copy and the patch only, not the run.

## Data mappings

```yaml
data: {data/imagenet: /data/shared/imagenet}
```

A project-relative path is mapped to a path on the host. Mapped data is never copied. The code directory gets a symbolic
link at the project path, so a script that reads `data/imagenet/...` finds the host's data. A path that the project tracks is
left out of the copy and replaced by the link. A mapped path that does not exist on the host gives a warning at the run and a `data:...` entry in `targets check`.

A container environment gets each mapped host path mounted read-only at the same path, since the link inside the container must resolve.

For the inputs hash, the helper hashes the files on the host (`--hash-files`, the same rule as the local hash). A path in
`inputs` or in the arguments that lies under a mapped path counts, whether or not it exists locally. If the same bytes
are in both places, the hash equals the local one. Globs in `inputs` are matched against the local project, so list a file
under a mapped path by name.

## Environments

`bare`, `venv`, `uv`, `conda`, `modules`, `docker`, `podman`, and `apptainer` work on a remote host. Identity is probed on the host.

- A non-login SSH shell has a short `PATH`. The `uv` environment uses its `exe` setting, then `uv`, then `~/.local/bin/uv` and `~/.cargo/bin/uv`. The `conda` environment does the same: `exe`, then the tool on `PATH`, then the usual install folders (`~/miniforge3`, `~/miniconda3`, ...). `bare` takes an `interpreter` path. Set `exe` or `interpreter` when the program lives elsewhere.
- A relative `venv.path` or `uv.project` resolves against the run's own code directory, which holds only what the commit holds. Point `venv.path` at an environment that exists on the host, for example `~/envs/train`.
- `~` and `$VAR` in the path settings of an environment are expanded by the host's shell.
- A `venv` extends the host's own `PATH` through a shell line before the command, since this machine does not know it.

## Slurm

```yaml
targets:
  cluster:
    host: {ssh: delftblue}
    workdir: /scratch/$USER/acadus
    scheduler: {kind: slurm, partition: compute-p1, account: my-account, time: "04:00:00", cpus: 4, ntasks: 1, mem_per_cpu: 2G}
    env: {kind: apptainer, image: "docker://python:3.12-slim", cache: /scratch/$USER/sif}
```

`run` ships the code as for any ssh target, writes `<run dir>/job.sbatch`, and runs `sbatch --parsable --export=ALL` on the host. The
script holds the `#SBATCH` directives of the settings and one `exec` line that starts the [host
helper](run-format.md#the-host-helper) around the job's command. The helper writes `status.json`, the logs, and the hashes as for a
`direct` run, so the record does not depend on the scheduler. The record's `job_id` is Slurm's.

| Setting | Directive |
|---|---|
| `partition`, `account`, `qos`, `nodes` | `--partition`, `--account`, `--qos`, `--nodes` |
| `time` | `--time`. Without it and with `--timeout S`, the limit is S plus the grace period and a minute, in whole minutes, so the helper records a timeout before Slurm stops the job |
| `cpus`, `ntasks` | `--cpus-per-task`, `--ntasks` |
| `mem`, `mem_per_cpu` | `--mem`, `--mem-per-cpu` (some clusters, DelftBlue among them, refuse a job that sets neither it nor `ntasks`) |
| `gpus` | `--gres=gpu:N` or `--gres=gpu:TYPE:N`; with `gpu_flag: gpus`, `--gpus=N` |
| `extra` | each entry as an `#SBATCH` line, as written |
| `bin_dir` | where `sbatch`, `squeue`, `sacct`, `scancel`, and `sinfo` live, when the usual places do not hold them |
| job name, output, error, working directory | `--job-name` is the run id; `--output` and `--error` are `slurm.out` and `slurm.err` in the run directory (the job's own output is in `stdout.log` and `stderr.log`); `--chdir` is the run directory |

The Slurm commands are looked for on the host and not assumed: `bin_dir`, then `command -v` in a non-login shell, then the usual
install folders (`/usr/bin`, `/usr/local/bin`, `/opt/slurm/bin`, ...), then a login shell.

### Secrets

Environment values (the target's `env_vars`, the producer's `env`, the parameters) never appear in the script, in a command line, or in a file
on the host. They reach `sbatch` through its own environment, which the ssh host fills over standard input, and `--export=ALL` carries them
into the job, as `export X=1; sbatch job.sh` does. The script lists only the names, in a comment. Slurm keeps a job's environment in the
controller's state directory, which only the Slurm user reads. A site whose `sbatch` is wrapped in a way that drops the submission
environment (a plugin that resets it) cannot receive the variables this way.

### States

`status` reads `status.json` and asks Slurm (`squeue`, then `sacct` for a job that `squeue` no longer lists).

| Slurm state | Run state |
|---|---|
| PENDING, CONFIGURING, REQUEUED, REQUEUE_HOLD, REQUEUE_FED, RESV_DEL_HOLD, SPECIAL_EXIT | `queued`; the reason Slurm gives (`Priority`, `Resources`, `JobArrayTaskLimit`, ...) is `scheduler_detail` in `status` |
| RUNNING, COMPLETING, SUSPENDED, RESIZING, SIGNALING, STAGE_OUT, STOPPED | `running` |
| COMPLETED | `finished` |
| CANCELLED | `cancelled` |
| FAILED, TIMEOUT, OUT_OF_MEMORY, NODE_FAIL, BOOT_FAIL, PREEMPTED, DEADLINE, REVOKED | `failed`; TIMEOUT also sets `timed_out` |
| unknown to `squeue` and `sacct`, no final `status.json` | `lost` |

The record's `scheduler_state` holds the final Slurm state, and `status` shows the live one. The helper's final `status.json` decides the
exit code, and Slurm adds what the helper cannot see:

- Slurm stops a job over its time limit with SIGTERM, which the helper records as `cancelled`. A `cancelled` file with no cancel request and the Slurm state TIMEOUT becomes `failed` with `timed_out: true`. The same applies to NODE_FAIL, BOOT_FAIL, PREEMPTED, and DEADLINE (without `timed_out`).
- A command killed for memory ends with exit code 137 and `scheduler_state: OUT_OF_MEMORY`, and the CLI's `reason` names the state.
- A job that Slurm lost track of before the helper wrote a final state is `failed` with the Slurm state when `sacct` knows it, and `lost` when it does not. Without accounting (`sacct` missing or disabled) a job that `squeue` has forgotten and that has no final `status.json` is `lost`.
- A job that completed in Slurm with no final `status.json` is `lost` (a shared file system can show the file late; the next `status` finalizes the run).

A run in `queued` stays `queued` for as long as Slurm holds the job. `run` waits for it and `--detach` returns at once; neither fails
for a long wait.

### Cancel

`cancel` writes `cancel.requested` in the run directory (so a later `status` can tell a requested stop from a Slurm one) and runs `scancel`.
Slurm sends SIGTERM to the job, the helper stops the command's process group and records `cancelled`, and a job that is still pending
leaves the queue at once. Cancelling twice is safe. After the grace period plus five seconds, `scancel --signal=KILL --full` ends what is left.

### Job arrays for experiments

An experiment on a `slurm` target with more than one run starts them with one `sbatch --array=0-N-1%CONCURRENCY`, where `CONCURRENCY` is
the experiment's `concurrency` (left out when it is as large as the array). Each task is a run of its own: its run directory with its
copy of the code, its record (with `experiment_id` and `tests`), and the job id `ARRAY_TASK`. The array script lives in
`<workdir>/<project>/array-<first run id>/` and picks the task's `task.sh` by `SLURM_ARRAY_TASK_ID`. `task.sh` exports what differs
between tasks (the run id, the seed, the parameters) and starts the helper. What is the same for every task, secrets included, comes
through sbatch's environment. `experiment status` shows each task's `job_id`, `scheduler_state`, and, for a queued task, `scheduler_detail`.
`experiment cancel` runs one `scancel` for the array and then finalizes every run. One `squeue` and one `sacct` call answer for all the
tasks of an array. Details: [Experiments](experiments.md#job-arrays-on-slurm).

## Apptainer

```yaml
env: {kind: apptainer, image: "docker://python:3.12-slim", nv: true, cache: /scratch/$USER/sif, mounts: ["/data/in:/in:ro"]}
```

The command runs as `apptainer exec --cleanenv [--nv] --pwd /work --bind CODE:/work --bind RUN:/acadus/run ... IMAGE COMMAND` (`singularity`
when there is no `apptainer`; `exe` names the program). The code directory is `/work`, the run directory is `/acadus/run`, `mounts` and
the target's `data` mappings are bound (data at its own path, read-only), and `ACADUS_PROJECT_ROOT` is `/work` inside.

- Variables. `--cleanenv` drops the host environment, so the shell that starts the command copies each variable of the job into `APPTAINERENV_<NAME>` (`export APPTAINERENV_X="$X"`, with the value read at run time). No value is in a command line or a file. `SLURM_JOB_ID` and the other `SLURM_` variables listed in `environments/apptainer.py` pass through when set, and with `nv`, so do `CUDA_VISIBLE_DEVICES` and the like.
- Images. A `docker://` reference is resolved to its digest through the registry (an anonymous token, or `APPTAINER_DOCKER_USERNAME` and `APPTAINER_DOCKER_PASSWORD` of the host's environment), pulled once as `docker://REPO@DIGEST` with `apptainer pull` into `<cache>/sif/<digest>.sif`, and run from that file. A moved tag has a new digest and is pulled again; an unchanged one costs a registry call and no pull. The pull runs on the host while the run is prepared, before the record is `queued`. A `.sif` path (relative to the code directory) is used as it is. Other schemes (`library://`, `oras://`) are refused.
- Identity is `image=<digest>`: the registry digest for `docker://`, the sha256 of the file for a `.sif` (cached by path, size, and modification time in `<cache>/hash/`), and, when the registry cannot be asked, the sha256 of the pulled file (`digest_source: sif` in the details).
- Cache. `cache` (default `~/.cache/acadus-exp/apptainer`) holds `sif/`, `oci/` (`APPTAINER_CACHEDIR`), `tmp/` (`APPTAINER_TMPDIR`), and `hash/`. Put it on a fast, large file system of the cluster (`/scratch`), not in a quota-limited home.
- When neither `apptainer` nor `singularity` is on the host's login `PATH` (a `module load` in `setup` provides it at run time), identity uses the registry digest, nothing is pulled, and the job runs `docker://REPO@DIGEST` itself.
- `--nv` needs the NVIDIA driver on the compute node. On a host without `squashfuse`, a SIF unpacks into a sandbox under `APPTAINER_TMPDIR` at every run, which is slow for large images.

## Modules

```yaml
env: {kind: modules, load: [2025, python/3.12], purge: true, inner: {kind: uv}}
```

Runs `module purge` (with `purge: true`), `module load ...`, and then the `inner` environment (`bare`, `venv`, `uv`, or `conda`). `module` is
a shell function of login shells, so the shell that starts the command first sources the file that defines it. Detection takes `init` when set,
else the first readable of `/etc/profile.d/lmod.sh`, `/usr/share/lmod/lmod/init/bash`, `/etc/profile.d/modules.sh`,
`/usr/share/Modules/init/bash`, `/usr/share/modules/init/bash`, then `$MODULESHOME/init/bash` and `$LMOD_PKG/init/bash`, then `/etc/profile`
when a login shell has `module`. After that `module --version` says whether it is Lmod ("Modules based on Lua") or Environment Modules
("Modules Release"); both work, in `bash -l`, in a non-login ssh command, and inside an `sbatch` script.

Identity is `modules=<name/version,...>` (the list `module -t list` prints after loading, sorted, so a module that pulls in others is
included), then `python=` and `lock=` of the inner environment. The load order, the module system, and the inner kind are details. The inner
environment is probed with the modules loaded, so a `python` or `uv` that a module provides is the one that is recorded and run.

## Reconnecting and long jobs

A job lives on the host and survives the end of the connection, of `acadus-exp`, and of the IDE.

- `run --detach` returns once the job is submitted (`queued` or `running`). `status RUN` from any later process asks the host, writes the record when the job has ended, and fetches the artifacts.
- `status` and the other commands report a connection that cannot be made as a failure with the code `host-unreachable`, `auth-failed`, or `host-key`, and say that the job keeps running; the run is untouched and the command can be repeated.
- `run` in wait mode keeps trying for 10 minutes (with growing pauses) when the connection drops while the job runs, and then fails with the same codes and the run id to resume with. A job that is pending for hours is `queued`, with Slurm's reason in `scheduler_detail`.
- `acadus-exp status` without a run lists every run with a job file in `.acadus/jobs/`, finalizing those that ended, and `acadus-exp runs --active` lists the records that are `queued` or `running`.
- A run whose job Slurm no longer knows and that has no final `status.json` is `lost`; its job file stays, and a final `status.json` that turns up later moves the record on.

## Environment variables and secrets

The values of the target's `env_vars` come from this process. They, and every other variable of the job, travel over the SSH
connection's standard input and are exported there by a fixed loader (`bash -c 'IFS= read -r -d "" s; eval "$s"'`), so no value
appears in a command line, here or on the host. The job's own command line holds no values either: the helper passes the
environment on, and containers receive `-e NAME`. The values are never stored in the record or the job file.

## Files and rsync

Folders and artifacts move with `rsync -a` over the same connection. The remote directory goes through `--rsync-path`
and file names through a file list on standard input, so names with spaces, quotes, and `$` are safe on any rsync version.
A single small file (the helper, the patch, `code.json`) goes through the connection with `cat`.

When `rsync` is missing here or on the host, or the variable `ACADUS_EXP_NO_RSYNC` is set, `scp` does the copy, and the run
prints a warning. `scp` cannot hard-link unchanged files, so every run copies the whole tree.

## `targets check`

`acadus-exp targets check gpu-box` connects and reports: `connection`, `helper-python`, `rsync`, `git`, `workdir` (the directory is
created and a file written and removed), `clone` (the host can read `origin`), `data:PATH` for each mapping, the checks of the scheduler (below), and the checks of the environment
on the host.

- `slurm`: `sbatch`, `squeue`, `scancel` (failures when missing), `sacct` (a warning when missing), `partition` (the configured one is in `sinfo`; without one, Slurm's default is named), `time` (within the partition's limit), `gpus` (the partition lists a `gpu` gres, and the type when one is set), and `account` (one of the user's accounts in `sacctmgr`, a warning when `sacctmgr` cannot tell).
- `apptainer`: the program and its version, `cache` (writable), `image` (the digest the registry gives, or the file; a trivial `apptainer exec` of the cached image, or of a tiny one, shows that user namespaces or setuid mode work), `gpus` (`nvidia-smi` on the host) and `mounts`.
- `modules`: `module-system` (which one and its init file), one `module:NAME` per module (it loads), and the checks of the inner environment. With no earlier run on the host, settings relative to the code directory are checked against the work directory, and a `code-dir` warning says so.

## Edge cases

| Case | Result |
|---|---|
| Host unreachable, key refused, host key unknown | failure with the code above, no record |
| The connection drops while a job runs | the job continues; the next `status` reconnects (a waiting `run` retries for 10 minutes). A run whose helper (or Slurm job) is gone and has no final status is `lost` |
| The connection drops while finalizing | the command fails and the job file stays; the next `status` finalizes |
| A fetched file's hash differs from the helper's | the run is `failed` with the reason in its `.err`, and the file is not placed |
| A declared artifact is missing on the host | no entry in `outputs_hash` |
| `helper_python` missing or older than 3.8 | failure `helper-python`, no record |
| Another run holds the sync lock | waits, then `sync-lock-held` |
| A script outside the project folder | its files are not on the host; keep scripts inside the project |

## Troubleshooting

- `auth-failed`: run `ssh ALIAS true` by hand. `BatchMode` is on, so a passphrase-protected key must be in the agent (`ssh-add`).
- `host-key`: connect once by hand, or add `StrictHostKeyChecking accept-new` for the host in `~/.ssh/config`.
- `host-unreachable` from a machine behind a jump host: check that `ProxyJump` works with `ssh -G ALIAS`.
- `sync-failed ... differs from the local files`: a file with unusual line endings or a filter (git attributes) changed on the way. The run stops before the job starts.
- The first run on a host copies everything; later runs copy only what changed, as long as `rsync` is on both sides.
- `ls /tmp/acx-*` on this machine shows the control sockets of live commands; they are removed when a command ends.
