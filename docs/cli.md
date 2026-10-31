# Commands

Every command finds its project by walking up from the current directory to
the nearest folder with an `.acadus/` folder. `--project PATH` or the
`ACADUS_PROJECT_ROOT` environment variable overrides that, and the flag wins.
Every command prints one machine-readable JSON line as the last line of its
output, so scripts and agents can drive it; `-q` prints only that line.
`--project` and `-q` work before or after the command name. `--version` prints
the installed version. The exit code is 0 on success and 1 otherwise.

A failure prints `{"status": "failure", "reason": "..."}`.

| Command | What it does |
|---|---|
| `doctor` | Reports the Python and package versions, the project, and the tools on `PATH` |
| `emit-manifest [PROJECT_ROOT]` | Merges the run records in `.acadus/runs/` into `.acadus/manifest.yaml` |
| `export RUN` | Writes the `acadus-run/2` export of a finished run into `.acadus/exports/` |
| `manifest check` | Prints the manifest's problems as JSON |
| `manifest migrate [--dry-run]` | Rewrites a version 1 manifest as version 2 |
| `targets list` | Lists the merged targets with the layer of each key and their problems |
| `targets show [NAME]` | Prints one resolved target |

More commands arrive with the pieces in [Architecture](architecture.md).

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
 "acadus_exp": "0.1.0.dev0", "project": "/home/me/my-project",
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

## targets show

```sh
acadus-exp targets show [NAME]
```

Prints the resolved target (`target`), the layer of each key (`layers`), and its warnings
(`problems`). Without `NAME` it uses `default`. An invalid target gives `failure` with its
problems. The resolved target holds the names of `env_vars` and never their values. See
[Compute configuration](configuration.md).
