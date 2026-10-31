# MCP server

`acadus-exp serve mcp` runs a Model Context Protocol server over one project, on stdio. Every tool calls the
command of the same name that the command line has and returns the JSON that command prints as its last line,
so an agent and a person see the same answers. The tools start and cancel runs on real machines, so the two that
do say in their descriptions that the agent confirms with the person first.

The server needs the `mcp` extra:

```sh
pip install 'acadus-exp[mcp]'
```

## Connecting a client

The fastest way for Claude Code and Codex is `acadus-exp agent install`, which registers the server with the
agent's own CLI. Run it inside the project:

```sh
acadus-exp agent install claude --scope local        # Claude Code, private to this directory
acadus-exp agent install claude --scope user         # Claude Code, every directory
acadus-exp agent install claude --scope project      # writes .mcp.json into the project
acadus-exp agent install codex                       # writes ~/.codex/config.toml
acadus-exp agent install claude --dry-run            # print the commands, run nothing
acadus-exp agent uninstall claude --scope local
```

The registered command carries the absolute project path (`--project`), so one registration serves one project;
give each project its own name with `--name`. `--scope project` commits that path into `.mcp.json`, so use it
only when the folder sits at the same place for everyone who shares it. By hand:

```sh
claude mcp add --scope local acadus-exp -- acadus-exp --project ~/research/my-project serve mcp
codex mcp add acadus-exp -- acadus-exp --project ~/research/my-project serve mcp
```

For any other client, the server entry is the command `acadus-exp --project /path/to/project serve mcp`, with
no other arguments. The project is fixed when the server starts; without one, the server stops with an error.

## Tools

| Tool | Arguments | Use it for |
|---|---|---|
| `doctor` | none | Versions, the project, the tools on `PATH`, the registry, and configuration problems |
| `manifest_check` | none | The producers in `.acadus/manifest.yaml` and its problems |
| `targets_list` | none | The merged targets, the layer of each key, and their problems |
| `targets_check` | `name` | Checks a target against this machine: the environment's tool, daemon, image, GPUs, the working directory |
| `run` | `producer`, `target`, `params`, `seed`, `timeout` | Starts a producer and returns its run id at once. Always detached. Writes |
| `status` | `run` | One run, or every run in progress; finalizes a run whose job ended |
| `logs` | `run`, `stream`, `offset`, `limit` | A page of stdout or stderr: `text` and `next_offset` |
| `cancel` | `run` | Stops a run in progress. Writes |
| `runs` | `producer`, `state`, `limit` | The run records, newest first |
| `export` | `run` | Writes the `acadus-run/2` export of a finished run and returns its path. Writes |
| `experiment_list` | none | The experiment files, their problems, planned runs, and state |
| `experiment_run` | `experiment`, `target`, `dry_run`, `rerun` | Starts an experiment in a background process and returns at once; with `dry_run` only lists the plan. Always detached. Writes |
| `experiment_status` | `experiment` | Counts, driver, stop reason, and each planned run with its run id |
| `experiment_cancel` | `experiment` | Stops starting runs and cancels those in progress. Writes |
| `experiment_compare` | `experiment`, `metrics` | Mean, sample standard deviation, min, max, and count per configuration and value artifact |
| `experiment_export` | `experiment`, `outcome`, `statement`, `allow_incomplete` | Writes the aggregate, the run exports, and the bundle, and returns the `acadus-kb ideation result add` command. Writes |

`run`, `cancel`, `export`, `experiment_run`, `experiment_cancel`, and `experiment_export` are marked as writes (the
MCP `readOnlyHint` is false for them). The descriptions of `run`, `cancel`, `experiment_run`, and
`experiment_cancel` tell the agent to confirm with the person first, naming the producer, the target, and the
parameters. A tool failure returns `{"status": "failure", "reason": ..., "code"?: ...}` as a normal result, with
the same codes as the command line (`unknown-producer`, `lock-held`, `run-not-found`, and so on).

`params` is an object of values by parameter name (strings, numbers, or booleans); the command line takes them
as `--param NAME=VALUE`. A producer's runs take turns, so `run` on a busy producer fails with `lock-held` and does
not wait.

### Experiments

`experiment_run` returns after the driver process has started (`detached: true`, `pid`); the sweep goes on
without the server. Call it with `dry_run` first to see how many runs it plans, and confirm that number, the
target, and the experiment with the person. Poll `experiment_status` until `state` is `complete` or
`incomplete` with a `stopped` reason. `experiment_export` returns `command`, the exact `acadus-kb ideation
result add` line; the outcome and the statement are the person's words, so pass `outcome` and `statement` only
when the person gave them. The tools return the JSON documented in [Commands](cli.md#experiment) and
[Experiments](experiments.md).

### Following a run

`run` returns `{"status": "success", "detached": true, "run_id": ...}`. The job goes on without the server,
and it survives the server's exit. Poll `status` with the run id until `state` is `finished`, `failed`,
`cancelled`, or `lost`. Read output with `logs`: the first call has `offset` 0, and each result's `next_offset`
is the `offset` of the next call. The default page is 20000 bytes and the largest is 200000. An empty `text`
with a run still in progress means no new output yet.

## Instructions

The server sends this text to the client when it connects:

```text
acadus-exp: runs a research project's experiments and records every run as provenance.

A project has a manifest (`.acadus/manifest.yaml`) that declares producers, each a script or command
with parameters and the artifacts it writes, and a compute configuration (`.acadus/compute.yaml`)
that names targets: where a producer runs (this machine or an ssh host), how it starts (direct), and
inside what (bare, venv, uv, conda, docker, podman). The project is fixed when this server starts.

Start with `doctor` and `manifest_check`, then `targets_list` and `targets_check` before a first run
on a target. `run` starts a producer and returns its run id at once; the run goes on without this
server. Follow it with `status` (every run in progress, or one run) and `logs` (read in pages with
`offset` and `limit`; pass the returned `next_offset` for the next page). `runs` lists the records,
newest first, and `export` writes the acadus-run/2 export of a finished run into `.acadus/exports/`.

An experiment is a sweep of one producer over parameters and seeds, declared in
`.acadus/experiments/<id>.yaml`. `experiment_list` shows them, `experiment_run` (with `dry_run` first) starts one
in the background, `experiment_status` and `experiment_compare` follow and compare it, and `experiment_export`
writes the run exports and returns the acadus-kb command that records one result citing every run.

`run`, `cancel`, `experiment_run`, and `experiment_cancel` start and stop work on a machine.
Confirm with the person before calling any of them, and name the producer or experiment, the target, and the
parameters. Every result has a `status`: `success`, `failure` with a `reason`, or `no-op`. A failed tool call returns that JSON; it does not raise.
```

## Notes

- The server prints nothing to stdout except the protocol. The commands it calls run in their quiet mode.
- `targets_check` for a container target may contact the image registry to see whether an image exists.
- Registering the server gives an agent the ability to start jobs on every target in the project's
  configuration, so the people who configure targets with GPUs or cluster accounts should say so before the
  server is registered for a project.
