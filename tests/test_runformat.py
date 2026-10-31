import json
import threading

import pytest
from _fixtures import cases, ids

from acadus_exp import runformat as rf
from acadus_exp.fingerprint import ArtifactDecl

RECORDS = cases("records")
EXPORTS = cases("exports")
BY_NAME = {c["name"]: c for c in EXPORTS}


@pytest.mark.parametrize("case", RECORDS, ids=ids(RECORDS))
def test_record_fixture(case):
    rec = rf.record_from_dict(case["input"], case["file_id"])
    assert rec.to_dict() == case["expect"]["loaded"]
    assert rec.read_version == case["expect"]["read_version"]
    rec.check()  # what is written validates against the schema


@pytest.mark.parametrize("case", EXPORTS, ids=ids(EXPORTS))
def test_export_fixture(case):
    rec = rf.record_from_dict(case["record"], case["file_id"])
    if "pad_params_bytes" in case:
        rec.params = {"pad": "x" * case["pad_params_bytes"]}
    if "refused" in case["expect"]:
        with pytest.raises(rf.ExportRefused) as e:
            rf.export_text(rec, case["project"])
        assert e.value.code == case["expect"]["refused"]
        assert str(e.value)
    else:
        export = rf.build_export(rec, case["project"], case["file_id"])
        assert export == case["expect"]["export"]
        assert rf.schema_problems(export, "acadus-run-2.schema.json") == []
        assert len(rf.export_text(rec, case["project"]).encode()) < rf.MAX_EXPORT_BYTES


def test_v1_defaults():
    rec = rf.record_from_dict({"producer_id": "p"}, "p-2026-01-01T00-00-00-000")
    d = rec.to_dict()
    assert (d["schema_version"], d["run_id"], d["runner"], d["state"], d["fingerprint_version"]) == (2, "p-2026-01-01T00-00-00-000", "built-in", "finished", 1)
    assert (d["exit_code"], d["in_git"], d["inputs"], d["outputs_hash"], d["timed_out"], d["cancelled"]) == (0, True, [], {}, False, False)
    assert "target" not in d and "environment_identity" not in d
    assert rec.read_version == 1


def test_v1_environment_identity_from_signature():
    rec = rf.record_from_dict({"producer_id": "p", "env_signature": {"python_version": "3.12.4", "deps_hash": "ab", "interpreter_path": "/x"}}, "p-1")
    assert rec.environment_identity == {"kind": "bare", "identity": "lock=ab;python=3.12.4"}
    assert rec.env_signature["interpreter_path"] == "/x"


def test_unknown_keys_survive_a_round_trip():
    rec = rf.record_from_dict({"producer_id": "p", "mystery": {"a": 1}}, "p-1")
    assert rec.to_dict()["mystery"] == {"a": 1}


@pytest.mark.parametrize("bad", [[], "x", {}, {"producer_id": 3}, {"producer_id": "p", "schema_version": 3},
                                 {"producer_id": "p", "schema_version": True}, {"producer_id": "p", "artifacts": [{"id": "a"}]},
                                 {"schema_version": 2, "run_id": "r", "producer_id": "p"}])
def test_malformed_records(bad):
    with pytest.raises(rf.RecordError):
        rf.record_from_dict(bad, None)


def test_v2_with_unknown_state_is_refused():
    d = {"schema_version": 2, "run_id": "r", "producer_id": "p", "runner": "built-in", "state": "weird", "state_history": [], "timestamp": "t"}
    with pytest.raises(rf.RecordError):
        rf.record_from_dict(d)


def test_read_record_errors(tmp_path):
    (tmp_path / "bad.json").write_text("{not json")
    with pytest.raises(rf.RecordError):
        rf.read_record(tmp_path / "bad.json")
    with pytest.raises(rf.RecordError):
        rf.read_record(tmp_path / "missing.json")
    (tmp_path / "empty.json").write_text("")  # a reserved run id nothing was written to
    with pytest.raises(rf.RecordError):
        rf.read_record(tmp_path / "empty.json")


