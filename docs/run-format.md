# Run format

This page specifies run record version 2, its fingerprint rules, and the
`acadus-run/2` export. acadus-exp owns the format. The reference implementation
is `acadus_exp.runformat` (records, lifecycle, export) and `acadus_exp.fingerprint`
(hashes), and the Acadus plugin's built-in runner conforms to it through the
shared fixtures in `fixtures/run-format/`. The words "must" and "may" are used
in their RFC 2119 sense.

Two JSON Schemas ship with the package (draft 2020-12, unknown keys allowed):
`acadus_exp/schema/run-record-2.schema.json` and
`acadus_exp/schema/acadus-run-2.schema.json`.

## Overview

| Artifact | Where | Written by | Read by |
|---|---|---|---|
| Run record | `.acadus/runs/<run id>.json` | acadus-exp, the plugin's built-in runner | plugin, acadus-exp, `emit-manifest` |
| Logs | `.acadus/runs/<run id>.out`, `.err` | the runner | plugin |
| Export | `.acadus/exports/<run id>.json` | `acadus-exp export`, the plugin | acadus-kb |
| Host status | `<run dir>/status.json` on the host | the host helper | acadus-exp |

A record without `schema_version` is version 1, the format the plugin wrote
before this page existed. Every version 1 field keeps its name and meaning in
version 2.

## The run record

A record is one JSON object, written as UTF-8. Absent keys mean the "if absent"
column. A writer leaves a key out when it has no value, and a reader treats a
JSON `null` like an absent key. Unknown keys must be kept when a record is
rewritten. One exception to "leave a key out when it has no value": a version 2
record always carries the key `timestamp`, as `null` when there is no time, so a
writer that omits nulls must still emit it.

### Fields from version 1

| Field | Type | Required | Meaning | If absent |
|---|---|---|---|---|
| `producer_id` | string | yes | The producer's id in the manifest | none, the record is unreadable |
| `script` | string | no | The producer's script, relative to the project root. An absolute path means the script is outside the project | none |
| `inputs` | list of string | no | The producer's declared inputs and globs, as the manifest had them | `[]` |
| `artifacts` | list of artifact | no | The declared artifacts: `id`, `kind` (`figure` or `value`), `path`, and for a value `selector` and `format`, both optional | `[]` |
| `exit_code` | integer | no | The command's exit code. Left out while the run is `queued` or `running`, and when the command never started | v1 record: `0`. v2 record: none. An absent `exit_code` in a v2 record means the run never produced one; the default of 0 applies only to version 1 records |
| `env_signature` | object | no | `python_version`, `interpreter_path`, `deps_hash`, each optional. Kept for readers of version 1. A version 2 writer leaves out `interpreter_path`. It is not part of the fingerprint in version 2 | none |
| `timestamp` | string or null | yes in v2: the key must be present, and its value may be null | When the run was created: its id's time as an ISO-8601 UTC instant. In version 1 this was the start | v1 record: the time inside `run_id`, else none. A v2 record without the key is invalid |
| `duration_ms` | integer | no | Milliseconds from `started_at` to `ended_at` | none |
| `stdout_file`, `stderr_file` | string | no | File names (in `.acadus/runs/`) of the captured streams. Absent when the stream was empty | none |
| `timed_out` | boolean | no | The run was stopped for exceeding its time limit | `false` |
| `cancelled` | boolean | no | The run was stopped on request | `false` |
| `run_id` | string | yes | The record's stable id, see "Run ids" | the file name without `.json` |
| `inputs_hash` | string | no | The inputs hash right after the run, see "The inputs hash" | none. A record without it cannot be exported |
| `outputs_hash` | map of string | no | Artifact id to output hash, for the artifacts this run wrote | `{}` |
| `produced_at_commit` | string | no | The full `HEAD` object id of the repository holding the script (40 or 64 lower-case hex digits). Absent outside git and before the first commit | none |
| `produced_at` | string | no | When the fingerprint was taken, an ISO-8601 UTC instant | none |
| `produced_dirty` | boolean | no | The run used code that no commit holds, see "The dirty flag and the patch hash" | `false` |
| `in_git` | boolean | no | `false` when the project is not under git | `true` |
| `repo_root` | string | no | Where the repository that holds the script is, relative to the project root, when it is not the project root's own repository | none |
| `tests` | list of object | no | The producer's `tests` declaration when the run started: `{kb?, idea, version}` | `[]` |

