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
This release builds the `direct` scheduler on a remote host; `slurm` is planned.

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

`bare`, `venv`, `uv`, `conda`, `docker`, and `podman` work on a remote host. Identity is probed on the host.

- A non-login SSH shell has a short `PATH`. The `uv` environment uses its `exe` setting, then `uv`, then `~/.local/bin/uv` and `~/.cargo/bin/uv`. The `conda` environment does the same: `exe`, then the tool on `PATH`, then the usual install folders (`~/miniforge3`, `~/miniconda3`, ...). `bare` takes an `interpreter` path. Set `exe` or `interpreter` when the program lives elsewhere.
- A relative `venv.path` or `uv.project` resolves against the run's own code directory, which holds only what the commit holds. Point `venv.path` at an environment that exists on the host, for example `~/envs/train`.
- `~` and `$VAR` in the path settings of an environment are expanded by the host's shell.
- A `venv` extends the host's own `PATH` through a shell line before the command, since this machine does not know it.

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
created and a file written and removed), `clone` (the host can read `origin`), `data:PATH` for each mapping, and the checks of the environment
on the host. With no earlier run on the host, settings relative to the code directory are checked against the work directory, and a `code-dir` warning says so.

## Edge cases

| Case | Result |
|---|---|
| Host unreachable, key refused, host key unknown | failure with the code above, no record |
| The connection drops while a job runs | the job continues; the next `status` reconnects. A run whose helper is gone and has no final status is `lost` |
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
