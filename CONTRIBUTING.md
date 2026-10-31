# Contributing

## Setup

```sh
git clone git@github.com:JetBrains-Research/acadus-exp.git
cd acadus-exp
uv venv && uv pip install -e ".[dev,mcp]"
.venv/bin/pytest -n auto
.venv/bin/ruff check --select F,E9 src tests
```

Write a test for any change. Tests use a temporary project folder and the
`ACADUS_PROJECT_ROOT` variable; the `project` fixture in `tests/conftest.py`
sets both up and replaces the slow `pip freeze` in the environment signature.

## Running the tests

| Command | When |
|---|---|
| `pytest -n auto` | A full run before you push. It spreads the tests over one worker per core |
| `pytest tests/test_artifact.py` | One file while you work |
| `pytest -n auto -m mlflow` | The MLflow tracker tests, against a local file store. They need `uv pip install -e ".[dev,mlflow]"` and skip without the extra; CI runs them in the `mlflow` job |
| `tests/sshd/run.sh`, then `ACADUS_EXP_SSH_ALIAS=acadus-test-sshd pytest -n0 -m ssh` | The ssh tests, against an sshd in a Docker container (python3, rsync, git). The script builds the image, writes a key under `~/.ssh` and the alias `acadus-test-sshd` into `~/.ssh/config`, and waits for the server. Stop it with `docker rm -f acadus-test-sshd`. CI runs the same in its `ssh` job. Without the variable these tests skip |
| `ACADUS_EXP_LIVE_HOST=ALIAS pytest -n0 -m live` | The live tests, against a real host you can log in to without a password (the owner's testbed alias is `werver-test`): a full run with `code: sync` and a dirty tree, detach and `status` from a new process, cancel, data mapping, uv, conda, and podman environments, an unreachable host, and the Slurm tests below on a host with `sbatch`. `ACADUS_EXP_LIVE_BASE` is the work area (default `/scratch/$USER`). With `ACADUS_EXP_LIVE_DOCKER_HOST=ALIAS` and `ACADUS_EXP_LIVE_DOCKER_BASE` (default `~/work/acadus-exp-tests`) the docker tests run too, including one with `gpus: all` that lists the GPU with `nvidia-smi -L`. Each test removes its folder on the host. Never run in CI |
| `ACADUS_EXP_LIVE_HOST=werver-test ACADUS_KB_BIN=PATH pytest -n0 -s -m live tests/test_acceptance.py` | The Phase 3 acceptance sweep: 3 configurations with 5 seeds as one Slurm job array with `uv`, compared, mirrored to MLflow, exported, and recorded as one result in a scratch acadus-kb. `ACADUS_KB_BIN` is an `acadus-kb` program, for example from a venv in a throwaway `git worktree` of acadus-kb's origin/main. `-s` shows the compare table and the stored result |

The Slurm tests need no cluster. `tests/fakeslurm.py` stands in for `sbatch`, `squeue`, `sacct`, `scancel`, `sinfo`, and `sacctmgr` (the `fake_slurm` fixture in `tests/conftest.py` puts wrappers on `PATH`): jobs are PENDING while a `hold` file exists, run the real `sbatch` script, and end as COMPLETED, TIMEOUT, OUT_OF_MEMORY, NODE_FAIL, a lost job, or CANCELLED by `scancel`, with job arrays and `%N` throttling. `tests/test_slurm_pipeline.py` runs the pipeline against it on `fakehost.FakeSsh`, and `tests/slurm_scenarios.py` holds the scenarios that the live tests share. CI runs them with the rest of the suite.

The live Slurm tests (names starting `test_slurm_` in `tests/test_live.py`) run on a host that has `sbatch` and skip on one that does not. On the owner's testbed (`werver-test`: single-node Slurm with accounting, partitions `cpu` and `gpu`, Apptainer, Lmod with the module `acadus-test/1.0`) they cover a CPU job with `code: sync`, a job over `--mem` (OUT_OF_MEMORY), a one-minute `time` limit (TIMEOUT, about 70 seconds), cancel while running and while queued, a GPU job, Apptainer with `nv`, modules with an inner `uv`, detach then `status` from a new process, a 2x2 sweep as one job array, and cancel of an experiment. The GPU tests list the GPU and nothing more, since it is shared. Run only those with `ACADUS_EXP_LIVE_HOST=werver-test pytest -n0 -m live -k slurm`. Apptainer images are cached under `$ACADUS_EXP_LIVE_BASE/acadus-exp-sif-cache`.

`tests/test_remote_pipeline.py` runs the whole remote path (code shipping, the run directory on a host, fetching artifacts, hashing on the host)
without a server, through `tests/fakehost.py`, a host of kind `ssh` that runs on this machine. The scenarios in `tests/remote_scenarios.py` are shared by that
file, by the sshd tests, and by the live tests.

Every test works in its own `tmp_path`. Keep new tests free of fixed ports,
fixed file names outside `tmp_path`, and timing windows measured in
wall-clock seconds. The helper tests also run the host helper under Python 3.8 when one is available (`uv python install 3.8`; `ACADUS_HELPER_PYTHONS` adds others). CI runs the tests on Python 3.12 and 3.13 and skips
changes that touch only documentation.

## Layout

| Path | What it holds |
|---|---|
| `src/acadus_exp/` | The package: the command line, project discovery, the artifact helper, the manifest merge |
| `fixtures/run-format/` | Shared fixtures for the run format, also run by the plugin. `generate.py` rewrites them; `kotlin-check/` verifies them against the plugin's Kotlin |
| `src/acadus/` | The deprecated `acadus` import shim for acadus-provenance users |
| `tests/` | The tests |
| `docs/` | The documentation; `site/` renders it as the documentation site |
| `site/` | `build.py`, `site.css`, and the fonts of the documentation site |
| `tests/sshd/` | The Dockerfile and `run.sh` of the sshd that the ssh tests use |
| `.github/workflows/` | `ci.yml` (tests, container, conda, and ssh jobs) and `docs.yml` (publishes the site to `gh-pages`) |

## Conventions

- Every command prints one JSON line last, with a `status`, and exits 0 only for
  `success`, `ok`, `no-op`, or `nothing-to-do`. Failures are `ExpError` and print
  `{"status": "failure", "reason": ...}`.
- A new subcommand adds `-q` and `--project` through the shared parent parser
  in `cli.py`.
- Run records and manifests keep their field names. The Acadus plugin and
  acadus-kb read them.
- `acadus_exp.artifact` runs inside users' scripts, so it stays free of
  dependencies beyond the standard library and imports nothing heavy.
- A new feature updates `docs/` in the same change, and the docs describe only
  what exists. Planned work belongs in `docs/architecture.md`, marked as planned.
- Prose in docs, comments, and commit messages avoids em dashes, en dashes, and
  "not X but Y" constructions.

## Releases

Bump `version` in `pyproject.toml` and `src/acadus_exp/__init__.py`, add a
section to `CHANGELOG.md`, and tag the commit `v<version>`. The `acadus` shim
stays for one release after the first one that ships `acadus_exp.artifact`.
