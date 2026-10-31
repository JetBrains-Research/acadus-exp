# Compute configuration

A target says where and how a producer runs. Targets live in three YAML files, merged key by
key. This page describes what `acadus-exp targets list`, `targets show`, and `targets check` read, and
what `run` uses of it: hosts `local` and `ssh`, schedulers `direct` and `slurm`, the environments `bare`, `venv`,
`uv`, `conda`, `modules`, `docker`, `podman`, and `apptainer`, and all three code modes (see [Running a producer](running.md) and
[Remote hosts](remote.md)).

## Layers

1. `~/.config/acadus/compute.yaml` (`$XDG_CONFIG_HOME/acadus/compute.yaml` when that variable holds an absolute path): a person's own targets, for every project.
2. `.acadus/compute.yaml` (in git): the targets a project shares. Hosts appear only as `~/.ssh/config` aliases, and personal paths use `$USER` or are left to the next layer.
3. `.acadus/compute.local.yaml` (git-ignored): personal overrides for this project.

Missing files are fine. A file that is not valid YAML or not a mapping is reported and left out.

### Merge rules

- Mappings merge recursively.
- A scalar or a list in a later layer replaces the earlier value. Lists are never concatenated.
- A later layer can replace a mapping with a scalar (`scheduler: direct`) or the reverse, and the later one wins whole.
- `key: null` removes the key, with everything an earlier layer set under it. Use it to drop a setting that does not fit a changed `kind`.

`targets list` reports, for every key of a target, the layer that set it last.

## The file

```yaml
targets:
  laptop:
    host: local
    scheduler: direct
    env: {kind: uv}
  gpu-box:
    host: {ssh: gpu-box}
    workdir: /data/$USER/acadus
    scheduler: direct
    env: {kind: docker, image: ghcr.io/lab/train:2026-10, gpus: all}
  cluster:
    host: {ssh: delftblue}
    workdir: /scratch/$USER/acadus
    code: sync
    setup: ["module load 2025 cuda/12.4"]
    scheduler: {kind: slurm, partition: gpu-a100, time: "04:00:00", gpus: 1}
    env: {kind: apptainer, image: "docker://ghcr.io/lab/train:2026-10", cache: /scratch/$USER/sif}
    data: {data/imagenet: /scratch/shared/imagenet}
default: laptop
```

Top-level keys are `targets`, `default` (a target name), and `trackers` ([Trackers](trackers.md)). A target is a host, a scheduler,
an environment (`env`), and settings. The three nest: the scheduler starts the environment,
which runs the producer.

## Host

`host: local` (the default), or `host: {ssh: ALIAS, user: ..., port: ...}`. `ssh` is an alias
from `~/.ssh/config`, so ProxyJump, keys, and the agent work unchanged. The alias cannot hold
spaces, start with `-`, or contain `@`. `user` and `port` are optional; in the shared project
file they produce a warning, because they belong in `~/.ssh/config` or the local layer.

## Scheduler

`scheduler: direct` (the default) takes no settings. `scheduler: {kind: slurm, ...}` takes:

| Key | Value |
|---|---|
| `partition`, `account`, `qos` | strings without spaces |
| `time` | a quoted Slurm time: `M`, `M:S`, `H:M:S`, `D-H`, `D-H:M`, `D-H:M:S`. An unquoted `4:00:00` is read by YAML as a number and is rejected |
| `nodes`, `cpus`, `ntasks` | positive integers (`cpus` is `--cpus-per-task`) |
| `gpus` | a count, or `TYPE:COUNT` such as `a100:2` |
| `mem`, `mem_per_cpu` | a size such as `32G`; a bare number is megabytes. Slurm takes one of the two, so both together are an error |
| `gpu_flag` | `gres` (the default, `--gres=gpu:N`) or `gpus` (`--gpus=N`), for clusters that want the second form |
| `bin_dir` | the folder of `sbatch`, `squeue`, `sacct`, `scancel`, and `sinfo`, when they are not on `PATH` or in the usual install folders |
| `extra` | a list of extra directives, each one line, as written (a leading `#SBATCH` is added when missing) |

