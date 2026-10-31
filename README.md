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

Version 0.2.0 adds the first tracker adapter, MLflow, to the 0.1.0 feature set. Everything the plan lists for the run format, the local pipeline,
remote hosts, experiments, and the MLflow tracker is built. The Weights & Biases adapter is planned; the
[architecture](docs/architecture.md) page lists what is not built.

- Run format: run record v2, the fingerprint rules, the `acadus-run/2` export, JSON Schemas, a
  reference implementation, a host helper for remote machines, and fixtures that the Acadus plugin
  conforms to. See [Run format](docs/run-format.md).
- Commands: `doctor`, `emit-manifest`, `export`, `manifest check | migrate`, `targets list | show | check`,
  `run`, `status`, `logs`, `cancel`, `runs`, `experiment run | status | cancel | list | compare | aggregate | export`,
  `track push | status | import`, `serve mcp`, and `agent install | uninstall`. See [Commands](docs/cli.md).
- Targets: hosts `local` and `ssh`; schedulers `direct` and `slurm`; environments `bare`, `venv`, `uv`,
  `conda`, `modules`, `docker`, `podman`, and `apptainer`. A target named `local` exists without
  configuration. The [support matrix](docs/support.md) lists the combinations that were run against real machines.
- Runs: a run is a detached job whose state, log hashes, and output hashes come from the host helper, and
  it ends as a version 2 record. A job outlives the connection, and `status` from a new process finalizes it.
  See [Running a producer](docs/running.md).
- Remote runs: code shipping (`code: sync` of the tree at the run's commit plus the uncommitted changes,
  `clone`, `shared`), `data` mappings, hard-linked unchanged files, and only the declared artifacts coming
  back with hash checks. Slurm adds `sbatch` scripts, `squeue` and `sacct` states, and job arrays. See
  [Remote hosts](docs/remote.md).
- Experiments: sweeps of one producer over a parameter grid or list and seeds, with concurrency and budget
  limits, resume at the same commit, a comparison per configuration, an aggregate artifact with its own run
  record, and an export bundle with the exact `acadus-kb ideation result add` command. See
  [Experiments](docs/experiments.md).
- Trackers: an optional MLflow mirror (`pip install 'acadus-exp[mlflow]'`). A finished run becomes one MLflow run
  with provenance tags, parameters, and numeric values; a failure to reach MLflow is a warning, and `track push`
  retries it. See [Trackers](docs/trackers.md).
- Manifest versions 1 and 2, the three compute configuration layers, the extension interfaces with the
  registry, and the `python` and `command` runners.
- The MCP server `acadus-exp serve mcp` with the matching tools, and `acadus-exp agent install claude|codex`.
  See [MCP server](docs/mcp.md).
- The artifact helper `acadus_exp.artifact`, and a deprecated `acadus` import that forwards to it for projects
  that still import `acadus-provenance`'s package.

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
- [Support matrix](docs/support.md): the combinations tested on real machines
- [Experiments](docs/experiments.md): sweeps, resume, budget, compare, aggregate, export to acadus-kb
- [Commands](docs/cli.md)
- [MCP server](docs/mcp.md): tools for Claude Code, Codex, and other clients
- [Architecture](docs/architecture.md): the planned layers and the run record
- [Contributing](CONTRIBUTING.md) and the [changelog](CHANGELOG.md)

## License

MIT. See [LICENSE](LICENSE).
