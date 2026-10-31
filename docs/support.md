# Support matrix

This page lists which combinations of host, scheduler, and environment are supported and
where each was tested against a real machine. A supported combination has a live test in
`tests/test_matrix.py`. The test runs one small producer (it writes a JSON value and a tiny
figure) and checks that the run is `finished`, that its record validates against
`run-record-2.schema.json`, that the fetched outputs hash like the declared artifacts, that the
environment identity has the expected kind, and that `acadus-exp export` writes an export that
validates against `acadus-run-2.schema.json`. For each scheduler it also runs a producer that
exits with code 3 (the run must be `failed` with that exit code) and a producer that is cancelled
while it runs (the run must be `cancelled`).

The runs below happened on 2026-10-31 with acadus-exp 0.1.0. Hosts and tool versions:

| Name | What it is |
|---|---|
| This machine | macOS on Apple silicon, Docker 29.9.2 (Docker Desktop), uv 0.11.2 |
| `werver-test` | Linux x86_64 over ssh; an account without sudo and without Docker. Single-node Slurm 25.11.2 (partitions `cpu` and `gpu`), Apptainer 1.4.5, rootless Podman 5.7.0, Lmod with the module `acadus-test/1.0`, uv 0.13.6 in `~/.local/bin`, conda 26.9.4 in `~/miniforge3`, Python 3.14.4 |
| `werver` | Linux x86_64 over ssh with Docker 29.9.1 and the NVIDIA container toolkit 1.20.1 |

## Matrix

"Live" means the combination ran against that host in the test. A cell with a dash is not a
supported combination.

| Host | Scheduler | Environment | Live test | Date |
|---|---|---|---|---|
| local | direct | bare | passed | 2026-10-31 |
| local | direct | venv | passed | 2026-10-31 |
| local | direct | uv | passed | 2026-10-31 |
| local | direct | docker | passed (this machine) | 2026-10-31 |
| ssh (`werver-test`) | direct | bare | passed | 2026-10-31 |
| ssh (`werver-test`) | direct | venv | passed | 2026-10-31 |
| ssh (`werver-test`) | direct | uv | passed | 2026-10-31 |
| ssh (`werver-test`) | direct | conda | passed | 2026-10-31 |
| ssh (`werver-test`) | direct | modules (inner `uv`) | passed | 2026-10-31 |
| ssh (`werver-test`) | direct | podman (rootless) | passed | 2026-10-31 |
| ssh (`werver-test`) | direct | apptainer | passed | 2026-10-31 |
| ssh (`werver-test`) | slurm | bare | passed | 2026-10-31 |
| ssh (`werver-test`) | slurm | uv | passed | 2026-10-31 |
| ssh (`werver-test`) | slurm | conda | passed | 2026-10-31 |
| ssh (`werver-test`) | slurm | modules (inner `uv`) | passed | 2026-10-31 |
| ssh (`werver-test`) | slurm | apptainer | passed | 2026-10-31 |
| ssh (`werver`) | direct | docker | passed | 2026-10-31 |
| ssh (`werver`) | direct | docker with `gpus: all` (`nvidia-smi -L` lists the GPU) | passed | 2026-10-31 |

Each scheduler also has a failing run and a cancelled run in the live test: local with `direct`,
`werver-test` with `direct`, `werver-test` with `slurm`, and `werver` with `direct` and docker. On
Slurm the cancelled run ends with the Slurm state `CANCELLED`.

Other live tests (`tests/test_live.py`) cover what the matrix does not: a Slurm job over its memory
(`OUT_OF_MEMORY`), a one-minute time limit (`TIMEOUT`), a queued job with Slurm's reason, a GPU job,
Apptainer with `nv`, a data mapping inside Podman and Docker, a 2x2 sweep as one job array, and
`status` from a new process after `--detach`.

## Phase 3 acceptance sweep

