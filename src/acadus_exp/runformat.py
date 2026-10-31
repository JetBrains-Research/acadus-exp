"""Run record v2 and the `acadus-run/2` export: the reference implementation.

`docs/run-format.md` is the specification. This module reads version 1 and 2
records, writes version 2 atomically, validates lifecycle transitions, and builds
exports with the refusals of the plugin's `RunExportService`.
"""
from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass, field, fields
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from importlib import resources
from pathlib import Path

from .fingerprint import ArtifactDecl, normalize_commit
from .interfaces import JobState

SCHEMA_VERSION = 2
EXPORT_FORMAT = "acadus-run/2"
MAX_EXPORT_BYTES = 1_000_000
RUNNERS = ("acadus-exp", "built-in")
# One definition of the states: `interfaces.JobState`. The lifecycle values of a record are its values.
# `TERMINAL` leaves out `lost`, which a later status file can still move to a final state.
STATES = tuple(s.value for s in JobState)
TERMINAL = tuple(s.value for s in JobState if s.terminal and s is not JobState.LOST)
TRANSITIONS = {
    "queued": ("running", "failed", "cancelled", "lost"),
    "running": ("finished", "failed", "cancelled", "lost"),
    "lost": ("finished", "failed", "cancelled"),
    "finished": (),
    "failed": (),
    "cancelled": (),
}
NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:+-]{0,127}$")
_DRIVE = re.compile(r"^[A-Za-z]:")


class RecordError(Exception):
    """A record that cannot be read, or a change the lifecycle does not allow."""


class TransitionError(RecordError):
    pass


