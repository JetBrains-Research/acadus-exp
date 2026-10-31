# Getting started

This page installs acadus-exp, checks that it sees your project, and records
a first run from a script.

## 1. Install

You need Python 3.12 or later.

```sh
uv tool install git+ssh://git@github.com/JetBrains-Research/acadus-exp.git
acadus-exp --version
```

The repository is internal to the JetBrains Research organization, so the
install needs a GitHub account with access to it. `pipx install
git+ssh://...` works the same way.

A script imports `acadus_exp.artifact`, so install the package into the
environment the script runs in as well:

```sh
uv pip install git+ssh://git@github.com/JetBrains-Research/acadus-exp.git
```

## 2. Check the machine and the project

```sh
cd ~/research/my-project
acadus-exp doctor
```

A project is a folder with an `.acadus/` folder, which the Acadus plugin
creates when you open a project with it. `doctor` walks up from the current
directory to find one, and `--project PATH` points it somewhere else. It also
lists which of `ssh`, `rsync`, `git`, `docker`, `podman`, `apptainer`, and
`sbatch` are on `PATH`. A missing tool is not an error; it only means the
targets that need it cannot work on this machine.

## 3. Record a run

Wrap the script's entry point with `run_context` and declare what it writes:

```python
# scripts/train.py
from acadus_exp.artifact import run_context, figure, value

@run_context(producer_id="train", inputs=["data/raw.csv"])
def main():
    ...
    figure(id="fig_loss", path="figures/loss.png")
    value(id="acc", path="results/metrics.json", selector="$.accuracy", format=".2%")

if __name__ == "__main__":
    main()
```

Run it from the project:

```sh
python scripts/train.py
ls .acadus/runs/
```

The run record is a JSON file named `<producer id>-<UTC time>.json`. See
[Artifacts](artifacts.md) for what it holds and how the helper finds the
project.

## 4. Merge the records into the manifest

```sh
acadus-exp emit-manifest
```

This adds each producer whose latest run succeeded to
`.acadus/manifest.yaml`, or refreshes its script, inputs, and artifacts if the
manifest already lists it. See [Commands](cli.md#emit-manifest).

## 5. Let acadus-exp run a producer

Declare the producer in `.acadus/manifest.yaml` (version 2) and run it:

```sh
acadus-exp run train --param lr=0.01
acadus-exp runs --limit 3
```

The run is recorded with its parameters, environment, commit, logs, and fingerprint. See
[Running a producer](running.md).

## Projects that import `acadus`

Projects set up with the plugin's `acadus-provenance` package import `acadus`.
That import still works and emits a `DeprecationWarning`. Replace
`import acadus` with `from acadus_exp.artifact import run_context, figure,
value`, and `python -m acadus.runner emit-manifest` with `acadus-exp
emit-manifest`.
