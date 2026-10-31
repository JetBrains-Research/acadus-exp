# Implementation records

An implementation record says what an agent built for a plan: on which branch, between which commits,
which producers it added or changed, and which checks it ended with. The Acadus plugin writes the record
when an implement job starts and updates it when the job ends, and commits it with the project. acadus-exp
only reads it. It uses the record to tell a run's export which implementation stands behind the run's
producer, so a result in acadus-kb can show which code tested an idea.

The file is `.acadus/implementations/<id>.json`, in git. Its format name is `acadus-implementation/1` and
its JSON Schema is `schema/implementation-1.schema.json`. Keys the format does not name are allowed and
ignored.

```json
{
  "format": "acadus-implementation/1",
  "id": "impl-trust-probe-k3x9q2",
  "plan": "plan-trust-probe-m4n8r1",
  "idea": {"idea": "idea-trust-calibration-probe-k3x9q2", "version": 2, "kb": "kb-0123456789abcdefghjkmnpqrs"},
  "agent": {"job_id": "job-20261031-001", "engine": "claude-cli", "model": "claude-opus-4"},
  "branch": "acadus/trust-probe",
  "base_commit": "0123456789abcdef0123456789abcdef01234567",
  "head_commit": "89abcdef0123456789abcdef0123456789abcdef",
  "producers": ["train"],
  "checks": [
    {"check": "manifest-valid", "status": "passed", "message": null},
    {"check": "producer-declares-tests", "status": "passed", "message": null},
    {"check": "smoke-run", "status": "passed", "message": "train-2026-10-31T10-00-00-001"}
  ],
  "suggestions": ["suggestion-k3x9q2"],
  "state": "done",
  "created_at": "2026-10-31T09:00:00Z",
  "ended_at": "2026-10-31T09:42:10Z"
}
```

## Fields

| Field | Type | Required | Meaning |
|---|---|---|---|
| `format` | string | yes | `acadus-implementation/1` |
| `id` | string | yes | `impl-<slug>-<6 characters>`: lower-case letters, digits, and `-`, then a 6-character suffix of lower-case letters and digits. The file name is `<id>.json` |
| `plan` | string | yes | The id of the plan in `.acadus/plans/` (1 to 128 characters of `A-Za-z0-9._:+-`, starting with a letter or digit) |
| `idea` | object | yes | The idea version the plan implements: `idea` (an id like `idea-<slug>-<6 characters>`), `version` (integer, 1 or more), and `kb` (optional, the id of the knowledge base, like `kb-<26 characters>`). The same shape as an entry of `tests` in the manifest |
| `agent` | object | yes | `job_id` (the agent job), `engine` (for example `claude-cli`), and `model` (a string or `null`) |
| `branch` | string | yes | The branch the agent worked on |
| `base_commit` | string | yes | The commit the branch started from: a full object id (40 or 64 lower-case hexadecimal characters) |
| `head_commit` | string or null | yes | The last commit of the work, a full object id. `null` until the work ends; required for `state: done` |
| `producers` | list of strings | yes | The producer ids the agent added or changed in the manifest |
| `checks` | list | yes | The definition-of-done checks, each `{check, status, message}`. `check` is a name (the plugin uses `manifest-valid`, `producer-declares-tests`, and `smoke-run`), `status` is `passed`, `failed`, or `skipped`, and `message` is a string or `null` |
| `suggestions` | list of strings | no | The ids of the proposals filed in the knowledge base from the job's summary |
| `state` | string | yes | `running`, `done`, `failed`, or `abandoned` |
| `created_at` | string | yes | When the job started, an ISO 8601 time |
| `ended_at` | string or null | yes | When the work ended; `null` while `state` is `running`; a time for `done` |

A record in state `running` has `head_commit: null` and `ended_at: null`. A `done` record has both. A
`failed` or `abandoned` record may have a head commit, and acadus-exp never uses it.

## Which implementation is behind a run

`acadus-exp export` and `acadus-exp experiment export` look for the implementation of each run's
producer. The match is the newest record that satisfies all of these:

1. `state` is `done`.
2. `producers` includes the run's producer id.
3. `head_commit` is the run's commit (`fingerprint.producedAtCommit`) or an ancestor of it, as
   `git merge-base --is-ancestor HEAD_COMMIT RUN_COMMIT` says in the project's repository. A merge commit
   counts: a branch merged into the run's history is an ancestor through the merge's second parent.

"Newest" is by `ended_at`, then `created_at`, then `id`, largest first. The newest record that fails
condition 3 does not hide an older one that passes. A head commit the repository does not know is skipped.

When no record matches, the export has no `run.implementation`. A run outside git, or one with no commit
(a dirty tree before the first commit), has none either. A dirty tree with a commit is matched on that
commit.

The export then holds, under `run`:

```json
"implementation": {"id": "impl-trust-probe-k3x9q2", "plan": "plan-trust-probe-m4n8r1",
                   "idea": "acadus-kb:kb-0123456789abcdefghjkmnpqrs/idea-trust-calibration-probe-k3x9q2@2",
                   "base_commit": "0123456789abcdef0123456789abcdef01234567",
                   "head_commit": "89abcdef0123456789abcdef0123456789abcdef"}
```

`idea` is `idea@version`, with the `acadus-kb:<kb id>/` prefix when the record names the knowledge base.
The commit range `base_commit..head_commit` is what acadus-kb shows as the code that tested the idea. The
checks, the agent, the branch, and the suggestions stay in the project. See [Run format](run-format.md).

## What the plugin writes

- At the start of an implement job, a record with `state: running`, `head_commit: null`, and
  `ended_at: null`, committed on the job's branch or kept untracked until the end.
- At the end, `head_commit` (the branch's tip after the agent's last commit), `producers`, `checks`,
  `state`, and `ended_at`, committed on the branch so the record travels with the code. The record's own
  commit comes after `head_commit`, so a run at a later commit still matches.
- `abandoned` when a person drops the job, so its commits never match a run.

The reader reports a file that fails the schema, or whose `id` differs from its file name, and skips it:
a bad record never blocks an export.