def test_schema_rejects_bad_records():
    d = rf.RunRecord.new("r", "p").to_dict()
    assert rf.schema_problems(d, "run-record-2.schema.json") == []
    for patch in ({"state": "weird"}, {"runner": "other"}, {"inputs_hash": "md5:1"}, {"seed": "x"}, {"environment_identity": {"kind": "bare"}},
                  {"schema_version": 1}, {"outputs_hash": {"a": "nope"}}):
        assert rf.schema_problems({**d, **patch}, "run-record-2.schema.json"), patch
    assert rf.schema_problems({**d, "unknown_key": 1}, "run-record-2.schema.json") == []
    assert rf.schema_problems({k: v for k, v in d.items() if k != "runner"}, "run-record-2.schema.json")


# Lifecycle -----------------------------------------------------------------------------------

ALL = rf.STATES


@pytest.mark.parametrize("src", ALL)
@pytest.mark.parametrize("dst", ALL)
def test_transition_table(src, dst):
    rec = rf.RunRecord.new("r", "p", at="2026-10-31T10:00:00.000Z")
    rec.state = src
    allowed = dst in rf.TRANSITIONS[src]
    if not allowed:
        before = rec.to_dict()
        with pytest.raises(rf.TransitionError):
            rec.transition(dst)
        assert rec.to_dict() == before
        return
    rec.transition(dst, at="2026-10-31T10:00:05.000Z")
    assert rec.state == dst and rec.state_history[-1] == {"state": dst, "at": "2026-10-31T10:00:05.000Z"}


def test_full_lifecycle():
    rec = rf.RunRecord.new("r", "p", at="2026-10-31T10:00:00.000Z")
    rec.transition("running", at="2026-10-31T10:00:01.000Z")
    assert rec.started_at == "2026-10-31T10:00:01.000Z" and rec.ended_at is None
    rec.transition("finished", at="2026-10-31T10:00:03.500Z", exit_code=0)
    assert (rec.ended_at, rec.duration_ms, rec.exit_code) == ("2026-10-31T10:00:03.500Z", 2500, 0)
    assert [s["state"] for s in rec.state_history] == ["queued", "running", "finished"]
    with pytest.raises(rf.TransitionError):
        rec.transition("running")


def test_cancel_sets_the_flag_and_lost_can_recover():
    rec = rf.RunRecord.new("r", "p")
    rec.transition("running").transition("lost")
    assert rec.ended_at is None
    rec.transition("cancelled", exit_code=143)
    assert rec.cancelled and rec.ended_at


def test_consistency_of_outcome_and_exit_code():
    rec = rf.RunRecord.new("r", "p").transition("running")
    with pytest.raises(rf.TransitionError):
        rec.transition("finished", exit_code=1)
    with pytest.raises(rf.TransitionError):
        rec.transition("failed", exit_code=0)
    assert rec.state == "running" and rec.exit_code is None
    rec.transition("failed", exit_code=0, timed_out=True)
    assert rec.timed_out


def test_unknown_state_and_field():
    rec = rf.RunRecord.new("r", "p")
    with pytest.raises(rf.TransitionError):
        rec.transition("paused")
    with pytest.raises(rf.TransitionError):
        rec.transition("running", nope=1)


def test_queued_run_that_cannot_start_fails():
    rec = rf.RunRecord.new("r", "p").transition("failed", exit_code=127)
    assert rec.started_at is None and rec.duration_ms is None and rec.ended_at


# Files ---------------------------------------------------------------------------------------

def test_write_and_read_round_trip(tmp_path):
    rec = rf.record_from_dict(BY_NAME["v2-remote"]["record"])
    p = tmp_path / ".acadus" / "runs" / "r.json"
    rf.write_record(p, rec)
    assert rf.read_record(p).to_dict() == rec.to_dict()
    assert list(p.parent.glob(".*tmp")) == []  # no temp file left behind


