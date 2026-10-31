# Changelog

## Unreleased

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