class ExportRefused(Exception):
    """A run that cannot be exported. `code` is stable; `str(self)` says why and what to do."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# Time and ids ------------------------------------------------------------------------------

def iso(at: datetime | None = None) -> str:
    """UTC time as `2026-10-31T12:00:00.123Z`, to the millisecond."""
    at = (at or datetime.now(timezone.utc)).astimezone(timezone.utc)
    return at.strftime("%Y-%m-%dT%H:%M:%S.") + f"{at.microsecond // 1000:03d}Z"


def parse_iso(text: str) -> datetime:
    """An ISO-8601 instant as `Instant.toString()` or `iso()` write it (fraction optional, `Z`)."""
    t = text.strip()
    if t.endswith("Z"):
        t = t[:-1] + "+00:00"
    m = re.match(r"^(.*T\d\d:\d\d:\d\d)\.(\d+)(.*)$", t)
    if m:
        t = f"{m.group(1)}.{(m.group(2) + '000000')[:6]}{m.group(3)}"
    d = datetime.fromisoformat(t)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def run_stamp(at: datetime) -> str:
    at = at.astimezone(timezone.utc)
    return at.strftime("%Y-%m-%dT%H-%M-%S-") + f"{at.microsecond // 1000:03d}"


def reserve_run_id(runs_dir: str | os.PathLike, producer_id: str, at: datetime | None = None) -> str:
    """`<producer id>-<UTC time to the millisecond>`, with `-2`, `-3`, ... when that name is taken.
    The empty `<id>.json` this creates is the claim on the name; the record overwrites it."""
    runs = Path(runs_dir)
    runs.mkdir(parents=True, exist_ok=True)
    base = f"{producer_id}-{run_stamp(at or datetime.now(timezone.utc))}"
    candidate, n = base, 2
    while True:
        try:
            with open(runs / f"{candidate}.json", "x"):
                return candidate
        except FileExistsError:
            candidate = f"{base}-{n}"
            n += 1


# The record --------------------------------------------------------------------------------

@dataclass
class RunRecord:
    """Run record v2. Field names are the JSON keys. `extra` keeps keys this version does not know."""
    run_id: str
    producer_id: str
    schema_version: int = SCHEMA_VERSION
    runner: str = "acadus-exp"
    state: str = "queued"
    state_history: list[dict] = field(default_factory=list)
    timestamp: str | None = None
    # v1 fields
    script: str | None = None
    inputs: list[str] = field(default_factory=list)
    artifacts: list[ArtifactDecl] = field(default_factory=list)
    exit_code: int | None = None
    env_signature: dict | None = None
    duration_ms: int | None = None
    stdout_file: str | None = None
    stderr_file: str | None = None
    timed_out: bool = False
    cancelled: bool = False
    inputs_hash: str | None = None
    outputs_hash: dict[str, str] = field(default_factory=dict)
    produced_at_commit: str | None = None
    produced_at: str | None = None
    produced_dirty: bool = False
    in_git: bool = True
    repo_root: str | None = None
    tests: list[dict] = field(default_factory=list)
    # v2 fields
    fingerprint_version: int = 2
    target: dict | None = None
    job_id: str | None = None
    command: list[str] | None = None
    cwd: str | None = None
    host_name: str | None = None
    params: dict | None = None
    seed: int | None = None
    experiment_id: str | None = None
    environment_identity: dict | None = None
    stdout_hash: str | None = None
    stderr_hash: str | None = None
    patch_hash: str | None = None
    started_at: str | None = None
    ended_at: str | None = None
    scheduler_state: str | None = None
    extra: dict = field(default_factory=dict, repr=False)
    read_version: int = field(default=2, repr=False, compare=False)

    # Lifecycle ------------------------------------------------------------------------

    @classmethod
    def new(cls, run_id: str, producer_id: str, runner: str = "acadus-exp", at: str | None = None, **kw) -> RunRecord:
        """A record in `queued`, whose history and `timestamp` start at `at` (now when None)."""
        at = at or iso()
        return cls(run_id=run_id, producer_id=producer_id, runner=runner, state="queued",
                   state_history=[{"state": "queued", "at": at}], timestamp=at, **kw)

    def transition(self, state: str, at: str | None = None, **changes) -> RunRecord:
        """Moves to `state`, appends to `state_history`, and sets what the state implies: `started_at`
        for `running`, `ended_at` for a terminal state, `cancelled` for `cancelled`, and `duration_ms`
        when both times are known. `changes` sets other fields (for example `exit_code`) first.
        Raises `TransitionError`, leaving the record unchanged, for a move the table does not allow."""
        if state not in STATES:
            raise TransitionError(f"{state!r} is not a run state ({', '.join(STATES)})")
        if state not in TRANSITIONS[self.state]:
            allowed = ", ".join(TRANSITIONS[self.state]) or "none, it is final"
            raise TransitionError(f"a run in state {self.state!r} cannot move to {state!r} (allowed: {allowed})")
        at = at or iso()
        unknown = [k for k in changes if k not in _FIELD_NAMES]
        if unknown:
            raise TransitionError(f"unknown record field {unknown[0]!r}")
        candidate = {k: getattr(self, k) for k in ("exit_code", "timed_out", "cancelled")}
        candidate.update({k: v for k, v in changes.items() if k in candidate})
        if state == "finished" and (candidate["exit_code"] not in (None, 0) or candidate["timed_out"] or candidate["cancelled"]):
            raise TransitionError("a finished run has exit code 0 and is neither timed out nor cancelled")
        if state == "failed" and candidate["exit_code"] == 0 and not candidate["timed_out"]:
            raise TransitionError("a failed run has a nonzero exit code, timed out, or never started")
        for k, v in changes.items():
            setattr(self, k, v)
        self.state = state
        self.state_history = [*self.state_history, {"state": state, "at": at}]
        if state == "running" and self.started_at is None:
            self.started_at = at
        if state == "cancelled":
            self.cancelled = True
        if state in TERMINAL:
            self.ended_at = at
            if self.started_at and self.duration_ms is None:
                self.duration_ms = max(0, int((parse_iso(at) - parse_iso(self.started_at)).total_seconds() * 1000))
        return self

    # Serialisation --------------------------------------------------------------------

    def to_dict(self) -> dict:
        """The v2 JSON object. Absent optional values are left out; the booleans, lists, and maps of v1
        are always written."""
        d: dict = {"schema_version": SCHEMA_VERSION, "run_id": self.run_id, "producer_id": self.producer_id,
                   "runner": self.runner, "state": self.state, "state_history": list(self.state_history),
                   "timestamp": self.timestamp}
        for name in ("script",):
            if getattr(self, name) is not None:
                d[name] = getattr(self, name)
        d["inputs"] = list(self.inputs)
        d["artifacts"] = [a.to_dict() for a in self.artifacts]
        for name in ("exit_code", "env_signature", "duration_ms", "stdout_file", "stderr_file"):
            if getattr(self, name) is not None:
                d[name] = getattr(self, name)
        d["timed_out"] = self.timed_out
        d["cancelled"] = self.cancelled
        for name in ("inputs_hash",):
            if getattr(self, name) is not None:
                d[name] = getattr(self, name)
        d["outputs_hash"] = dict(self.outputs_hash)
        for name in ("produced_at_commit", "produced_at"):
            if getattr(self, name) is not None:
                d[name] = getattr(self, name)
        d["produced_dirty"] = self.produced_dirty
        d["in_git"] = self.in_git
        if self.repo_root is not None:
            d["repo_root"] = self.repo_root
        d["tests"] = [dict(t) for t in self.tests]
        d["fingerprint_version"] = self.fingerprint_version
        for name in ("target", "job_id", "command", "cwd", "host_name", "params", "seed", "experiment_id",
                     "environment_identity", "stdout_hash", "stderr_hash", "patch_hash", "started_at", "ended_at", "scheduler_state"):
            if getattr(self, name) is not None:
                d[name] = getattr(self, name)
        for k, v in self.extra.items():
            d.setdefault(k, v)
        return d

    def check(self) -> None:
        """Validates `to_dict()` against the schema. Raises `RecordError` with the first problem."""
        problems = schema_problems(self.to_dict(), "run-record-2.schema.json")
        if problems:
            raise RecordError(problems[0])


_FIELD_NAMES = {f.name for f in fields(RunRecord)} - {"extra", "read_version"}


_STAMP_MS = re.compile(r"-(\d{4}-\d\d-\d\d)T(\d\d)-(\d\d)-(\d\d)-(\d{3})(?:-\d+)?$")
_STAMP_S = re.compile(r"-(\d{4}-\d\d-\d\d)T(\d\d)-(\d\d)-(\d\d)(?:-\d+)?$")


def _time_from_run_id(run_id: str) -> str | None:
    """The UTC time in a run id (`<producer>-2026-10-30T09-15-00-123`, with an optional `-2` suffix, or
    without the milliseconds as the old Python helper named its files), as an ISO instant."""
    m = _STAMP_MS.search(run_id)
    if m:
        return f"{m.group(1)}T{m.group(2)}:{m.group(3)}:{m.group(4)}.{m.group(5)}Z"
    m = _STAMP_S.search(run_id)
    return f"{m.group(1)}T{m.group(2)}:{m.group(3)}:{m.group(4)}.000Z" if m else None


def _derived_state(d: dict) -> str:
    if d.get("cancelled"):
        return "cancelled"
    if d.get("timed_out") or d.get("exit_code", 0) != 0:
        return "failed"
    return "finished"


def _identity_from_signature(sig: dict | None) -> dict | None:
    if not isinstance(sig, dict):
        return None
    pairs = []
    if sig.get("deps_hash"):
        pairs.append(f"lock={sig['deps_hash']}")
    if sig.get("python_version"):
        pairs.append(f"python={sig['python_version']}")
    return {"kind": "bare", "identity": ";".join(pairs)} if pairs else None


def record_from_dict(d: dict, file_id: str | None = None) -> RunRecord:
    """Reads a version 1 or version 2 record. A record with no `schema_version` is version 1 and
    gets the defaults of `docs/run-format.md`, "Reading a version 1 record". Raises `RecordError`."""
    if not isinstance(d, dict):
        raise RecordError("a run record is a JSON object")
    version = d.get("schema_version", 1)
    if version not in (1, 2) or isinstance(version, bool):
        raise RecordError(f"unsupported schema_version {version!r}")
    run_id = d.get("run_id") or file_id
    if not isinstance(run_id, str) or not run_id:
        raise RecordError("the record has no run_id and no file name to stand in for it")
    if not isinstance(d.get("producer_id"), str):
        raise RecordError("the record has no producer_id")
    known = _FIELD_NAMES
    extra = {k: v for k, v in d.items() if k not in known and k != "schema_version"}
    try:
        artifacts = [ArtifactDecl.from_dict(a) for a in d.get("artifacts") or []]
    except (KeyError, TypeError) as e:
        raise RecordError(f"bad artifact declaration: {e}") from e
    rec = RunRecord(run_id=run_id, producer_id=d["producer_id"], artifacts=artifacts, extra=extra, read_version=version)
    simple = [f for f in _FIELD_NAMES if f not in ("run_id", "producer_id", "artifacts", "state_history")]
    for name in simple:
        if name in d and d[name] is not None:
            setattr(rec, name, d[name])
    if version == 2:
        for required in ("runner", "state", "state_history", "timestamp"):
            if required not in d:
                raise RecordError(f"a version 2 record needs {required!r}")
        rec.state_history = [dict(s) for s in d["state_history"]]
        rec.fingerprint_version = d.get("fingerprint_version", 2)
        if rec.state not in STATES:
            raise RecordError(f"{rec.state!r} is not a run state")
        return rec
    # version 1: defaults
    rec.runner = "built-in"
    rec.fingerprint_version = 1
    rec.exit_code = d.get("exit_code", 0)
    rec.state = _derived_state({**d, "exit_code": rec.exit_code})
    started = d.get("timestamp") or _time_from_run_id(run_id)
    rec.timestamp = started
    rec.started_at = started
    if started and d.get("duration_ms") is not None:
        try:
            rec.ended_at = iso(parse_iso(started) + timedelta(milliseconds=d["duration_ms"]))
        except ValueError:
            rec.ended_at = None
    rec.state_history = [{"state": rec.state, "at": rec.ended_at or started}] if (rec.ended_at or started) else []
    rec.environment_identity = _identity_from_signature(d.get("env_signature"))
    rec.schema_version = SCHEMA_VERSION
    return rec


def read_record(path: str | os.PathLike) -> RunRecord:
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise RecordError(f"{p}: cannot read the run record: {e}") from e
    return record_from_dict(data, p.stem)


def atomic_write(path: str | os.PathLike, text: str) -> None:
    """Writes `text` next to `path` and renames it over `path`, so a reader sees the old file or the new one."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{p.name}.", suffix=".tmp", dir=p.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, p)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def write_record(path: str | os.PathLike, record: RunRecord) -> None:
    atomic_write(path, json.dumps(record.to_dict(), indent=2, ensure_ascii=False) + "\n")


