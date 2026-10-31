import json
import os

import pytest
from _fixtures import ROOT, cases, ids, materialize, setup_git

from acadus_exp import fingerprint as fp

FINGERPRINT = cases("fingerprint")
GIT = cases("git")
VALUES = json.loads((ROOT / "values.json").read_text(encoding="utf-8"))["cases"]
CANON = json.loads((ROOT / "canonical-json.json").read_text(encoding="utf-8"))["cases"]


@pytest.mark.parametrize("case", FINGERPRINT, ids=ids(FINGERPRINT))
def test_fingerprint_fixture(case, tmp_path):
    materialize(tmp_path, case["files"], case["dirs"])
    for rel, ms in case.get("mtimes_ms", {}).items():
        os.utime(tmp_path / rel, ns=(ms * 1_000_000, ms * 1_000_000))
    producer = fp.ProducerDecl.from_dict(case["producer"])
    expect = case["expect"]
    assert fp.input_paths(tmp_path, producer) == expect["input_paths"]
    assert fp.inputs_hash(tmp_path, producer, case["environment_identity"], case.get("params"), case.get("seed")) == expect["inputs_hash"]
    assert fp.inputs_hash(tmp_path, producer, legacy_env_signature=case["legacy_env_signature"]) == expect["inputs_hash_v1"]
    assert {a.id: fp.output_hash(tmp_path, a) for a in producer.artifacts} == expect["outputs_hash"]
    values = {a.id: fp.formatted_value(tmp_path, a) for a in producer.artifacts if a.kind == "value" and a.selector}
    assert values == expect["formatted_values"]
    if "run_started_ms" in case:
        assert [a.id for a in fp.written_since(tmp_path, producer.artifacts, case["run_started_ms"])] == expect["written"]
        assert fp.outputs_hash(tmp_path, producer.artifacts, case["run_started_ms"]) == expect["outputs_hash_written"]
    if "params" in case:
        assert fp.canonical_json(case["params"]) == expect["params_canonical"]


def test_fixture_pairs_that_must_agree_or_differ():
    by = {c["name"]: c["expect"]["inputs_hash"] for c in FINGERPRINT}
    assert by["params-a"] == by["params-b"]
    assert by["params-empty"] == by["seed-absent"]
    assert len({by["seed-present"], by["seed-zero"], by["seed-absent"]}) == 3
    assert by["params-a"] != by["seed-absent"]


@pytest.mark.parametrize("case", VALUES, ids=[c["name"] for c in VALUES])
def test_value_fixture(case):
    raw = fp.extract_value(case["content"], case["selector"])
    assert raw == case["extracted"]
    if case.get("unsupported"):
        with pytest.raises(fp.FingerprintError):
            fp.format_value(raw, case["format"])
        return
    assert (None if raw is None else fp.format_value(raw, case["format"])) == case["expected"]


@pytest.mark.parametrize("case", CANON, ids=[c["canonical"][:30] for c in CANON])
def test_canonical_json_fixture(case):
    assert fp.canonical_json(json.loads(case["value"])) == case["canonical"]


@pytest.mark.parametrize("case", GIT, ids=ids(GIT))
def test_git_fixture(case, tmp_path):
    setup_git(tmp_path, case)
    st = fp.inspect_git(tmp_path / case["script"], case["own_files"], tmp_path)
    expect = case["expect"]
    assert (st.in_git, st.commit is not None, st.dirty) == (expect["in_git"], expect["has_commit"], expect["dirty"])
    assert st.patch_hash == expect["patch_hash"]
    assert (st.patch_hash is not None) == st.dirty


# Edge cases ----------------------------------------------------------------------------------

def test_hash_file_reads_in_chunks(tmp_path):
    data = os.urandom(300_000)
    p = tmp_path / "big.bin"
    p.write_bytes(data)
    assert fp.hash_file(p, chunk=1000) == fp.hash_file(p) == fp.sha256_bytes(data)


def test_huge_file_is_hashed_without_reading_it_whole(tmp_path):
    p = tmp_path / "huge.bin"
    with open(p, "wb") as f:
        f.truncate(64 * 1024 * 1024)  # sparse, 64 MiB of zeros
    import hashlib
    expected = hashlib.sha256()
    for _ in range(64):
        expected.update(bytes(1024 * 1024))
    assert fp.hash_file(p) == "sha256:" + expected.hexdigest()


def test_symlinked_output_is_followed(tmp_path):
    (tmp_path / "real.txt").write_text("content")
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "link.txt").symlink_to(tmp_path / "real.txt")
    a = fp.ArtifactDecl("x", "figure", "out/link.txt")
    assert fp.output_hash(tmp_path, a) == fp.sha256_bytes(b"content")
    (tmp_path / "out" / "dangling.txt").symlink_to(tmp_path / "nowhere")
    assert fp.output_hash(tmp_path, fp.ArtifactDecl("y", "figure", "out/dangling.txt")) is None


