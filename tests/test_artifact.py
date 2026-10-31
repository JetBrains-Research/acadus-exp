import os
import subprocess
import sys
import textwrap
import threading

import pytest

from acadus_exp import artifact
from acadus_exp.artifact import figure, run_context, value

from conftest import records


def test_run_context_writes_one_record(project):
    @run_context(producer_id="train", inputs=["data/raw.csv"])
    def main():
        figure(id="fig_loss", path="figures/loss.png")
        value(id="acc", path="results/metrics.json", selector="$.accuracy", format=".2%")
        return 42

    assert main() == 42
    [rec] = records(project)
    assert rec["producer_id"] == "train"
    assert rec["inputs"] == ["data/raw.csv"]
    assert rec["exit_code"] == 0
    assert rec["artifacts"] == [
        {"id": "fig_loss", "kind": "figure", "path": "figures/loss.png"},
        {"id": "acc", "kind": "value", "path": "results/metrics.json", "selector": "$.accuracy", "format": ".2%"},
    ]
    assert set(rec) == {"producer_id", "script", "inputs", "artifacts", "exit_code", "env_signature", "timestamp"}
    assert rec["env_signature"]["python_version"] == "3.12.0"


def test_value_omits_unset_selector_and_format(project):
    @run_context("p")
    def main():
        value("v", "r.json")

    main()
    assert records(project)[0]["artifacts"] == [{"id": "v", "kind": "value", "path": "r.json"}]


def test_inputs_default_to_empty_list_and_a_run_gets_its_own_copy(project):
    inputs = ["a"]

    @run_context("p", inputs=inputs)
    def main():
        pass

    @run_context("q")
    def other():
        pass

    main()
    inputs.append("b")  # a later edit does not reach the record already written
    other()
    by_id = {r["producer_id"]: r for r in records(project)}
    assert by_id["p"]["inputs"] == ["a"]
    assert by_id["q"]["inputs"] == []


def test_declarations_outside_a_context_do_nothing(project):
    figure("f", "f.png")
    value("v", "v.json")
    assert records(project) == []


def test_script_is_relative_to_the_project_root(project, tmp_path):
    script = project / "scripts" / "train.py"
    script.parent.mkdir()
    script.write_text("def main():\n    pass\n")
    ns: dict = {}
    exec(compile(script.read_text(), str(script), "exec"), ns)
    run_context("t")(ns["main"])()
    assert records(project)[0]["script"] == "scripts/train.py"


def test_exception_records_exit_code_one_and_propagates(project):
    @run_context("boom")
    def main():
        figure("f", "f.png")
        raise RuntimeError("no")

    with pytest.raises(RuntimeError):
        main()
    [rec] = records(project)
    assert rec["exit_code"] == 1
    assert rec["artifacts"][0]["id"] == "f"


@pytest.mark.parametrize("code, expected", [(None, 0), (0, 0), (3, 3), ("bad", 1)])
def test_system_exit_records_the_exit_code(project, code, expected):
    @run_context("exiter")
    def main():
        raise SystemExit(code)

    with pytest.raises(SystemExit):
        main()
    assert records(project)[0]["exit_code"] == expected


def test_context_is_cleared_after_the_run(project):
    @run_context("p")
    def main():
        pass

    main()
    assert getattr(artifact._active_context, "current", None) is None


def test_context_is_cleared_after_a_failed_run(project):
    @run_context("p")
    def main():
        raise ValueError

    with pytest.raises(ValueError):
        main()
    assert getattr(artifact._active_context, "current", None) is None


def test_nested_contexts_each_write_a_record_and_the_outer_stays_active(project):
    @run_context("inner")
    def inner():
        figure("in", "in.png")

    @run_context("outer")
    def outer():
        figure("before", "b.png")
        inner()
        figure("after", "a.png")

    outer()
    by_id = {r["producer_id"]: r for r in records(project)}
    assert [a["id"] for a in by_id["inner"]["artifacts"]] == ["in"]
    assert [a["id"] for a in by_id["outer"]["artifacts"]] == ["before", "after"]