# Schemas -----------------------------------------------------------------------------------

@lru_cache(maxsize=None)
def load_schema(name: str) -> dict:
    return json.loads(resources.files("acadus_exp").joinpath("schema", name).read_text(encoding="utf-8"))


def schema_problems(instance, schema_name: str) -> list[str]:
    import jsonschema
    validator = jsonschema.Draft202012Validator(load_schema(schema_name))
    out = []
    for e in sorted(validator.iter_errors(instance), key=lambda e: list(map(str, e.absolute_path))):
        where = ".".join(str(p) for p in e.absolute_path) or "(root)"
        out.append(f"{where}: {e.message}")
    return out


# The export --------------------------------------------------------------------------------

def project_name(raw: str) -> str:
    """`RunExportService.projectName`: characters outside `A-Za-z0-9._:+-` become `-`, leading characters
    that are not letters or digits are dropped, at most 128 characters, `project` when nothing is left."""
    cleaned = re.sub(r"[^A-Za-z0-9._:+-]", "-", raw.strip()).lstrip(".:_+-")[:128]
    return cleaned or "project"


def _require_name(code: str, what: str, value: str) -> None:
    if not NAME.match(value):
        raise ExportRefused(code, f"The {what} '{value}' is not allowed in an export (1 to 128 letters, digits, and . _ : + -, starting with a letter or digit).")