def test_symlinked_directories_are_not_entered_by_globs(tmp_path):
    (tmp_path / "real").mkdir()
    (tmp_path / "real" / "a.csv").write_text("1")
    (tmp_path / "link").symlink_to(tmp_path / "real", target_is_directory=True)
    (tmp_path / "s.py").write_text("")
    producer = fp.ProducerDecl("p", "s.py", ["**/*.csv"])
    assert fp.input_paths(tmp_path, producer) == ["real/a.csv", "s.py"]


def test_output_older_than_run_start_has_no_hash(tmp_path):
    f = tmp_path / "o.txt"
    f.write_text("x")
    os.utime(f, ns=(1_000_000_000, 1_000_000_000))
    a = fp.ArtifactDecl("o", "figure", "o.txt")
    assert fp.outputs_hash(tmp_path, [a], started_ms=5_000) == {}
    assert fp.outputs_hash(tmp_path, [a], started_ms=1_000) == {"o": fp.sha256_bytes(b"x")}
    assert fp.outputs_hash(tmp_path, [a]) == {"o": fp.sha256_bytes(b"x")}


def test_v2_hash_needs_an_environment(tmp_path):
    with pytest.raises(fp.FingerprintError):
        fp.inputs_hash(tmp_path, fp.ProducerDecl("p", "s.py"))


@pytest.mark.parametrize("identity", [{"kind": "nope", "identity": "x"}, {"kind": "bare", "identity": ""}, {"kind": "bare"}])
def test_bad_environment_identity(identity):
    with pytest.raises(fp.FingerprintError):
        fp.environment_part(identity)


def test_environment_details_are_not_hashed(tmp_path):
    (tmp_path / "s.py").write_text("")
    p = fp.ProducerDecl("p", "s.py")
    a = fp.inputs_hash(tmp_path, p, {"kind": "uv", "identity": "python=3.12"})
    b = fp.inputs_hash(tmp_path, p, {"kind": "uv", "identity": "python=3.12", "details": {"python": "/x/bin/python"}})
    c = fp.inputs_hash(tmp_path, p, {"kind": "venv", "identity": "python=3.12"})
    assert a == b != c


@pytest.mark.parametrize("value", [float("nan"), float("inf"), 2 ** 53, {1: 2}, object(), {"a": {1, 2}}])
def test_canonical_json_refuses(value):
    with pytest.raises(fp.FingerprintError):
        fp.canonical_json(value)


def test_identity_string_sorts_and_refuses_separators():
    assert fp.identity_string({"python": "3.12.4", "lock": "sha256:ab"}) == "lock=sha256:ab;python=3.12.4"
    with pytest.raises(fp.FingerprintError):
        fp.identity_string({"a": "b;c"})


@pytest.mark.parametrize("glob", ["a/[b", "a{b", "a\\", "a/[b/c]", "{a,{b}}"])
def test_bad_globs(glob):
    with pytest.raises(fp.FingerprintError):
        fp.glob_to_regex(glob)


@pytest.mark.parametrize("fmt", ["%s", "%e", "%g", "%n", "%#.2f"])
def test_unsupported_format_is_an_error_not_a_guess(fmt):
    with pytest.raises(fp.FingerprintError):
        fp.format_value("1.5", fmt)


def test_non_numeric_text_ignores_even_unsupported_formats():
    assert fp.format_value("abc", "%s") == "abc"


def test_value_file_with_invalid_utf8_is_read_with_replacement(tmp_path):
    (tmp_path / "m.json").write_bytes(b'{"a": "\xff"}')
    a = fp.ArtifactDecl("a", "value", "m.json", "$.a")
    assert fp.formatted_value(tmp_path, a) == "�"


def test_patch_hash_is_omitted_when_git_diff_fails(tmp_path, monkeypatch):
    setup = {"files": {"a.txt": {"text": "1"}}, "git": {"init": True, "commit": ["a.txt"], "then_files": {"a.txt": {"text": "2"}}, "stage": []},
             "script": "a.txt", "own_files": []}
    setup_git(tmp_path, setup)
    assert fp.inspect_git(tmp_path / "a.txt", [], tmp_path).patch_hash is not None
    real = fp._git
    monkeypatch.setattr(fp, "_git", lambda cwd, *a, **k: None if "diff" in a else real(cwd, *a, **k))
    st = fp.inspect_git(tmp_path / "a.txt", [], tmp_path)
    assert st.dirty and st.patch_hash is None


def test_staged_and_unstaged_changes_have_the_same_patch():
    by = {c["name"]: c["expect"] for c in GIT}
    assert by["staged-change"]["patch_hash"] == by["unstaged-change"]["patch_hash"] is not None