### Fields added in version 2

| Field | Type | Required | Meaning | If absent |
|---|---|---|---|---|
| `schema_version` | integer | yes | `2` | the record is version 1 |
| `runner` | string | yes | `acadus-exp` or `built-in` | `built-in` (version 1 records) |
| `state` | string | yes | The lifecycle state, see "Lifecycle" | derived, see "Reading a version 1 record" |
| `state_history` | list of `{state, at}` | yes | Every state the run entered, oldest first, each with an ISO-8601 UTC instant. A version 2 writer always writes at least the first state | derived |
| `fingerprint_version` | integer | no | `1` or `2`: which rules produced `inputs_hash` | `2` in a version 2 record, `1` in a version 1 record |
| `target` | object | no | The resolved target: `name`, and `host`, `scheduler`, `environment`, each an object with a `kind` and the kind's settings (for example `{"kind": "ssh", "alias": "delftblue"}`). It holds no secrets: no keys, tokens, or passwords, and environment variable values are left out | none |
| `job_id` | string | no | The scheduler's id (a Slurm job id, `ARRAY_TASK` for a task of a job array, or the process id on a `direct` scheduler) | none |
| `scheduler_state` | string | no | The scheduler's own final state word for the job, set when the run ends: a Slurm state (`COMPLETED`, `FAILED`, `TIMEOUT`, `OUT_OF_MEMORY`, `CANCELLED`, `NODE_FAIL`, ...). Absent for `direct` runs and when the scheduler could not say | none |
| `command` | list of string | no | The argument vector that was run, after the environment wrapped it | none |
| `cwd` | string | no | The working directory on the host | none |
| `host_name` | string | no | The host's own name, as `hostname` reports it | none |
| `params` | object | no | The producer's resolved parameters. Absent and `{}` mean the same | none |
| `seed` | integer | no | The run's random seed | none |
| `experiment_id` | string | no | The experiment that started the run | none |
| `environment_identity` | object | no | `{kind, identity, details?}`, see "Environment identity" | none |
| `stdout_hash`, `stderr_hash` | string | no | Hash of each captured stream, see "Logs" | none |
| `patch_hash` | string | no | Hash of the dirty patch. Present exactly when `produced_dirty` is true and the patch could be computed | none |
| `started_at` | string | no | When the command started (the state became `running`) | none |
| `ended_at` | string | no | When the run reached `finished`, `failed`, or `cancelled` | none |

Hashes in a version 2 record are `sha256:` followed by 64 lower-case hex digits.

### Lifecycle

States: `queued` (accepted, not started), `running`, `finished` (exit code 0),
`failed` (nonzero exit code, a timeout, or a command that never started),
`cancelled` (stopped on request), `lost` (the host or job vanished and its
outcome is unknown).

| From | Allowed to |
|---|---|
| `queued` | `running`, `failed`, `cancelled`, `lost` |
| `running` | `finished`, `failed`, `cancelled`, `lost` |
| `lost` | `finished`, `failed`, `cancelled` (the status file turned up later) |
| `finished`, `failed`, `cancelled` | nothing |

A move to the state a run is already in is refused. A change to a record
appends to `state_history`, sets `started_at` on the first `running`, sets
`ended_at` and `duration_ms` on a terminal state, and sets `cancelled` on
`cancelled`. `finished` needs exit code 0 (or none), no timeout, and no
cancellation. `failed` needs a nonzero exit code, a timeout, or no exit code at
all (the command never started). `timed_out` runs end `failed`.

Only `finished`, `failed`, and `cancelled` runs have an `inputs_hash`
guaranteed, and only those can be exported.

A writer replaces the record atomically: it writes a temporary file in the same
folder and renames it over the record, so a reader sees the old file or the new
one.

### Run ids

A run id is `<producer id>-<UTC time>` where the time is
`yyyy-MM-dd'T'HH-mm-ss-SSS` (UTC, to the millisecond, no colons), for example
`train-2026-10-31T12-30-45-123`. If a run of any producer already claimed that
name, the runner appends `-2`, then `-3`, and so on. A runner claims a name by
creating the empty file `<run id>.json` in `.acadus/runs/` with an exclusive
create (it fails when the file exists), and the record overwrites that file
when the run ends. Readers skip empty `.json` files. The id is also the file
name, and `run_id` in the record equals it for every run written by version 1
runners of the plugin and by version 2 runners.