def _relative(what: str, path: str) -> str:
    p = path.replace("\\", "/")
    if not p.strip() or len(p) > 500:
        raise ExportRefused("path-invalid", f"The {what} '{path}' is empty or longer than 500 characters.")
    if p.startswith("/") or _DRIVE.search(p):
        raise ExportRefused("path-absolute", f"The {what} '{path}' is an absolute path. An export holds paths relative to the project root, so a script or output outside the project cannot be exported.")
    if ".." in p.split("/"):
        raise ExportRefused("path-escapes", f"The {what} '{path}' leaves the project with '..'.")
    return p


def build_export(record: RunRecord, project: str, file_id: str | None = None, root: str | os.PathLike | None = None,
                 implementation_records: list[dict] | None = None) -> dict:
    """The `acadus-run/2` object for `record`. With `root`, the project folder, the export gains `run.implementation` when a
    `done` implementation record is behind the producer (`implementations.find_for_run`; `implementation_records` is the list to look in,
    read from the folder when None). Raises `ExportRefused`, whose `code` is one of
    `invalid-name`, `not-finished`, `no-fingerprint`, `inputs-hash-too-long`, `path-invalid`,
    `path-absolute`, `path-escapes`, `too-many-artifacts`, `too-many-inputs`, `no-script`,
    `no-commit-clean-tree`, `bad-commit`, `too-many-tests`. The checks run in that order, per item."""
    run_id = record.run_id or file_id or ""
    _require_name("invalid-name", "project", project_name(project))
    _require_name("invalid-name", "run id", run_id)
    _require_name("invalid-name", "producer id", record.producer_id)
    if record.state not in TERMINAL:
        raise ExportRefused("not-finished", f"Run '{run_id}' is {record.state}; only a finished, failed, or cancelled run can be exported.")
    inputs_hash = record.inputs_hash if (record.inputs_hash or "").strip() else None
    if not inputs_hash:
        raise ExportRefused("no-fingerprint", f"Run '{run_id}' has no fingerprint (it was recorded before runs kept one, or the hashes could not be computed). Run the producer again, then export that run.")
    if len(inputs_hash) > 256:
        raise ExportRefused("inputs-hash-too-long", f"Run '{run_id}' has an inputs hash longer than 256 characters.")
    artifacts = []
    for a in record.artifacts:
        _require_name("invalid-name", "artifact id", a.id)
        artifacts.append(ArtifactDecl(a.id, a.kind, _relative(f"artifact '{a.id}' path", a.path), a.selector, a.format))
    if len(artifacts) > 200:
        raise ExportRefused("too-many-artifacts", f"Run '{run_id}' declares {len(artifacts)} artifacts; the format allows 200.")
    if len(record.inputs) > 1000:
        raise ExportRefused("too-many-inputs", f"Run '{run_id}' declares {len(record.inputs)} inputs; the format allows 1000.")
    inputs = [_relative("input", p) for p in record.inputs]
    if not (record.script or "").strip():
        raise ExportRefused("no-script", f"Run '{run_id}' has no script recorded, so there is nothing to say about what ran. Run the producer again.")
    script = _relative("script", record.script)
    commit = None
    if record.in_git:
        if record.produced_at_commit is None:
            if not record.produced_dirty:
                raise ExportRefused("no-commit-clean-tree", f"Run '{run_id}' has no commit and a clean tree: commit the project once and run the producer again.")
        else:
            commit = normalize_commit(record.produced_at_commit)
            if commit is None:
                raise ExportRefused("bad-commit", f"Run '{run_id}' records '{record.produced_at_commit}' as its commit, which is not a full object id (40 or 64 lower-case hex characters).")
    if len(record.tests) > 100:
        raise ExportRefused("too-many-tests", f"The producer declares {len(record.tests)} tests entries; the format allows 100.")
    declared = {a.id for a in artifacts}
    repo = (record.repo_root or "").replace("\\", "/")
    repo = repo if repo and len(repo) <= 500 and not repo.startswith("/") and not _DRIVE.search(repo) and ".." not in repo.split("/") else None

    run: dict = {"run_id": run_id, "exit_code": record.exit_code or 0}
    if record.timestamp is not None:
        run["timestamp"] = record.timestamp
    if record.duration_ms is not None:
        run["duration_ms"] = record.duration_ms
    sig = record.env_signature or {}
    env = {k: sig[k] for k in ("python_version", "deps_hash") if sig.get(k)}
    if env:
        run["env_signature"] = env
    run.update({"timed_out": record.timed_out, "cancelled": record.cancelled, "in_git": record.in_git})
    if repo:
        run["repo"] = repo
    run["runner"] = record.runner
    run["state"] = record.state
    if record.experiment_id is not None:
        run["experiment_id"] = record.experiment_id
    ident = record.environment_identity
    if isinstance(ident, dict) and ident.get("kind") and ident.get("identity"):
        run["environment_identity"] = {"kind": ident["kind"], "identity": ident["identity"]}
    if record.target:
        run["target"] = target_summary(record.target)
    if record.params:
        run["params"] = record.params
    if record.seed is not None:
        run["seed"] = record.seed
    if root is not None and record.in_git and commit is not None:
        from . import implementations as impls
        behind = impls.find_for_run(Path(root), record.producer_id, commit, implementation_records)
        if behind is not None:
            run["implementation"] = impls.export_block(behind)

    fp: dict = {"producerId": record.producer_id, "inputsHash": inputs_hash,
                "outputsHash": {k: v for k, v in record.outputs_hash.items() if k in declared},
                "producedAtCommit": commit}
    if record.produced_at is not None:
        fp["producedAtIso"] = record.produced_at
    fp["producedDirty"] = record.produced_dirty
    fp["fingerprintVersion"] = record.fingerprint_version
    if record.patch_hash:
        fp["patchHash"] = record.patch_hash
    return {
        "format": EXPORT_FORMAT,
        "project": project_name(project),
        "producer": {"id": record.producer_id, "script": script, "inputs": inputs, "artifacts": [a.to_dict() for a in artifacts]},
        "run": run,
        "fingerprint": fp,
        "tests": [dict(t) for t in record.tests],
    }


