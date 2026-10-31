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