## Fingerprint rules

A fingerprint is the inputs hash plus the output hashes, the commit, and the
dirty flag. This section is the contract a second implementation reproduces
byte for byte.

### Conventions

- A hash is `sha256:` plus the lower-case hex SHA-256 digest of the bytes
  described.
- Text is UTF-8. A hashed path is the string as the manifest wrote it (explicit
  paths) or as `/`-separated project-relative text (glob matches).
- "Sorted" means sorted by UTF-16 code units, the order of Kotlin's
  `String.compareTo` and Java's `String.compareTo`. A character outside the
  Basic Multilingual Plane sorts by its surrogate pair, so U+1F600 sorts before
  U+FF5E. A Python implementation sorts with `s.encode("utf-16-be")` as the key.
- Files are read as bytes, in chunks of any size. Symbolic links to files are
  followed.
- The project root is the folder that holds `.acadus/`. All paths are relative
  to it.

### The inputs hash

The inputs hash is the SHA-256 of the concatenation of these byte sections, in
this order, with no separators between sections unless one is shown:

1. **Input files.** Build the set of paths:
   - each explicit input (an entry of `inputs` that contains none of `*`, `?`,
     `[`);
   - the producer's `script`, unless it is already in `inputs`;
   - each entry of `args` that does not start with `-` and names an existing
     file or folder under the project root;
   - each file under the project root whose path matches an input glob (an entry
     of `inputs` that contains `*`, `?`, or `[`).

   Remove duplicates and sort. For each path in order whose file exists and is
   a regular file (a folder or a missing path is skipped), add the UTF-8 bytes
   of the path, then the ASCII bytes of the file's hash (`sha256:...`).

   Glob matching uses `java.nio` `glob:` syntax on the file's `/`-separated
   path relative to the project root: `*` and `?` stay inside one path
   segment, `**` crosses `/`, `[abc]`, `[a-c]`, `[!a-c]` are classes, `{a,b}`
   alternates (no nesting), `\` escapes. A pattern such as `**/*.csv` needs at
   least one folder in front of the file name. The walk covers every regular
   file under the root, leaving out any file or folder named `.git`, `.hg`,
   `.svn`, `CVS`, `_svn`, `__pycache__`, `.DS_Store`, `vssver.scc`,
   `vssver2.scc`, ending in `~`, or ending in `.pyc`, `.pyo`, `.rbc`, `.yarb`.
   It does not enter symbolic links to folders. The glob patterns themselves are
   not hashed, only the files they match.

2. **Args.** If `args` is not empty, the UTF-8 bytes of the arguments joined by
   a NUL byte (`U+0000`). An empty list adds nothing.
3. **Env.** If the producer's `env` map is not empty, the UTF-8 bytes of
   `key=value` pairs, sorted by key, joined by a NUL byte.
4. **Environment.** The UTF-8 bytes of `NUL "environment:" kind ";" identity`
   (see "Environment identity"). This section replaces version 1's interpreter
   signature.
5. **Params.** If `params` is not empty: `NUL "params:"` and the canonical JSON
   of the map (see "Params and seed").
6. **Seed.** If a seed is present: `NUL "seed:"` and the seed in decimal.

The result is `sha256:` plus the digest. Sections 1 to 3 are version 1's
algorithm unchanged; section 4 takes the place of the final `envSignature`
section; sections 5 and 6 are new. With a version 1 signature string in place
of sections 4 to 6 the algorithm reproduces a version 1 hash, which is how the
fixtures check the parts that stayed.

### Environment identity

`environment_identity` replaces the interpreter's path, which belongs to one
machine. It is an object `{kind, identity, details?}`.

- `kind` is one of `bare`, `venv`, `uv`, `conda`, `modules`, `docker`,
  `podman`, `apptainer`.
- `identity` is a non-empty string with no machine-specific paths. It is
  opaque to the hash: two runs have the same environment when `kind` and
  `identity` are equal. The recommended form is `key=value` pairs sorted by
  key and joined by `;`:

  | Kind | Identity |
  |---|---|
  | `bare`, `venv`, `uv`, `conda` | `python=<version>`, and `lock=<hash of the lockfile or pip freeze>` when known, for example `lock=sha256:3f...;python=3.12.4` |
  | `modules` | `modules=<name/version,...>` sorted, then `python=<version>` |
  | `docker`, `podman`, `apptainer` | `image=<digest>`, for example `image=sha256:ab...`. A tag is not an identity: resolve it to a digest |

- `details` is informational (an interpreter path, an image tag, a lockfile
  name) and is never hashed or exported.

Only `kind` and `identity` enter the inputs hash, as
`NUL "environment:" kind ";" identity`. A version 2 inputs hash cannot be
computed without an environment identity. A runner that cannot determine one
uses `bare` with `python=unknown`, and the record says so in `details`.

### Params and seed

`params` is the producer's resolved parameters, a JSON object. Its canonical
JSON is a subset of RFC 8785 (JCS):

- No whitespace.
- Object keys sorted by UTF-16 code units, at every depth.
- Strings in double quotes with these escapes only: `\"`, `\\`, `\b`, `\t`,
  `\n`, `\f`, `\r`, and `\u00xx` (lower-case hex) for the other characters
  below U+0020. Everything else, including non-ASCII characters and `/`, is
  written as is.
- Numbers as ECMAScript prints them (`Number.prototype.toString`): `1.0` is
  `1`, `1e21` is `1e+21`, `1e-7` is `1e-7`, `0.1` is `0.1`. NaN and infinities
  are not allowed. Integers beyond 2^53 - 1 are not allowed; pass them as
  strings.
- `true`, `false`, `null` in lower case. Arrays keep their order.

Params in a different key order give the same hash. An empty map and an absent
`params` give the same hash. `seed` is an integer; seed `0` is a seed.

### Outputs hash

The outputs hash of one artifact is version 1's, so existing graph
fingerprints keep their meaning.

- A figure, or a value without a `selector`: the hash of the file's bytes.
- A value with a `selector`: the hash of the UTF-8 bytes of its formatted
  value (below).
- No hash when the file does not exist or is not a regular file, or when the
  selector finds nothing. The entry is left out of `outputs_hash`.

A run's `outputs_hash` holds only the artifacts the run wrote: a file whose
modification time (in milliseconds, truncated) is at or after the run's start
(`started_at` in milliseconds) is this run's. A file last modified earlier has
no entry.

**Where value artifacts are hashed.** The host helper hashes files only, and
reports a hash of the file's bytes for every artifact it finds written. For a
value artifact with a selector, the client hashes the formatted value after it
fetches the file, and compares the helper's file hash with the hash of the
fetched bytes. The reason is the format rules below: they follow Java's
`String.format`, which a stdlib-only helper on an old Python cannot be asked to
reproduce, and a value file is small, so fetching it costs nothing. Figures
and files without a selector are hashed on the host, and the hash is checked
after the fetch.

#### Selectors

The file is decoded as UTF-8 (invalid bytes become U+FFFD). The selector prefix
picks the extractor: `csv:` is the CSV selector, anything else is the JSON
selector.

**JSON selector.** Mirrors the plugin's `JsonSelector`. After trimming
whitespace, the selector starts with `$` or `json:`, and the rest is a
sequence of `.key` (a key runs up to the next `.` or `[`, and must not be
empty) and `[n]` (`n` an integer in the 32-bit range, with an optional sign).
`$` alone selects the root. The file is parsed as JSON; for a duplicate key
the last value wins. The value is:

- a string: its text, unquoted;
- a number: its literal text as written in the file (`0.50` stays `0.50`,
  `1E3` stays `1E3`);
- `true`, `false`, `null`: those words;
- an object or array: compact JSON (no whitespace, keys in file order, numbers
  as written, strings quoted with `"`, `\\`, `\n`, `\t`, `\r`, `\b` escaped
  and other control characters as `\u00xx`).

Nothing is found when the file is not JSON, the selector does not parse, a key
is missing, an index is negative or out of range, or a key is applied to an
array (or an index to an object).

**CSV selector.** Mirrors `CsvSelector`: `csv:col=<name or index>,row=<index or
last>`. Whitespace around the parts is trimmed; the last `col=` and `row=`
win. Split the text into lines at `\r\n`, `\n`, or `\r`, dropping lines that
are blank (only whitespace). The first remaining line is the header; the rest
are rows (no rows means nothing found). A line is split at commas that are
outside double quotes, and quote characters are removed from the fields
(there is no way to write a literal quote). `col` that parses as an integer is
a 0-based index; otherwise it names the header column, compared after
trimming and ignoring case (per-character Unicode case folding). `row` is
`last` (any case) or a 0-based index into the rows. The result is the cell
trimmed. A negative index, an index out of range, or a missing column finds
nothing. Trimming and "whitespace" follow Kotlin's `Char.isWhitespace` (Java
whitespace plus all Unicode space separators, including the no-break space).

#### Formats

A format turns the extracted text into the formatted value. With no format, or
when the text is not a number, the text is the value. A number is text that
Kotlin's `toDoubleOrNull()` accepts: optional surrounding whitespace (up to
U+0020), a sign, then `NaN`, `Infinity`, a decimal with optional exponent and
optional `f`/`F`/`d`/`D` suffix, or a hexadecimal float. The branches run in
this order, on the first that applies:

1. The format starts with `%`: it is a Java format string applied to the
   number as a `double`.
2. The format ends with `%`: drop the `%`, drop one leading `.`, and read the
   rest as a precision (an integer; 2 if it is not one). The value is the
   number times 100 (a double multiplication) formatted with `%.<p>f`, then
   `%`. So `.1%` gives `87.6%` for `0.8765`.
3. The format ends with `f`: drop the `f`, drop one leading `.`, read the rest
   as a precision (2 if it is not an integer), and format with `%.<p>f`.
4. Otherwise the format is a Java format string. `0.00` has no conversion, so
   it is literal text and the value is `0.00`.

Wherever Java's `String.format` throws, the extracted text is the value
(`%d` and `%x` on a double, an unknown conversion, a lone `%`, `%-f` with no
width, `%.f`, a second conversion with one argument). Formatting is done
under `Locale.ROOT` (a `.` decimal separator, `,` grouping).

The set this specification fixes is: literal text, `%%`, and
`%[flags][width][.precision]f` with the flags `-`, `+`, space, `0`, `,`, `(`,
under Java's rules. In particular **Java rounds half up on the shortest
decimal digits of the double**, not on its exact binary value: `1.005` with
`.2f` gives `1.01`, `0.125` gives `0.13`, `2.5` with `.0f` gives `3`, and
`-0.001` gives `-0.00`.

Outside the set, and refused by the reference with an error as soon as a number
is formatted (text that is not a number never reaches the format): the
conversions `%e`, `%E`, `%g`, `%G`, `%s`, `%S`, `%b`, `%B`, `%a`, `%A`, `%h`,
`%H`, `%n`, the date and time conversions (`%t`, `%T`), the `#` flag in any
conversion, the `<` flag, and argument indexes (`%1$f`). An implementation must
not format them even though Java does. Where Java throws within the set's syntax
(`%d`, `%x`, `%o`, `%c` on a double, unknown letters), the raw text stays, as
above.

The plugin's current
`String.format` call uses the default locale, which differs from `Locale.ROOT`
on a machine set to a locale that writes `,` as the decimal separator; the plugin
must pass `Locale.ROOT`.

### Logs

`stdout_hash` and `stderr_hash` are the hashes of the exact bytes the command
wrote to each stream, with no re-encoding and no line-ending change. An empty
stream has the hash of the empty byte string, and its `stdout_file` or
`stderr_file` is absent. The streams are separate; their interleaving is not
recorded.

### The dirty flag and the patch hash

`in_git`, `produced_at_commit`, and `produced_dirty` come from the repository
that holds the producer's script (`repo_root` names it when it is not the
project's own), by version 1's rule:

- `in_git` is false when `git rev-parse --show-toplevel` finds no work tree
  from the script's folder.
- The commit is `git rev-parse HEAD`, lower-cased, kept only when it is 40 or
  64 hex digits; absent before the first commit.
- The tree is dirty when `git status --porcelain=v1 --untracked-files=no` shows
  any line, or when one of the producer's own files is untracked, ignored, or
  changed: `git status --porcelain=v1 --untracked-files=all --ignored -- <own
  files>` shows a line. The own files are the script, the inputs (globs as
  `:(glob)` pathspecs), and the arguments that name existing files, each as a
  `:(literal)` pathspec relative to the repository root, left out when outside
  it. Every git call uses `--no-optional-locks`.

`patch_hash` is new. When the tree is dirty it is the SHA-256 over these bytes,
in order:

1. The standard output of
   `git -c core.quotepath=false -c diff.noprefix=false -c diff.mnemonicPrefix=false -c diff.renames=false diff --binary --full-index --no-ext-diff --no-textconv --no-color --no-renames HEAD --`
   run in the repository root. This is the staged and unstaged changes of
   tracked files. Before the first commit this section is empty.
2. For each untracked or ignored own file, in sorted order of its path
   relative to the repository root (a folder reported by git is expanded to its
   files): `NUL "untracked:"`, the path in UTF-8, `NUL`, and the file's hash.

A clean run has no `patch_hash`. When `git diff` fails (a nonzero exit, or git cannot run) the patch could not be computed and `patch_hash` is omitted even though the tree is dirty; empty output is a valid empty diff and is hashed. The diff covers staged and unstaged changes alike, so a change gives the same patch hash whether or not it is staged; a new file that is staged is tracked and appears in the diff, not in the untracked section. Binary diffs depend on git's zlib output, so a
patch hash that includes a binary change may differ between git builds.

### Differences from version 1

| Part | Version 1 | Version 2 |
|---|---|---|
| Interpreter in the inputs hash | `interpreter:<path>;version:<text>`, a machine path | `NUL "environment:" kind ";" identity`, no paths |
| Params, seed | not part of a run | after the environment section, in canonical JSON and decimal |
| Input files, args, env | as above | unchanged |
| Glob walk | the IDE's virtual file system, with the IDE's ignore setting | fixed ignore list, no symbolic-link folders, `/` separators |
| Outputs hash | as above | unchanged |
| Value formatting | `String.format` under the default locale | unchanged except `Locale.ROOT` |
| stdout and stderr | files only | files and hashes |
| Dirty flag | as above | unchanged, plus `patch_hash` |
| Record | the fields above | adds the version 2 fields; `fingerprint_version` tells the rules apart |
| Lifecycle | `exit_code`, `timed_out`, `cancelled` | six states and a history, with the three v1 fields kept |
| Export | `acadus-run/1` | `acadus-run/2`, a superset |

A version 2 reader must not recompute a record's `inputs_hash` with the version
2 rules when `fingerprint_version` is 1.

## Reading a version 1 record

A record without `schema_version` loads into the version 2 model with these
values, and a reader that rewrites it writes version 2 with them:

| Field | Value |
|---|---|
| `schema_version` | 2 in the model (the file said 1) |
| `run_id` | `run_id`, else the file name without `.json` |
| `runner` | `built-in` |
| `exit_code` | the record's, else 0 |
| `state` | `cancelled` if `cancelled`; else `failed` if `timed_out` or `exit_code` is not 0; else `finished` |
| `timestamp`, `started_at` | `timestamp`, else the UTC time inside the run id (with or without milliseconds), else none |
| `ended_at` | `timestamp` plus `duration_ms` when both exist |
| `state_history` | one entry, the derived state at `ended_at` (else `timestamp`) |
| `fingerprint_version` | 1 |
| `environment_identity` | `{kind: bare, identity: "lock=<deps_hash>;python=<python_version>"}` from `env_signature` (`deps_hash` is a hash of the installed packages, which is what `lock=` names for a bare environment), leaving out missing parts; none when there is no signature |
| `in_git`, `produced_dirty`, `timed_out`, `cancelled` | the record's, else `true`, `false`, `false`, `false` |
| every other new field | absent |

A record with an unsupported `schema_version`, no `producer_id`, or no run id
(no `run_id` and no file name) is unreadable and is skipped with a message.

## The host helper

`acadus_exp/helper/acadus_helper.py` is one file that uses only the Python
standard library and runs on Python 3.8 or later. acadus-exp copies it to a
remote host (or into a container) and runs it there; acadus-exp itself is never
installed on a host.

```sh
python3 acadus_helper.py --run-dir RUN_DIR [--cwd DIR] [--root DIR] \
    [--env K=V ...] [--artifact ID=PATH ...] [--timeout SECONDS] [--grace SECONDS] \
    [--detach] -- ARGV...
python3 acadus_helper.py --hash-files [--root DIR] [--since-ms N] PATH...
```

A run starts `ARGV` in its own process group with the given working directory
and the environment plus the `--env` additions. It writes `RUN_DIR/status.json`
atomically (temporary file in the same folder, `fsync`, rename) at every state
change, and captures the streams into `RUN_DIR/stdout.log` and
`RUN_DIR/stderr.log`.

| Key of `status.json` | Meaning |
|---|---|
| `helper` | `acadus-helper/1` |
| `state`, `state_history` | `running`, then `finished`, `failed`, or `cancelled`, each with an instant. A command that cannot start gives `failed` with exit code 127 and an `error` |
| `command`, `cwd` | what was run |
| `pid`, `helper_pid`, `started_at`, `started_at_ms` | set with `running` |
| `exit_code` | the command's; 128 plus N when killed by signal N (`signal` holds N) |
| `ended_at`, `duration_ms` | set on the final state |
| `timed_out`, `cancelled` | as in the record |
| `stdout_file`, `stderr_file`, `stdout_hash`, `stderr_hash`, `stdout_bytes`, `stderr_bytes` | the logs and their hashes |
| `file_hashes` | artifact id to the hash of the file's bytes, for each `--artifact` file modified at or after `started_at_ms` |
| `not_written` | artifact ids with no file or an older file |

SIGTERM and SIGINT send SIGTERM to the command's process group, wait `--grace`
seconds (default 10), send SIGKILL, and record `cancelled`. `--timeout` does the
same and records `failed` with `timed_out`. After the command ends the helper
sends SIGKILL to what is left of a cancelled group. `--detach` moves the helper into a new
session (double fork, standard streams on `/dev/null`) and prints `{"helper_pid": N}` before the
starting process exits, so the run survives it (not available on Windows). The pid is printed once `status.json` records `running` and the signal handlers are in place. `--hash-files` prints a JSON
object from each path to its hash, or null for a path that is not a regular
file (or, with `--since-ms`, was modified earlier). The hashes equal
`acadus_exp.fingerprint.hash_file`.

## The acadus-run/2 export

An export is one JSON file for one finished run, read by `acadus-kb ideation
result add`. It has every key of `acadus-run/1` under the same names, so
acadus-kb's mapping keeps working, and adds the keys in bold below. Readers
ignore keys they do not know. A file is at most 1,000,000 bytes (not 2^20).

```json
{
  "format": "acadus-run/2",
  "project": "my-paper",
  "producer": {"id": "train", "script": "scripts/train.py", "inputs": ["data/raw.csv"],
               "artifacts": [{"id": "acc", "kind": "value", "path": "res/m.json", "selector": "$.acc", "format": ".1%"}]},
  "run": {"run_id": "train-2026-10-31T10-00-00-001", "exit_code": 0, "timestamp": "...", "duration_ms": 8500,
          "timed_out": false, "cancelled": false, "in_git": true,
          "runner": "acadus-exp", "state": "finished", "experiment_id": "exp-lr-sweep",
          "environment_identity": {"kind": "apptainer", "identity": "image=sha256:..."},
          "target": {"name": "cluster", "host": {"kind": "ssh"}, "scheduler": {"kind": "slurm"}, "environment": {"kind": "apptainer"}},
          "params": {"lr": 0.1}, "seed": 7,
          "implementation": {"id": "impl-probe-k3x9q2", "plan": "plan-probe-m4n8r1", "idea": "idea-...-k3x5q2@2",
                             "base_commit": "0123...", "head_commit": "89ab..."}},
  "fingerprint": {"producerId": "train", "inputsHash": "sha256:...", "outputsHash": {"acc": "sha256:..."},
                  "producedAtCommit": "0123...", "producedAtIso": "...", "producedDirty": false,
                  "fingerprintVersion": 2},
  "tests": [{"idea": "idea-...-k3x5q2", "version": 2}]
}
```

### Mapping from the record

| Export key | From |
|---|---|
| `format` | `acadus-run/2` |
| `project` | the manifest's `project:`, else the project folder's name, cleaned: characters outside `A-Za-z0-9._:+-` become `-`, leading characters other than letters and digits are dropped, at most 128 characters, `project` if nothing is left |
| `producer.id`, `script`, `inputs`, `artifacts` | `producer_id`, `script`, `inputs`, `artifacts` (paths with `\` turned into `/`) |
| `run.run_id`, `timestamp`, `duration_ms`, `timed_out`, `cancelled`, `in_git` | the same fields (`run_id` falls back to the file name; `exit_code` to 0) |
| `run.exit_code` | `exit_code`, else 0 |
| `run.env_signature` | `env_signature` with only `python_version` and `deps_hash`, left out when both are missing |
| `run.repo` | `repo_root` with `\` turned into `/`; left out when empty, absolute, on a drive, longer than 500 characters, or holding `..` |
| **`run.runner`**, **`run.state`** | `runner`, `state` |
| **`run.experiment_id`**, **`run.seed`**, **`run.params`** | the same fields, when present (`params` also when not empty) |
| **`run.implementation`** | `{id, plan, idea, base_commit, head_commit}` of the newest `done` [implementation record](implementations.md) whose `producers` include the producer and whose `head_commit` is the run's commit or an ancestor of it. Left out when none matches, when the run is not in git, or when it has no commit. `idea` is `idea@version`, with `acadus-kb:<kb id>/` in front when the record names the knowledge base |
| **`run.environment_identity`** | `{kind, identity}` only, never `details` |
| **`run.target`** | `{name, host: {kind}, scheduler: {kind}, environment: {kind}}`, with no alias, host name, path, partition, image, or other setting |
| `fingerprint.producerId`, `inputsHash`, `producedAtIso`, `producedDirty` | `producer_id`, `inputs_hash`, `produced_at`, `produced_dirty` |
| `fingerprint.outputsHash` | `outputs_hash`, keeping only declared artifact ids |
| `fingerprint.producedAtCommit` | the normalised commit; `null` outside git or when dirty with no commit |
| **`fingerprint.fingerprintVersion`**, **`fingerprint.patchHash`** | `fingerprint_version`, `patch_hash` (left out when absent) |
| `tests` | `tests` |

`cwd`, `command`, `host_name`, `job_id`, `state_history`, `started_at`,
`ended_at`, `stdout_hash`, `stderr_hash`, and `target`'s settings stay in the
record. The export holds no host path and no host name.

### Refusals

`build_export` raises `ExportRefused` with a stable `code` at the first of these
checks that fails, in this order (the checks that apply to a list run per
item):

| Code | When |
|---|---|
| `invalid-name` | The project name (after cleaning), the run id, the producer id, or an artifact id is not 1 to 128 characters of `A-Za-z0-9._:+-` starting with a letter or digit |
| `not-finished` | The state is `queued`, `running`, or `lost` (new in version 2) |
| `no-fingerprint` | `inputs_hash` is absent or blank |
| `inputs-hash-too-long` | `inputs_hash` is over 256 characters |
| `path-invalid` | An artifact path, input, or the script is blank or over 500 characters |
| `path-absolute` | A path starts with `/` or a drive letter (a script or output outside the project is stored this way) |
| `path-escapes` | A path has a `..` segment |
| `too-many-artifacts` | More than 200 artifacts |
| `too-many-inputs` | More than 1000 inputs |
| `no-script` | No script is recorded |
| `no-commit-clean-tree` | `in_git` is true, there is no commit, and the tree is clean |
| `bad-commit` | `produced_at_commit` is not a full object id |
| `too-many-tests` | More than 100 `tests` entries |
| `too-large` | The encoded export is over 1,000,000 bytes |

Paths in the export are relative, use `/`, and have no `..` segment. The export
is UTF-8 JSON with a four-space indent and a trailing newline, and is written
atomically. Failed and cancelled runs are exportable: acadus-kb refuses to
record a failed run as a result unless told to.

## Conformance

`fixtures/run-format/` holds the cases both repositories run. Its `README.md`
describes the case formats. `acadus-exp`'s tests run every case against the
reference implementation and the host helper, and the plugin's tests run the
same files against its Kotlin code. For the rules that stayed from version 1,
`fixtures/run-format/kotlin-check/` compiles the plugin's own `JsonSelector` and
`CsvSelector` and the hashing logic of `FingerprintService` and compares them
with the fixtures' expected values.
