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
- Tracker adapters (MLflow, Weights & Biases). The protocol exists, and no adapter is built.

## Run the matrix yourself

```sh
ACADUS_EXP_LIVE_HOST=werver-test ACADUS_EXP_LIVE_BASE=/scratch/acadus-test \
ACADUS_EXP_LIVE_DOCKER_HOST=werver \
  .venv/bin/pytest -n0 tests/test_matrix.py
```

The local cases run with no variable set (`docker` when a daemon answers). Each test removes the
folder it made on the host. See [Contributing](https://github.com/JetBrains-Research/acadus-exp/blob/main/CONTRIBUTING.md) for the hosts the tests assume.
