# CLAUDE.md

Guidance for agents working in this repository.

acadus-exp is the experiment runner of Acadus: it runs a project's producers locally or on remote machines and records every run as provenance that the Acadus plugin (`../acadus-plugin`, Kotlin) and acadus-kb (`../acadus-kb`, Python, the style reference) read. The plan is `../acadus-plugin/docs/implementation-experimentation-plan.md`. The scaffold, the artifact helper, `doctor`, `emit-manifest`, `export`, the run format (record v2, fingerprint rules, export, host helper), the manifest reader (versions 1 and 2), the compute configuration, the extension interfaces with the registry, the `python` and `command` runners, and the experiments (sweeps, compare, aggregate, export) and the run pipeline (hosts `local` and `ssh`, schedulers `direct` and `slurm`, environments `bare`, `venv`, `uv`, `conda`, `modules`, `docker`, `podman`, `apptainer`, code shipping for remote hosts, and the `run`, `status`, `logs`, `cancel`, `runs`, `targets check` commands) exist so far. Do not document features that do not exist.

## Commands

```sh
uv venv && uv pip install -e ".[dev,mcp]"   # setup
.venv/bin/pytest -n auto                    # tests
.venv/bin/ruff check --select F,E9 src tests
.venv/bin/python site/build.py              # builds the docs into site/_build (needs `markdown`, in the dev extra)
.venv/bin/acadus-exp doctor
uv lock                                     # after changing dependencies; commit uv.lock
```

## Layout

- `src/acadus_exp/cli.py`: argparse command line. Global `--project PATH`, `-q`, `--version`. Every command returns a dict that `emit` prints as the last JSON line; `ExpError` becomes `{"status": "failure", "reason": ...}`.
- `src/acadus_exp/project.py`: project discovery (`--project`, then `ACADUS_PROJECT_ROOT`, then walk up from the working directory to `.acadus/`).
- `src/acadus_exp/artifact.py`: the helper that runs inside users' scripts (`run_context`, `figure`, `value`). Standard library only. Reads `ACADUS_PROJECT_ROOT`, set by the plugin's `ExecutionService`.
- `src/acadus_exp/manifest_emit.py`: merges run records into `.acadus/manifest.yaml`.
- `src/acadus_exp/runformat.py`, `fingerprint.py`, `schema/`, `helper/acadus_helper.py`: the run format, specified in `docs/run-format.md`. The helper must stay standard-library only and Python 3.8 compatible. Change a rule in the spec, the code, and `fixtures/run-format/` together (`python fixtures/run-format/generate.py`).
- `src/acadus/`: the deprecated import shim. It warns on import and re-exports; keep it free of logic.
- `docs/` and `README.md` feed `site/build.py`; add a new page to its `PAGES` list.
- `src/acadus_exp/manifest.py`, `compute.py`, `interfaces.py`, `registry.py`, `runners.py`: see `docs/architecture.md`. The manifest reader mirrors the plugin's v1 parser and messages; do not change a v1 message without checking the plugin.
- `src/acadus_exp/runs.py`, `runstore.py`, `codeship.py`, `checks.py`, `hosts/`, `schedulers/`, `environments/`: the run pipeline, see `docs/running.md` and `docs/remote.md` (Slurm, Apptainer, modules). `ExpError` lives in `errors.py`.
- `src/acadus_exp/implementations.py`, `schema/implementation-1.schema.json`: the reader of `.acadus/implementations/<id>.json` (the plugin writes it) and the match that puts `run.implementation` into exports, see `docs/implementations.md`. `schema/acadus-experiment-bundle-1.schema.json` is the bundle manifest's schema.
- `src/acadus_exp/experiment.py`, `sweep.py`, `aggregate.py`, `bundle.py`, `experiment_cmds.py`: experiments, see `docs/experiments.md`. `sweep.submit_array` runs an experiment's runs as one Slurm job array (`schedulers/slurm.py`, `runs.ArrayBatch`). `schema/experiment-1.schema.json` is the experiment file's schema.
- `src/acadus_exp/tracking.py`, `trackers/`: the mirror of finished runs to trackers (`runs.reconcile` calls `tracking.mirror_finalized`), the notes under `.acadus/jobs/trackers/`, the `track` commands, and the `mlflow` adapter, see `docs/trackers.md`. Tests that need the `mlflow` extra carry the marker `mlflow`.
- Entry point groups (registered in `pyproject.toml`, and listed in `registry.BUILTINS`): `acadus_exp.runners`, `acadus_exp.hosts`, `acadus_exp.schedulers`, `acadus_exp.environments`, `acadus_exp.trackers`.

## Conventions

- Follow acadus-kb's structure and voice. A new subcommand gets `-q` and `--project` through the `common` parent parser.
- Run record and manifest field names are shared with the plugin and acadus-kb. Do not rename them.
- Write a test for every change, with temporary project folders and `monkeypatch.setenv`. The `project` fixture in `tests/conftest.py` sets up a project.
- Update `docs/` and `CHANGELOG.md` (Unreleased) with each change.
- Commit messages are imperative, descriptive sentences. Never add `Co-Authored-By` or any AI attribution to commits or PRs.

## Writing rules

These apply to README, docs, comments, commit messages, and any other prose.

- No em dashes or en dashes, and no ` -- ` stand-ins. Use a comma, colon, semicolon, parentheses, or restructure. Write numeric ranges as "3 to 7".
- No "not X but Y" or "not only X but also Y" constructions. State the claim directly.
- No "X rather than Y". Restructure, or write "X, not Y".
- No openers such as "Notably,", "Importantly,", "Interestingly,", "Surprisingly,".
- No promotional words, and no opinion without a source or a result behind it.
- Sentence-case headings. Plain, factual voice, like acadus-kb's docs.
- Avoid a trailing ", verb-ing" clause; split the sentence instead.
