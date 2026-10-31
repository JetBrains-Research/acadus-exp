<!-- header: GitHub only; site/build.py drops it, since the docs rail already shows the brand -->
<p align="center">
  <img src="docs/images/logo-dark.png" alt="Acadus" width="260">
</p>
<p align="center">
  <a href="https://github.com/JetBrains-Research/acadus-exp/actions/workflows/ci.yml"><img src="https://github.com/JetBrains-Research/acadus-exp/actions/workflows/ci.yml/badge.svg" alt="CI"></a>
  <a href="https://friendly-adventure-nkvjo1w.pages.github.io/"><img src="https://img.shields.io/badge/docs-online-ff5a32?labelColor=121211" alt="Documentation"></a>
  <img src="https://img.shields.io/badge/python-3.12%20%7C%203.13-3776AB?logo=python&logoColor=white&labelColor=121211" alt="Python 3.12 | 3.13">
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-efece4?labelColor=121211" alt="MIT license"></a>
</p>
<!-- /header -->

# acadus-exp

acadus-exp is the experiment runner of Acadus. It runs a project's producers
(the scripts and commands that write its figures and values) locally or on
remote machines, over SSH, with or without Slurm, in a bare interpreter, a
virtual environment, or a container. It records every run as provenance that
the Acadus plugin and [acadus-kb](https://github.com/JetBrains-Research/acadus-kb)
read.

It is the third piece next to the Acadus plugin, which binds results into the
manuscript, and acadus-kb, which keeps the literature and the ideas. It
replaces the plugin's `acadus-provenance` helper package.

## Status

acadus-exp is under development. What exists today:

- `acadus-exp doctor`, which reports the Python and package versions, whether a
  project was found, and which of `ssh`, `rsync`, `git`, `docker`, `podman`,
  `apptainer`, and `sbatch` are on `PATH`.
- `acadus-exp emit-manifest`, which merges a project's run records into
  `.acadus/manifest.yaml`.
- `acadus-exp export RUN`, which writes the `acadus-run/2` export of a finished
  run.
- The run format: run record v2, the fingerprint rules, the `acadus-run/2`
  export, JSON Schemas, a reference implementation, a host helper for remote
  machines, and fixtures that the Acadus plugin conforms to. See
  [Run format](docs/run-format.md).
- `acadus-exp manifest check` and `manifest migrate`, which read manifest versions 1 and 2 (the
  second adds a `run:` block, declared parameters, and a default target) and move a file to version 2.
- `acadus-exp targets list` and `targets show`, which merge the three compute configuration
  layers and validate every target (host, scheduler, environment, and settings).
- The extension interfaces (runner, host, scheduler, environment, tracker), the registry that
  discovers implementations through entry points, and the built-in `python` and `command`
  runners. `doctor` reports the registry and any configuration problems.
- `acadus-exp run`, `status`, `logs`, `cancel`, `runs`, and `targets check` for local and ssh targets: hosts
  `local` and `ssh`, scheduler `direct`, environments `bare`, `venv`, `uv`, `conda`, `docker`, and `podman`. A run is a detached job whose
  state, log hashes, and output hashes come from the host helper, and it ends as a version 2 record.
  See [Running a producer](docs/running.md).
- `acadus-exp serve mcp`, an MCP server with `doctor`, `manifest_check`, `targets_list`, `targets_check`, `run`, `status`, `logs`, `cancel`, `runs`, and `export`, and `acadus-exp agent install claude|codex`. See [MCP server](docs/mcp.md).
- The artifact helper, `acadus_exp.artifact`, which a script uses to declare
  its figures and values and to write a run record.
- A deprecated `acadus` import that forwards to the helper, for projects that
  still import `acadus-provenance`'s package.

- Remote runs over SSH: code shipping (`code: sync` of the tree at the run's commit plus the uncommitted changes, `clone`, `shared`), `data` mappings, per-run code directories with hard-linked unchanged files, and fetching only the declared artifacts with hash checks. See [Remote hosts](docs/remote.md).

- `acadus-exp experiment run | status | cancel | list | compare | aggregate | export`: sweeps of one producer over a parameter grid or list and seeds, declared in `.acadus/experiments/<id>.yaml`, with concurrency and budget limits, resume at the same commit, a comparison per configuration (mean, standard deviation, min, max, count), an aggregate file with its own run record, and an export bundle with the exact `acadus-kb ideation result add` command. The MCP server has the matching `experiment_*` tools. See [Experiments](docs/experiments.md).

- The `slurm` scheduler: an `sbatch` script from the target's settings that runs the host helper, `squeue` and `sacct` states mapped onto the run states (with the Slurm reason for a queued job and the final Slurm state, `TIMEOUT` or `OUT_OF_MEMORY` for example, in the record), `scancel`, job arrays for experiments, and the `apptainer` and `modules` environments. A job outlives the connection: `status` from a new process finalizes it, and `runs --active` lists what is in flight. See [Remote hosts](docs/remote.md#slurm).

The trackers are planned and are not built. [Architecture](docs/architecture.md)
separates what is planned from what exists.

## Install

acadus-exp needs Python 3.12 or later. It is distributed inside the JetBrains
Research organization, so install it from the repository:

```sh
uv tool install git+ssh://git@github.com/JetBrains-Research/acadus-exp.git
# or: pipx install git+ssh://git@github.com/JetBrains-Research/acadus-exp.git
acadus-exp --version
```

To use the artifact helper from a project's own environment, install it there
instead, for example `uv pip install git+ssh://git@github.com/JetBrains-Research/acadus-exp.git`.

## Quick start

Check the machine and the project:

```sh
cd my-project              # a folder with an .acadus/ folder
acadus-exp doctor
```

Declare artifacts from a script:

```python
from acadus_exp.artifact import run_context, figure, value

@run_context(producer_id="train", inputs=["data/raw.csv"])
def main():
    # ... training code ...
    figure(id="fig_loss", path="figures/loss.png")
    value(id="acc", path="results/metrics.json", selector="$.accuracy", format=".2%")

main()
```

Each call of `main` writes a run record to `.acadus/runs/`. Merge the records
of successful runs into the manifest:

```sh
acadus-exp emit-manifest
```

To have acadus-exp run a producer for you, declare it in `.acadus/manifest.yaml` and run it:

```yaml
version: 2
producers:
  - id: train
    run: {kind: python, script: scripts/train.py}
    params: {lr: {default: 0.1}}
    artifacts:
      - {id: acc, kind: value, path: results/metrics.json, selector: "$.accuracy", format: ".2%"}
```

```sh
acadus-exp targets check                       # interpreter, uv, working directory
acadus-exp run train --param lr=0.01 --seed 7  # waits, prints the run as JSON
acadus-exp run train --detach                  # returns at once; `status` finalizes it later
acadus-exp logs RUN --follow
acadus-exp export RUN                          # the acadus-run/2 export
```

Every command prints one machine-readable JSON line as the last line of its
output, and `-q` prints only that line. See [Commands](docs/cli.md).

## Documentation

- [Getting started](docs/getting-started.md)
- [Artifacts](docs/artifacts.md): the Python helper
- [Run format](docs/run-format.md): the run record, fingerprint rules, and export
- [The manifest](docs/manifest.md): versions 1 and 2, parameters, migration
- [Compute configuration](docs/configuration.md): layers, targets, validation
- [Running a producer](docs/running.md): the local pipeline, states, locks, cancel
- [Remote hosts](docs/remote.md): ssh targets, code shipping, data mappings, locks, troubleshooting
- [Experiments](docs/experiments.md): sweeps, resume, budget, compare, aggregate, export to acadus-kb
- [Commands](docs/cli.md)
- [MCP server](docs/mcp.md): tools for Claude Code, Codex, and other clients
- [Architecture](docs/architecture.md): the planned layers and the run record
- [Contributing](CONTRIBUTING.md) and the [changelog](CHANGELOG.md)

## License

MIT. See [LICENSE](LICENSE).
