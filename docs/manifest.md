# The manifest

`.acadus/manifest.yaml` declares the project's producers and their artifacts. Version 1 is
defined by the Acadus plugin. Version 2 is a superset that adds how a producer runs, its
parameters, and its default target. acadus-exp reads both into one model
(`acadus_exp.manifest`).

```yaml
version: 2          # 1 or 2
project: my-paper   # optional
producers: []
```

## Version 1 compatibility

The reader accepts what the plugin's parser accepts, with the same defaults and the same
problem messages. A malformed entry is skipped and reported, and the rest of the file still
loads:

- a producer that is not a map, or lacks `id` or `script`, is skipped;
- an artifact without `id`, with an invalid `kind`, or without `path` is skipped;
- a `tests` entry with a bad idea id, version, or knowledge base id is skipped, and at most 100 entries are used;
- a duplicate producer id (the later declaration wins) and a duplicate artifact id are reported;
- a version other than 1 or 2 is reported, and parsing goes on.

Optional fields have the plugin's defaults: `interpreter` is `project`, `inputs` accepts a
single string, and values in `env` are turned into strings. The reader reads the manifest
file only. It does not merge run records the way the plugin does.

The plugin reads version 1 only. It learns version 2 in a later task, so a manifest that has
been migrated is not valid for the current plugin. Run `acadus-exp manifest migrate` once the
plugin side is ready.

## Producer fields

Fields of version 1 keep their meaning: `id`, `script`, `interpreter`, `args`, `env`, `cwd`,
`inputs`, `artifacts`, `values`, and `tests` (see the plugin's manifest documentation).
Version 2 adds:

| Field | Type | Default | Meaning |
|---|---|---|---|
| `run` | map | none | How the producer runs; see below. Replaces `script` |
| `params` | map | `{}` | Declared parameters |
| `target` | string | none | Default target, a name from the [compute configuration](configuration.md) |
| `params_style` | `args`, `env`, or `both` | `both` | How parameters reach the command |

`script:` stays valid and means `run: {kind: python, script: ...}`, with `interpreter` and
`args` at the producer level. Giving both `script` and `run` is a problem. With `run`, the
fields `interpreter` and `args` go inside it; at the producer level they are a problem.

### The run block

`kind: python` takes `script` (required), `interpreter` (default `project`), and `args`:

```yaml
run: {kind: python, script: scripts/train.py, interpreter: .venv/bin/python, args: [--fast]}
```

`kind: command` takes exactly one of `argv` (a list) and `shell` (a string that runs with `bash -c`):

```yaml
run: {kind: command, argv: [./eval.sh, --full]}
run: {kind: command, shell: "make data && python prep.py"}
```

An unknown field in a run block is a problem, because a misspelled field would otherwise be
dropped without notice. Other kinds (from a runner plugin) are accepted when the registry
offers them, and their fields are kept as given.

### Parameters

```yaml
params:
  lr: {default: 0.1}                         # type float, from the default
  epochs: {default: 10, type: int}
  model: {default: small, choices: [small, large]}
  seed: 7                                    # a bare value is the default
  tag: {type: str}                           # no default: a value is required
```

A declaration has `default`, `type` (`int`, `float`, `str`, `bool`; inferred from the default,
`str` without one), `choices`, and `description`. Defaults and choices are checked against the
type when the manifest loads. YAML reads an unquoted `1` as an int, so quote a string default
that looks like a number.

`resolve_params(producer, overrides)` turns `--param name=value` strings into typed values.
Strings are coerced (`bool` accepts `true`, `false`, `yes`, `no`, `on`, `off`, `1`, `0`;
`int` and `float` reject text and non-finite numbers). An unknown name, a bad value, a value
outside `choices`, and a missing required value are all reported together. The result is sorted
by name, so the same input always gives the same command line.

### How parameters reach the command

`params_style: args` appends `--name value` after the producer's own arguments (as two
arguments, so a value with spaces stays one). `env` sets `ACADUS_PARAM_<NAME>` (upper-cased).
`both`, the default, does both. Booleans print as `true` and `false`.

`both` is the default because environment variables cannot break a script that ignores them,
and the artifact helper can record them. A script that does not parse arguments should set
`params_style: env`. For a `shell` command, the arguments become the shell string's positional
parameters (`"$@"`).

## Checking and migrating

```sh
acadus-exp manifest check            # problems as JSON, exit 1 when there are errors
acadus-exp manifest migrate --dry-run
acadus-exp manifest migrate
```

Migration changes the `version:` line from 1 to 2 and nothing else. Every version 1 field keeps
its meaning in version 2 and `script:` stays valid, so comments, key order, and layout stay as
they are, and the migration needs no round-trip YAML library. A file whose version line cannot
be found (for example a top-level flow mapping) is refused with a request to edit it by hand.

The JSON Schema for version 2 is `src/acadus_exp/schema/manifest-2.schema.json`.