def test_atomic_write_keeps_the_old_file_when_it_fails(tmp_path, monkeypatch):
    p = tmp_path / "r.json"
    p.write_text("old")
    monkeypatch.setattr(rf.os, "replace", lambda *a: (_ for _ in ()).throw(OSError("disk")))
    with pytest.raises(OSError):
        rf.atomic_write(p, "new")
    assert p.read_text() == "old"
    assert [x.name for x in tmp_path.iterdir()] == ["r.json"]


def test_reader_never_sees_a_partial_file(tmp_path):
    p = tmp_path / "r.json"
    rf.atomic_write(p, json.dumps({"n": 0}))
    stop = threading.Event()
    seen = []

    def read():
        while not stop.is_set():
            seen.append(json.loads(p.read_text()))

    t = threading.Thread(target=read)
    t.start()
    for i in range(1, 200):
        rf.atomic_write(p, json.dumps({"n": i, "pad": "x" * 10000}))
    stop.set()
    t.join()
    assert seen


def test_run_id_format_and_collisions(tmp_path):
    from datetime import datetime, timezone
    at = datetime(2026, 10, 31, 12, 30, 45, 123456, tzinfo=timezone.utc)
    runs = tmp_path / "runs"
    first = rf.reserve_run_id(runs, "train", at)
    assert first == "train-2026-10-31T12-30-45-123"
    assert rf.reserve_run_id(runs, "train", at) == first + "-2"
    assert rf.reserve_run_id(runs, "train", at) == first + "-3"
    assert rf.reserve_run_id(runs, "other", at) == "other-2026-10-31T12-30-45-123"
    assert (runs / f"{first}.json").stat().st_size == 0


def test_export_written_atomically(tmp_path):
    rec = rf.record_from_dict(BY_NAME["v2-remote"]["record"])
    path = rf.write_export(rec, "demo", tmp_path / "exports")
    assert path.name == f"{rec.run_id}.json"
    data = json.loads(path.read_text())
    assert data["format"] == "acadus-run/2"
    assert path.read_text().endswith("}\n")


def test_export_keeps_the_v1_names():
    rec = rf.record_from_dict(BY_NAME["v2-remote"]["record"])
    e = rf.build_export(rec, "demo")
    assert set(e) == {"format", "project", "producer", "run", "fingerprint", "tests"}
    assert {"run_id", "exit_code", "timestamp", "duration_ms", "timed_out", "cancelled", "in_git"} <= set(e["run"])
    assert {"producerId", "inputsHash", "outputsHash", "producedAtCommit", "producedAtIso", "producedDirty"} <= set(e["fingerprint"])
    assert "cwd" not in json.dumps(e) and "host_name" not in json.dumps(e) and "delftblue" not in json.dumps(e)


def test_export_target_summary_drops_private_parts():
    out = rf.target_summary({"name": "c", "host": {"kind": "ssh", "alias": "h"}, "scheduler": {"kind": "slurm", "partition": "x"}, "environment": {"kind": "docker", "image": "i"}, "workdir": "/p"})
    assert out == {"name": "c", "host": {"kind": "ssh"}, "scheduler": {"kind": "slurm"}, "environment": {"kind": "docker"}}


def test_project_name_rules():
    assert rf.project_name("My Proj") == "My-Proj"
    assert rf.project_name("...") == "project"
    assert rf.project_name("a" * 300) == "a" * 128


def test_artifact_decl_round_trip():
    d = {"id": "a", "kind": "value", "path": "p", "selector": "$.x", "format": ".2f"}
    assert ArtifactDecl.from_dict(d).to_dict() == d


def test_scheduler_state_is_an_optional_field_that_round_trips(tmp_path):
    rec = rf.RunRecord.new("p-2026-10-31T10-00-00-000", "p")
    assert "scheduler_state" not in rec.to_dict()
    rec.transition("running")
    rec.transition("failed", exit_code=137, scheduler_state="OUT_OF_MEMORY")
    rec.check()
    path = tmp_path / "p.json"
    rf.write_record(path, rec)
    assert json.loads(path.read_text())["scheduler_state"] == "OUT_OF_MEMORY"
    assert rf.read_record(path).scheduler_state == "OUT_OF_MEMORY"