`tests/test_acceptance.py` (marker `live`) is the "done when" check of the plan's Phase 3. It ran on `werver-test` on 2026-10-31
with acadus-exp 0.2.0 and acadus-kb 2.0.0 (origin/main at the time, in a throwaway worktree with its own virtual environment; the knowledge
base was a scratch one made with `acadus-kb init`). One experiment, `lr-sweep`, tests one idea version (`<idea>@1`) with 3 configurations
(`lr` 0.1, 0.2, 0.3) times 5 seeds on a `slurm` target (partition `cpu`, 1 CPU, 1 GB, 5 minutes) with a `uv` environment and `concurrency: 5`.
The test checks that:

- all 15 runs are `finished` with the Slurm state `COMPLETED` and validate against `run-record-2.schema.json`, and the sweep was one job array (`--array=0-14%5`);
- `experiment compare` gives `n` of 5 for each configuration and the expected means, and `experiment aggregate` writes the aggregate and its record;
- the 15 runs are in a local MLflow file store as one experiment, each with its tags, parameters, and metrics;
- `experiment export` and the printed `acadus-kb ideation result add` command record one result that cites all 15 runs, with the experiment bundle, and `result show` returns 15 runs and 3 aggregated configurations.

The comparison it printed:

```
configuration  metric  n  mean     std        min     max     finished  failed  cancelled
lr=0.1         acc     5  0.67     0.0158114  0.65    0.69    5         0       0
lr=0.1         loss    5  0.29     0.133114   0.1667  0.5     5         0       0
lr=0.2         acc     5  0.72     0.0158114  0.7     0.74    5         0       0
lr=0.2         loss    5  0.21858  0.0756837  0.1429  0.3333  5         0       0
lr=0.3         acc     5  0.77     0.0158114  0.75    0.79    5         0       0
lr=0.3         loss    5  0.17692  0.0495754  0.125   0.25    5         0       0
```

The sweep took about 30 seconds from `experiment run` to the last finalized run. The machine is a single node with 12 CPUs, so the test shows the
job array, the throttle, and the pipeline end to end and says nothing about queueing on a busy multi-node cluster.

## Supported but not live-tested

These share code with the live combinations, and the tests named here cover them. No real machine in the
list above ran them today.

| Combination | What covers it |
|---|---|
| ssh with `venv` and `slurm` | `bare`, `uv`, `conda`, `modules`, and `apptainer` are live with `slurm`. `venv` has fake-Slurm and fake-host tests |
| `podman` and `docker` with `slurm` | Fake-Slurm tests of the command construction. Slurm sites rarely allow either |
| Local `podman` | `tests/test_container_run.py` (marker `podman`) runs it where podman works. No podman ran here today |
| Local `conda` | `tests/test_conda.py` (marker `conda`) runs it where conda exists |
| Local `modules` and `apptainer` | Command construction and identity tests on a fake host |
| `mamba` and `micromamba` as the conda tool | Command construction tests |
| Docker with `gpus` on a host other than `werver` | Command construction tests |
| Environment Modules (Tcl) instead of Lmod | Detection tests only; no host here has it |

## Not supported

- Windows hosts, local or remote. The host helper and the shell snippets assume a POSIX shell, and nothing was tried there.
- Schedulers other than `direct` and `slurm` (PBS, LSF, Kubernetes). A third-party package can add one through the `acadus_exp.schedulers` entry point.
- Tracker adapters other than MLflow (Weights & Biases). A package can add one through the `acadus_exp.trackers` entry point.

## Run the matrix yourself

```sh
ACADUS_EXP_LIVE_HOST=werver-test ACADUS_EXP_LIVE_BASE=/scratch/acadus-test \
ACADUS_EXP_LIVE_DOCKER_HOST=werver \
  .venv/bin/pytest -n0 tests/test_matrix.py
```

The local cases run with no variable set (`docker` when a daemon answers). Each test removes the
folder it made on the host. See [Contributing](https://github.com/JetBrains-Research/acadus-exp/blob/main/CONTRIBUTING.md) for the hosts the tests assume.
