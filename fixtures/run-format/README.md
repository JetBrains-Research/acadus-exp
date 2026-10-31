# Run format fixtures

Cases for the run format in [`docs/run-format.md`](../../docs/run-format.md). The
acadus-exp tests run every case against the reference implementation
(`acadus_exp.fingerprint`, `acadus_exp.runformat`) and the host helper. The Acadus
plugin's tests are meant to run the same files against its Kotlin code. Every
file is JSON, UTF-8. A runner reads the files of one folder, builds the case, and
compares with `expect`.

`generate.py` rewrites the folders from the reference implementation (run it with
the acadus-exp environment). Hand-written fields are the inputs and the refusal
codes; computed fields are the expected values. `kotlin-check/` recomputes the
parts that version 1 defined with the plugin's own Kotlin code, see below.

## `fingerprint/*.json`

The hashes of one producer in one folder.

| Key | Meaning |
|---|---|
| `name`, `description` | Identification |
| `files` | Map from a project-relative path (`/` separators, may be unicode) to `{"text": "..."}` (UTF-8) or `{"base64": "..."}` (bytes). Create each file, with its parent folders. A file that is not listed does not exist |
| `dirs` | Folders to create, even when empty |
| `producer` | The manifest producer: `id`, `script`, `inputs`, `artifacts` (`id`, `kind`, `path`, optional `selector`, `format`), `args`, `env` |
| `environment_identity` | `{kind, identity, details?}` for the version 2 hash |
| `params`, `seed` | Present when the case has them. An absent key means none; `params: {}` and `seed: 0` are present |
| `legacy_env_signature` | The version 1 signature string for `inputs_hash_v1` |
| `run_started_ms`, `mtimes_ms` | Only in cases of the written-since rule: set each listed file's modification time to its value (epoch milliseconds) before computing `written` |
| `expect.input_paths` | The sorted, de-duplicated paths of the first section of the inputs hash, before skipping folders and missing files |
| `expect.inputs_hash` | The version 2 inputs hash |
| `expect.inputs_hash_v1` | The version 1 algorithm with `legacy_env_signature` as its last section |
| `expect.outputs_hash` | Artifact id to output hash, or `null` when there is none (file missing, selector finds nothing) |
| `expect.formatted_values` | Artifact id to the formatted value of each value artifact with a selector (`null` when none) |
| `expect.written`, `expect.outputs_hash_written` | With `run_started_ms`: the ids of the artifacts written since the start, and the outputs hash map for those |
| `expect.params_canonical` | The canonical JSON of `params` |

## `values.json`

`cases`: each has `content` (the file's text), `selector`, `format` (or null), the
`extracted` text (null when nothing is found), and the `expected` formatted
value (null when nothing is found). The formats listed are the supported set of
the specification. Cases named `unsupported-*` carry `"unsupported": true` and `expected: null`: a runner must raise an error for them, as the specification lists, and must not format them. Cases whose names end in `falls-back` are formats where Java's
`String.format` throws and the raw text stays.

## `canonical-json.json`

`cases`: `value` is JSON text and `canonical` the exact canonical JSON of the
parsed value.

## `git/*.json`

The git rules of the dirty flag and the patch hash. Build a folder from `files`;
if `git.init`, run `git init`, add the paths in `git.commit` (plus `.gitignore`
when `git.gitignore` is given, written before the commit) and commit; then write
`git.then_files`, then run `git add` on the paths in `git.stage` (a staged change). Inspect from `script` with `own_files` (the producer's script,
inputs, and file arguments, globs allowed) and compare `expect.in_git`,
`has_commit`, `dirty`, and `patch_hash` (null when clean). Commit ids differ
between runs, so the cases do not record them.

## `records/*.json`

`input` is a run record (version 1 or 2) and `file_id` the file name without
`.json`. Reading it gives `expect.loaded`, the record in the version 2 form
written back, and `expect.read_version`.

## `exports/*.json`

`record` is read as above, `project` is the project name, and `file_id` the file
name stem. Either `expect.export` is the exact `acadus-run/2` object, or
`expect.refused` is the reason code. A case with `pad_params_bytes` sets the
record's `params` to `{"pad": "x" * N}` before exporting; its export is over the
size limit.

## Compatibility with the Kotlin code

The values that version 1 defined (`input_paths`, `inputs_hash_v1`,
`outputs_hash`, `formatted_values`, and all of `values.json`) were recomputed
with the plugin's own Kotlin by `kotlin-check/run.sh`. It compiles the plugin's
`JsonSelector.kt` and `CsvSelector.kt` unchanged together with `Check.kt`, which
holds `FingerprintService.inputsHash` and `outputHash` with the IDE's virtual file
system replaced by `java.io`, and compares. Run it after changing a fixture; it
needs a JDK and the Kotlin compiler jars of a Gradle 9 distribution (see the
script). The version 2 sections, the canonical JSON, the git cases, records, and
exports have no Kotlin counterpart yet.