def test_contexts_are_per_thread(project):
    barrier = threading.Barrier(2)

    def make(pid):
        @run_context(pid)
        def main():
            barrier.wait(timeout=10)
            figure(f"fig_{pid}", f"{pid}.png")
            barrier.wait(timeout=10)
        return main

    threads = [threading.Thread(target=make(p)) for p in ("a", "b")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    by_id = {r["producer_id"]: r for r in records(project)}
    assert [x["id"] for x in by_id["a"]["artifacts"]] == ["fig_a"]
    assert [x["id"] for x in by_id["b"]["artifacts"]] == ["fig_b"]


def test_runs_in_the_same_millisecond_do_not_overwrite(project, monkeypatch):
    from datetime import datetime, timezone

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 1, 2, 3, 4, 5, 6000, tzinfo=timezone.utc)

    monkeypatch.setattr(artifact, "datetime", Frozen)

    @run_context("p")
    def main():
        pass

    for _ in range(3):
        main()
    names = sorted(p.name for p in (project / ".acadus" / "runs").iterdir())
    assert names == ["p-2026-01-02T03-04-05-006-2.json", "p-2026-01-02T03-04-05-006-3.json", "p-2026-01-02T03-04-05-006.json"]
    assert ":" not in "".join(names)


def test_timestamp_format(project):
    @run_context("p")
    def main():
        pass

    main()
    ts = records(project)[0]["timestamp"]
    assert len(ts) == 19 and ts[10] == "T"


def test_project_root_prefers_the_env_var(tmp_path, monkeypatch):
    monkeypatch.setenv("ACADUS_PROJECT_ROOT", str(tmp_path / "elsewhere"))
    assert artifact._project_root() == str(tmp_path / "elsewhere")


def test_project_root_walks_up_from_a_subdirectory(tmp_path, monkeypatch):
    monkeypatch.delenv("ACADUS_PROJECT_ROOT", raising=False)
    (tmp_path / ".acadus").mkdir()
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    assert artifact._project_root() == str(tmp_path.resolve())


def test_without_an_acadus_dir_the_record_goes_to_the_working_directory(tmp_path, monkeypatch):
    monkeypatch.delenv("ACADUS_PROJECT_ROOT", raising=False)
    monkeypatch.setattr(artifact, "_get_env_signature", lambda: {})
    monkeypatch.setattr(artifact, "find_root", lambda start: None)
    monkeypatch.chdir(tmp_path)

    @run_context("p")
    def main():
        pass

    main()
    assert len(list((tmp_path / ".acadus" / "runs").glob("p-*.json"))) == 1


def test_real_env_signature_has_interpreter_and_version():
    sig = artifact._get_env_signature()
    assert sig["interpreter_path"] == sys.executable
    assert sig["python_version"] == sys.version.split()[0]
    if "deps_hash" in sig:
        assert sig["deps_hash"].startswith("sha256:") and len(sig["deps_hash"]) == len("sha256:") + 16


def test_env_signature_survives_a_failing_pip(monkeypatch):
    def boom(*a, **k):
        raise OSError("no pip")

    monkeypatch.setattr(artifact.subprocess, "run", boom)
    sig = artifact._get_env_signature()
    assert "deps_hash" not in sig and sig["python_version"]


def test_a_script_that_fails_exits_nonzero_and_records_it(tmp_path):
    root = tmp_path / "proj"
    (root / ".acadus").mkdir(parents=True)
    script = root / "fail.py"
    script.write_text(textwrap.dedent("""
        from acadus_exp.artifact import run_context, figure

        @run_context("fails")
        def main():
            figure("f", "f.png")
            raise SystemExit(7)

        main()
    """))
    env = {**os.environ, "ACADUS_PROJECT_ROOT": str(root)}
    proc = subprocess.run([sys.executable, str(script)], env=env, capture_output=True, text=True, cwd=root)
    assert proc.returncode == 7
    [rec] = records(root)
    assert rec["exit_code"] == 7 and rec["script"] == "fail.py"
    assert rec["env_signature"]["interpreter_path"]
