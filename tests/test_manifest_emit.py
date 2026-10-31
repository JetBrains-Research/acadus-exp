import json

import pytest
import yaml

from acadus_exp.manifest_emit import ManifestError, emit_manifest, merge_run_records


def write_run(root, name, **record):
    runs = root / ".acadus" / "runs"
    runs.mkdir(parents=True, exist_ok=True)
    (runs / name).write_text(json.dumps(record))


def load(root):
    return yaml.safe_load((root / ".acadus" / "manifest.yaml").read_text())


@pytest.fixture
def root(tmp_path):
    return tmp_path


def test_empty_project_gets_an_empty_manifest(root):
    emit_manifest(str(root))
    assert load(root) == {"version": 1, "producers": []}


def test_a_successful_record_adds_a_producer(root):
    write_run(root, "a.json", producer_id="train", script="s.py", inputs=["d.csv"],
              artifacts=[{"id": "f", "kind": "figure", "path": "f.png"}], exit_code=0)
    res = merge_run_records(str(root))
    assert load(root)["producers"] == [
        {"id": "train", "script": "s.py", "inputs": ["d.csv"], "artifacts": [{"id": "f", "kind": "figure", "path": "f.png"}]}]
    assert res["added"] == ["train"] and res["updated"] == [] and res["producers"] == 1


def test_failed_and_exitless_records_are_ignored(root):
    write_run(root, "a.json", producer_id="bad", script="s.py", exit_code=1)
    write_run(root, "b.json", producer_id="none", script="s.py")
    emit_manifest(str(root))
    assert load(root)["producers"] == []


def test_the_latest_record_per_producer_wins(root):
    write_run(root, "p-2026-01-01.json", producer_id="p", script="old.py", exit_code=0)
    write_run(root, "p-2026-02-01.json", producer_id="p", script="new.py", exit_code=0)
    emit_manifest(str(root))
    assert [p["script"] for p in load(root)["producers"]] == ["new.py"]


def test_existing_producer_keeps_manifest_only_fields(root):
    manifest = {"version": 1, "producers": [
        {"id": "train", "script": "old.py", "interpreter": ".venv/bin/python", "args": ["--fast"],
         "env": {"SEED": "1"}, "cwd": "src", "tests": [{"idea": "idea-x@1"}], "inputs": ["old"], "artifacts": []},
        {"id": "other", "script": "o.py"}]}
    (root / ".acadus").mkdir()
    (root / ".acadus" / "manifest.yaml").write_text(yaml.dump(manifest, sort_keys=False))
    write_run(root, "a.json", producer_id="train", script="new.py", inputs=["new"],
              artifacts=[{"id": "a", "kind": "value", "path": "r.json"}], exit_code=0)
    res = merge_run_records(str(root))
    train, other = load(root)["producers"]
    assert train["interpreter"] == ".venv/bin/python" and train["args"] == ["--fast"]
    assert train["env"] == {"SEED": "1"} and train["cwd"] == "src" and train["tests"] == [{"idea": "idea-x@1"}]
    assert train["script"] == "new.py" and train["inputs"] == ["new"] and train["artifacts"][0]["id"] == "a"
    assert other == {"id": "other", "script": "o.py"}
    assert res["updated"] == ["train"] and res["added"] == []


def test_new_producer_takes_tests_from_the_record_and_drops_nulls(root):
    write_run(root, "a.json", producer_id="p", script="s.py", exit_code=0,
              tests=[{"idea": "i@1", "note": None}, "junk", {"idea": "j@2"}])
    emit_manifest(str(root))
    assert load(root)["producers"][0]["tests"] == [{"idea": "i@1"}, {"idea": "j@2"}]


def test_malformed_and_unusual_records_are_skipped(root):
    runs = root / ".acadus" / "runs"
    runs.mkdir(parents=True)
    (runs / "bad.json").write_text("{not json")
    (runs / "list.json").write_text("[1, 2]")
    (runs / "binary.json").write_bytes(b"\xff\xfe\x00")
    (runs / "notes.txt").write_text("ignored")
    write_run(root, "noid.json", script="s.py", exit_code=0)
    write_run(root, "good.json", producer_id="ok", script="s.py", exit_code=0)
    emit_manifest(str(root))
    assert [p["id"] for p in load(root)["producers"]] == ["ok"]


def test_existing_version_is_kept(root):
    (root / ".acadus").mkdir()
    (root / ".acadus" / "manifest.yaml").write_text("version: 2\n")
    emit_manifest(str(root))
    assert load(root) == {"version": 2, "producers": []}


@pytest.mark.parametrize("text", ["[: not yaml", "- a\n- b\n", "producers: 3\n", "producers:\n  - script: x.py\n"])
def test_unmergeable_manifest_raises_manifest_error_and_is_left_alone(root, text):
    (root / ".acadus").mkdir()
    path = root / ".acadus" / "manifest.yaml"
    path.write_text(text)
    with pytest.raises(ManifestError):
        emit_manifest(str(root))
    assert path.read_text() == text


def test_default_root_is_the_working_directory(root, monkeypatch):
    monkeypatch.chdir(root)
    emit_manifest()
    assert (root / ".acadus" / "manifest.yaml").exists()


def test_artifact_records_flow_into_the_manifest(root, monkeypatch):
    from acadus_exp import artifact

    monkeypatch.setenv("ACADUS_PROJECT_ROOT", str(root))
    monkeypatch.setattr(artifact, "_get_env_signature", lambda: {})

    @artifact.run_context("train", inputs=["x"])
    def main():
        artifact.value("acc", "m.json", selector="$.acc")

    main()
    emit_manifest(str(root))
    [p] = load(root)["producers"]
    assert p["id"] == "train" and p["artifacts"][0]["selector"] == "$.acc"