The settings become `#SBATCH` lines; [Remote hosts](remote.md#slurm) lists them with the states, the secret handling, and job arrays.
`slurm` on a local host is allowed and produces a warning: it needs `sbatch` on this machine, which `targets check` verifies.

## Environment

`env: {kind: ...}`, or a bare kind name when the kind needs no settings. Relative paths in
`venv.path` and `uv.project` resolve against the run's code directory.

| Kind | Settings |
|---|---|
| `bare` | `interpreter` (default `python3`) |
| `venv` | `path` (required), `requirements` (project-relative) |
| `uv` | `python`, `project` (project-relative folder with `pyproject.toml` and `uv.lock`), `frozen`, `exe` (the `uv` program; on an ssh host `uv` on `PATH`, then `~/.local/bin/uv` and `~/.cargo/bin/uv` are tried without it) |
| `conda` | exactly one of `name` and `prefix`; `tool`: `conda`, `mamba`, or `micromamba`; `exe` |
| `modules` | `load` (required list), `purge`, `inner`, `init` (the shell file that defines `module`, when detection fails) |
| `docker`, `podman` | `image` (required), `mounts`, `gpus`, `extra_args`, `pull`, `user` |
| `apptainer` | `image` (required: `docker://...` or a `.sif` path), `mounts`, `nv` or `gpus`, `cache`, `extra_args`, `exe` (the program, for `apptainer` or `singularity` outside `PATH`) |

`mounts` entries are `SOURCE:/TARGET` or `SOURCE:/TARGET:ro|rw`. `gpus` is `all`, a count, a
device list, or `false`; for apptainer, a truthy `gpus` means `nv: true`, and the two must
agree when both are given.

### Built environments and their identity

All eight kinds are built. `bare`, `venv`, `uv`, and `conda` report an identity of the form
`lock=<hash>;python=<version>` (the `lock=` part only when known); a container (`docker`, `podman`, `apptainer`) reports `image=<digest>`;
`modules` reports `lock=...;modules=<list>;python=...`. The identity
enters the run record and the inputs hash ([Run format](run-format.md#environment-identity)).

- `bare` runs the configured `interpreter`, or `python3`, with nothing around it. Identity: the interpreter's version.
- `venv` runs `<path>/bin/python` of an existing environment and puts `<path>/bin` first on `PATH`. A missing environment is an error. Identity: the version and the hash of `pip freeze` (or `uv pip freeze` for an environment without pip); the `requirements` file's hash stands in when neither runs.
- `uv` runs `uv run`. With a `uv.lock` in `project` (default the project root) it runs `uv run --frozen`, so uv installs what the lock says. `frozen: true` makes a missing lock an error. Without a lock, preparing the environment runs plain `uv run`, which resolves the dependencies and writes a `uv.lock` (when there is a `pyproject.toml`); the run is frozen to it and the identity holds its hash. Commit the lock for a reproducible identity. Identity: the hash of `uv.lock` and the Python version that `uv run` uses.

- `conda` runs `<exe> run --no-capture-output -p PREFIX ...` (`-n NAME` for a `name`). `tool` picks `conda` (default), `mamba`, or `micromamba`, and `exe` gives the program when it is not on `PATH`. Without `exe`, acadus-exp looks on `PATH`, then at `CONDA_EXE` and `MAMBA_EXE`, then in `~/miniconda3`, `~/anaconda3`, `~/miniforge3`, `~/mambaforge`, and `/opt/conda`. `--no-capture-output` is passed to `conda` only; `mamba` and `micromamba` stream the output without it. A relative `prefix` resolves against the code directory. Identity: the Python version of the environment, and the hash of the normalised `conda list --explicit` (sorted package URLs with their builds, comment lines dropped) followed by the `name==version` lines of the packages pip installed (`--explicit` leaves those out). `conda env export --no-builds` was not chosen because it drops the builds and carries the environment's name and prefix. `targets check` reports a missing tool or environment.
- `docker` and `podman` run `<tool> run --rm`; see below.

### Containers: `docker` and `podman`

Settings: `image` (required, no spaces), `mounts`, `gpus`, `extra_args`, `pull`, and `user`.

The host helper runs outside the container. It starts the `docker run` or `podman run` process as the job's command, so `status.json`, the logs, the output hashes, and cancel work as for every environment, and the host needs no Python in the image for them. Running the helper inside the container, for a host without `python3`, is not built.

What the line contains:

| Part | Value |
|---|---|
| name | `acadus-<run id>`, with characters Docker rejects replaced by `_`, so a cancelled run's container can be removed |
| `--init` | a small init process as PID 1, which forwards SIGTERM; without it a command that installs no signal handler ignores the stop signal as PID 1 |
| code directory | mounted at `/work`, which is also the working directory (`/work/<cwd>` when the producer sets `cwd`) |
| run directory | mounted at `/acadus/run`, and named by `ACADUS_RUN_DIR` |
| `mounts` | `SOURCE:/TARGET[:ro\|rw]`; a relative or `~` source resolves against the code directory, a bare name is a named volume |
| variables | `-e NAME` for each variable of the job (the producer's `env`, the parameters, the target's `env_vars`, `ACADUS_RUN_ID`, `ACADUS_PRODUCER_ID`, `ACADUS_SEED`), so values come from the process environment and never from the argument list. `ACADUS_PROJECT_ROOT` is `/work` inside |
| `extra_args` | appended as given, before the image. Use `--entrypoint` here for an image whose entrypoint is not a shell or interpreter, since the command's argv follows the image name |

The project folder is the only host path a container sees, so a producer must use paths relative to it. Outputs are written into the mounted code directory, where the artifact hashing finds them.

**User mapping.** `user` is `true` (the default), `false`, or `"UID:GID"`. For docker, the default adds `--user <uid>:<gid>` of the invoking user and `HOME=/tmp`, so files written to the mounted folders belong to that user and not to root. For podman, the default adds nothing: a rootless podman maps the invoking user to the container's root, which gives the same ownership. `false` adds no mapping. An explicit `"UID:GID"` adds `--user` (and `--userns=keep-id` for podman).

**GPUs.** `gpus` is `all`, a count, a device list (`0,1`), or `false`. Docker gets `--gpus all`, `--gpus 2`, or `--gpus "device=0,1"` and needs the NVIDIA Container Toolkit. Podman uses CDI: `--device nvidia.com/gpu=all`, or one `--device nvidia.com/gpu=N` per index (a count of 2 is devices 0 and 1); generate the CDI specification once with `nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml`. `targets check` warns, and does not fail, when no GPU support is found.

**Pull policy.** `pull: missing` (the default) pulls the image only when it is not present, `always` pulls on every run, and `never` fails when the image is not present. The pull happens while the run is being prepared, before the record is written as `queued`.

**Identity.** The image's content digest: the first repository digest, else the image id. It is read on every run, so a tag that moved gives a new identity. The run record's identity is `image=sha256:...`, as [Run format](run-format.md#environment-identity) specifies. The Python version inside the image (`python3`, else `python`, one short `run` per digest) goes into the record's `details` and `env_signature`, and is cached in `$XDG_CACHE_HOME/acadus-exp/image-python.json` (default `~/.cache`). A python producer needs an image with Python; a `command` producer does not.

**`targets check`.** The tool is present, the daemon answers (`docker info`; for podman, `podman info` with rootless or rootful reported), the image is present or the registry knows it (`manifest inspect`, a warning when it cannot tell), the GPU support when `gpus` is set, and the mount sources exist.

**Cleanup.** When a run is finalized, `docker rm -f <name>` (or `podman rm -f`) removes a container that a killed `run` process left behind, which happens when the grace period of a cancel or a timeout runs out.

`data` mappings of a target are mounted read-only at their own paths in the container (the code directory holds links to them).

### Apptainer

Settings: `image`, `mounts`, `nv` or `gpus`, `cache`, `extra_args`, `exe`. The line is `apptainer exec --cleanenv [--nv] --pwd /work --bind ...`, with the
code directory at `/work` and the run directory at `/acadus/run` as for docker. Variables pass by name through `APPTAINERENV_<NAME>` set in
the shell that starts the command, so no value is in a command line. `docker://` images are resolved to a digest and pulled once into a cached
SIF under `cache`; a `.sif` file is identified by its sha256. A truthy `gpus` means `nv: true`. See [Remote hosts](remote.md#apptainer) for the
cache layout, identity, and the checks.

### Modules

`modules` loads `load` (after `module purge` with `purge: true`) and runs `inner` (default `bare`; `venv`, `uv`, and `conda` also work). The shell
that starts the command sources the file that defines `module` first, so it works in an `sbatch` script and a non-login ssh command, for Lmod and
for Environment Modules. Identity includes the modules that `module list` reports after loading. See [Remote hosts](remote.md#modules).

### Why `modules` is an environment and `setup` also exists

`modules` is an environment kind, as in the plan, because the loaded modules are part of what
the run used, and a run record can store them as the environment's identity. A `setup` line is
opaque shell and cannot be recorded that way. `inner` (default `bare`; also `venv`, `uv`, or
`conda`) says what runs once the modules are loaded, so Python from a module plus a virtual
environment is `{kind: modules, load: [python/3.12], inner: {kind: venv, path: .venv}}`.
Use `setup` for lines that do not describe the environment, such as the module that provides
`apptainer` itself, or an `export`.

## Settings

| Key | Meaning |
|---|---|
| `workdir` | Where runs live: `<workdir>/<project>/<run id>/`. Required for an ssh host. On a remote host it must be absolute, start with `~`, or start with a variable; a relative path is an error |
| `code` | `sync` (rsync of the tree at the run's commit plus the dirty patch), `clone` (git clone at the commit), or `shared` (the host sees the same files). Default: `sync` for ssh, `shared` for local. `sync` and `clone` need a `workdir` |
| `sync` | `{exclude: [PATTERN, ...]}`: rsync-style patterns left out of a `code: sync` copy, in addition to `.acadus/`, `.git/`, `__pycache__/`, `*.pyc`, `.DS_Store`, the `data` paths, and the producer's declared outputs. `big/` matches a folder at any depth, `/data` only at the top. A warning with `code: shared` |
| `helper_python` | The interpreter that runs the host helper on an ssh host (default `python3`); Python 3.8 or later, a program name or path without spaces |
| `shared_path` | With `code: shared` on an ssh host: where the project folder appears on the host |
| `shared_acknowledged` | With `code: shared` on an ssh host and no `shared_path`: `true` says the host sees the same path as this machine. One of the two is required |
| `setup` | Shell lines run before the environment starts; a single string is one line |
| `env_vars` | A list of variable names to pass through. Values are never stored in configuration or in a resolved target; a mapping is an error |
| `data` | Inputs that already live on the host: project-relative path to absolute host path. Keys cannot be absolute, start with `~` or `$`, or contain `..` |

## Variables

`$USER`, `${USER}`, and other `$VAR` or `${VAR}` references in string settings are expanded
when the target is resolved, for the machine that will use them:

- Local host: variables set in the local environment are replaced, and `$USER` is the local user. A variable that is not set stays as written and produces a warning.
- ssh host: `$USER` becomes the SSH user when it is known, which means `host.user` is set. When it is not known, `$USER` stays as written, and the remote shell expands it to the remote account when a command uses the path. Every other variable stays as written, because the local environment says nothing about the remote one.
- `${VAR:-x}` and other shell forms stay as written.
- `setup`, scheduler `extra`, and container `extra_args` are never expanded, since the shell that runs them does it. `host` is never expanded.

An implementation that uses a path setting on a remote host must therefore pass it to the
remote shell in a form that allows variable expansion.

## Trackers

```yaml
trackers:
  mlflow: {tracking_uri: https://mlflow.example.org, experiment_name: lr-study, artifacts: false, enabled: true}
```

The `trackers` block names the experiment trackers that finished runs are mirrored to. It merges across the layers like the rest of the
file. The options of `mlflow` are `tracking_uri`, `experiment_name`, `artifacts`, `enabled`, `timeout`, and `retries`; [Trackers](trackers.md)
describes them. Credentials never go in the file: a `token`, `password`, or similar key, or a password inside `tracking_uri`, is an error and the
tracker is left out. A kind that a package adds accepts any option.

## Validation

Every target is checked when the configuration loads. A problem has a severity, the file,
the target name, and the field. A target with an error is listed as invalid and cannot be
resolved; warnings do not block it.

Errors: unknown keys (with a suggestion when one is close), unknown host, scheduler, or
environment kinds, a missing `image`, `path`, `load`, or alias, malformed mounts, times,
sizes, and ports, a relative `workdir` or cache or conda prefix on an ssh host, a missing
`workdir` on an ssh host, `code: shared` on an ssh host without `shared_path` or
`shared_acknowledged`, `shared_path` without `code: shared`, `data` keys that are not
project-relative, a malformed `sync` or `helper_python`, `env_vars` given values, a `trackers` option that is unknown, mistyped, or a credential, `modules` nested in `modules`, a container kind
inside `modules`, `mem` together with `mem_per_cpu`, and a line break in a Slurm `extra` entry.

Warnings: `slurm` on a local host, `docker` or `podman` under `slurm`, `modules` on a local
host, `user` or `port` in the shared project file, a variable that is not set locally.

`acadus-exp targets check` runs these static checks and the checks against this machine
(interpreter, `uv`, virtual environment, writable `workdir`). For an ssh host it connects and runs the
checks on the host (connection, helper Python, `rsync`, `git`, `workdir`, data paths, the scheduler, the environment); see
[Remote hosts](remote.md#targets-check). A `slurm` target checks the Slurm commands, the partition, the account, the time limit, and the GPUs.

Kinds that a plugin adds through the [registry](architecture.md) are accepted and their
settings are kept as given, without field checks.
