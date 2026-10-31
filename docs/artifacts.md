# Artifacts

An artifact is a figure or a value that a producer writes and the manuscript
binds. A project's manifest lists them. The Python helper, `acadus_exp.artifact`,
lets a script declare its artifacts from inside, so the manifest does not have
to be kept by hand. It replaces the plugin's `acadus-provenance` package.

## Declaring artifacts

```python
from acadus_exp.artifact import run_context, figure, value

@run_context(producer_id="train", inputs=["data/raw.csv"])
def main():
    # ... training code ...
    figure(id="fig_loss", path="figures/loss.png")
    value(id="acc", path="results/metrics.json",
          selector="$.accuracy", format=".2%")
```

| Call | What it does |
|---|---|
| `run_context(producer_id, inputs=None)` | Decorator for the script's entry point. Opens a run context, runs the function, and writes one run record when it returns or raises. `inputs` lists the files whose changes make the artifacts stale |
| `figure(id, path)` | Declares a figure artifact in the active run context |
| `value(id, path, selector=None, format=None)` | Declares a value artifact. `selector` picks the value inside a JSON file (`$.accuracy`) and `format` formats it (`.2%`). Both are left out of the record when not given |

`figure` and `value` do nothing outside a `run_context`, so a function can be
called from a notebook or a test without writing anything.

## The run record

When the decorated function ends, the helper writes
`<project>/.acadus/runs/<producer id>-<UTC time>.json`. The time has
millisecond resolution and no colons; a second run in the same millisecond gets
a `-2` suffix, so records never overwrite each other. The record holds:

| Field | Value |
|---|---|
| `producer_id` | The id given to `run_context` |
| `script` | The path of the file that defines the function, relative to the project root |
| `inputs` | The `inputs` list |
| `artifacts` | The declared artifacts, in order |
| `exit_code` | 0 when the function returned, 1 when it raised an exception, the exit code when it raised `SystemExit` (1 for a non-integer code) |
| `env_signature` | `python_version`, `interpreter_path`, and `deps_hash` (the first 16 hex digits of the SHA-256 of `pip freeze`, left out when `pip` fails or takes longer than 10 seconds) |
| `timestamp` | The UTC start of the write, as `YYYY-MM-DDTHH:MM:SS` |

An exception still propagates after the record is written.

## Finding the project

The helper looks for the project's `.acadus/` folder in this order:

1. The `ACADUS_PROJECT_ROOT` environment variable, which the Acadus plugin sets
   when it runs a script.
2. The nearest folder at or above the working directory that has an `.acadus/`
   folder, so a run from a subdirectory records into the project.
3. The working directory itself. `.acadus/runs/` is created there if missing.

## Contexts and threads

A run context belongs to the thread that opened it. Declarations made in a
thread with no context are ignored. A decorated function called from another
decorated function writes its own record, and the outer context is active
again when the inner one returns.

## Merging records into the manifest

`acadus-exp emit-manifest` reads `.acadus/runs/` and merges the latest
successful record of each producer into `.acadus/manifest.yaml`. See
[Commands](cli.md#emit-manifest). A script can also do it:

```python
from acadus_exp.manifest_emit import emit_manifest

emit_manifest("path/to/project")
```

## Moving from acadus-provenance

| Before | Now |
|---|---|
| `pip install ./python` from the plugin repository | `uv pip install git+ssh://git@github.com/JetBrains-Research/acadus-exp.git` |
| `import acadus` and `acadus.run_context(...)` | `from acadus_exp.artifact import run_context, figure, value` |
| `python -m acadus.runner emit-manifest [ROOT]` | `acadus-exp emit-manifest [ROOT]` |

The `acadus` package stays in this distribution for one release as a shim. It
re-exports the same functions and emits a `DeprecationWarning` when imported.
The records and the manifest it writes are the same as before.

## Differences from acadus-provenance

The files written and the environment variable read are unchanged. Three
behaviours differ at the edges:

- A function that ends with `SystemExit` records its exit code. The earlier
  helper recorded 0.
- The outer context stays active after a nested decorated function returns.
  The earlier helper cleared it.
- `emit-manifest` skips run records that are not JSON objects, and stops with
  an error, leaving the manifest untouched, when the existing manifest is not a
  YAML mapping or lists a producer without an `id`.