def target_summary(target: dict) -> dict:
    """The target without host names, paths, images, or settings: its name and the kind of each part."""
    out = {}
    if target.get("name"):
        out["name"] = target["name"]
    for part in ("host", "scheduler", "environment"):
        sub = target.get(part)
        if isinstance(sub, dict) and sub.get("kind"):
            out[part] = {"kind": sub["kind"]}
    return out


def encode_export(export: dict) -> str:
    """The export as UTF-8 JSON text, four-space indent and a trailing newline as the plugin writes it."""
    return json.dumps(export, indent=4, ensure_ascii=False) + "\n"


def export_text(record: RunRecord, project: str, file_id: str | None = None, root: str | os.PathLike | None = None) -> str:
    """The export's text, refused with `too-large` over `MAX_EXPORT_BYTES` bytes."""
    export = build_export(record, project, file_id, root)
    text = encode_export(export)
    size = len(text.encode("utf-8"))
    if size > MAX_EXPORT_BYTES:
        raise ExportRefused("too-large", f"The export of run '{export['run']['run_id']}' is {size} bytes, over the {MAX_EXPORT_BYTES}-byte limit of the format.")
    return text


def write_export(record: RunRecord, project: str, exports_dir: str | os.PathLike, root: str | os.PathLike | None = None) -> Path:
    """Writes `<exports_dir>/<run id>.json` and returns its path."""
    text = export_text(record, project, root=root)
    path = Path(exports_dir) / f"{record.run_id}.json"
    atomic_write(path, text)
    return path
