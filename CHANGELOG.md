# Changelog

## Unreleased

### The ssh host and remote direct runs

- Host `ssh` (`acadus_exp.hosts.ssh`): the system `ssh` through an alias of `~/.ssh/config`, with one shared control connection per process (`ControlMaster=auto`, a socket in a private folder under `/tmp`, `ControlPersist` 5 minutes), `BatchMode=yes`, and a connect timeout. `run` quotes every argument and path for the remote shell (`HostPath` marks a path whose leading `~/` and `$VAR` references the host's shell expands), and sends environment values over standard input to a fixed loader, so no value is in a command line here or on the host. `put` and `get` use `rsync -a` over the same connection, with the remote folder in `--rsync-path` and file names in a file list, and fall back to `scp` with a warning when `rsync` is missing on either side. Also `exists`, `read_range`, `resolve`, and `has_git`. Failures of the connection are `HostError`s with a `code` (`host-unreachable`, `auth-failed`, `host-key`, `ssh-missing`) that the command line reports as the failure's `code`.
- Code shipping (`acadus_exp.codeship`): `code: sync` copies the tree at the run's commit (`git archive HEAD`, not the working tree) into `<workdir>/<project>/<run id>/code/` with `rsync --link-dest` to the newest earlier copy, under a lock directory made with `mkdir`; the uncommitted changes follow as a `git apply` patch (or as files when the host has no git or the patch fails), the producer's untracked own files are copied, and everything sent is checked by hash on the host. `code: clone` runs `git clone` of `origin` on the host and checks out the commit. `code: shared` maps the project folder to `shared_path`. Targets gained `sync: {exclude: [...]}` and `helper_python`.
- `data` mappings become symbolic links in the code directory (and read-only mounts at the same path for container environments). Their inputs hash is computed on the host with the helper's `--hash-files` and equals the local hash of the same bytes. `fingerprint.inputs_hash` takes precomputed `hashes` and `extra_paths`.
- Remote `direct` runs: the helper is copied to the run directory and started detached with `helper_python` (default `python3`, checked for 3.8 or later); liveness, cancel, and logs go over ssh; finalizing fetches `status.json`, the logs, and only the declared artifacts, checks their hashes against the helper's (a mismatch fails the run with the reason in its `.err`), places the outputs in the project, and computes value artifacts on the client. The record's `target.host` is `{"kind": "ssh", "alias": ...}`. A detached run is found again from `.acadus/jobs/<run id>.json` in any later process.
- Environments on a remote host: `bare`, `venv`, `uv`, `conda`, `docker`, and `podman`. A relative path resolves against the run's code directory, `~` and `$VAR` are left to the host's shell, a `venv` extends the host's `PATH` with a shell line, `uv` gained `exe` and probes `~/.local/bin/uv` and `~/.cargo/bin/uv`, `conda` probes `exe` and the usual install folders, and a container's `~` mount sources are expanded on the host.
- `targets check` on an ssh target: connection, helper Python version, `rsync` on both sides, `git`, a writable `workdir`, `clone` access, each `data` path, and the environment's own checks on the host.
- Tests: quoting and command construction, the secret transport, error mapping, file lists, patches, hard links, locks, and `clone` with a host that is a folder (`tests/fakehost.py`); the whole remote pipeline on that fake; an sshd container test (marker `ssh`, CI job `ssh`, `tests/sshd/`); and live tests (marker `live`, never in CI) against a real host.
- `docs/remote.md` is the new page on remote hosts.

### Conda, docker, and podman environments, and the MCP server

- Environment `conda`: `conda run --no-capture-output -p PREFIX` or `-n NAME` (`mamba` and `micromamba` without the flag). `tool` picks the program and the new `exe` setting names it; without it the tool is found on `PATH`, through `CONDA_EXE` and `MAMBA_EXE`, and in the usual install folders. Identity: `python=<version>` and `lock=` the hash of the normalised `conda list --explicit` plus the packages pip installed.
- Environments `docker` and `podman`: `<tool> run --rm --init --name acadus-<run id>` with the code directory at `/work` (the working directory), the run directory at `/acadus/run`, the `mounts`, `-e NAME` for every variable of the job (values never in the argument list), `extra_args`, GPU flags (`--gpus` for docker, CDI `--device nvidia.com/gpu=...` for podman), and a user mapping (`--user UID:GID` for docker; rootless podman keeps the user). The host helper runs outside the container. New settings: `pull` (`missing`, `always`, `never`) and `user`.
- Container identity is `image=<digest>` (first repository digest, else the image id), as `docs/run-format.md` specifies. The Python version inside the image is probed once per digest, cached in the user's cache folder, and recorded in the details and the `env_signature`. `runs.identity_record` handles the container kinds.
- `targets check` covers the new kinds: the binary, the daemon or rootless podman, the image (present or known to the registry), GPU support (a warning), and the mount sources, or for conda the tool, the environment, and Python.
- Environments may offer `cleanup(run_dir)`, which the finalizer calls so a container that a killed `docker run` left behind is removed. The target's `env_vars` names now reach the job (values from the starting process).
- `acadus-exp serve mcp` (stdio, `mcp` extra, project fixed at start) with the tools `doctor`, `manifest_check`, `targets_list`, `targets_check`, `run` (always detached), `status`, `logs` (paged), `cancel`, `runs`, and `export`, each returning the JSON of the command. `run`, `cancel`, and `export` are marked as writes, and `run` and `cancel` tell the agent to confirm with the person. `acadus-exp agent install|uninstall claude|codex [--scope] [--name] [--dry-run]` registers the server. See `docs/mcp.md`.
- Tests: command construction for every container option, conda identity with a scripted host, the tool functions and a stdio session of the MCP server, and runs in real Docker and Podman containers (markers `docker` and `podman`) and in a real conda environment (marker `conda`), each in its own CI job.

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
- Run format fixes found by the plugin: the staged-change git fixture really stages, the reference refuses every unsupported format conversion and flag (`%1$f`, `<`, `#`, `%t`), a failed `git diff` omits `patch_hash`, a version 1 signature maps to `lock=` like the other environments, and the spec states the `exit_code` and `timestamp` rules for version 2.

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
