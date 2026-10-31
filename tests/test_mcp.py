"""The MCP server: the tool functions called directly, and the server over a real stdio connection."""
import asyncio
import sys
import time

import pytest

pytest.importorskip("mcp")

from acadus_exp import mcp_server  # noqa: E402
from acadus_exp.mcp_server import REGISTRY, Ctx  # noqa: E402

EXPECTED = ["doctor", "manifest_check", "targets_list", "targets_check", "run", "status", "logs", "cancel", "runs", "export",
            "experiment_list", "experiment_run", "experiment_status", "experiment_cancel", "experiment_compare", "experiment_export"]


def call(exp, tool_name, **args):
    return REGISTRY[tool_name].handler(Ctx(exp.root), **args)


def wait_for(exp, run_id, states=("finished", "failed", "cancelled"), timeout=30):
    deadline = time.time() + timeout
    while time.time() < deadline:
        res = call(exp, "status", run=run_id)
        if res.get("state") in states:
            return res
        time.sleep(0.1)
    raise AssertionError(f"run {run_id} did not end: {res}")


def test_the_registry_names_every_tool_and_flags_the_writes():
    assert list(REGISTRY) == EXPECTED
    assert {n for n, t in REGISTRY.items() if t.writes} == {"run", "cancel", "export", "experiment_run", "experiment_cancel", "experiment_export"}
    for name in ("run", "cancel", "experiment_run", "experiment_cancel"):
        assert "confirm with the person first" in REGISTRY[name].description
    assert "confirm" not in REGISTRY["status"].description
    assert "Confirm with the person before" in mcp_server.INSTRUCTIONS


def test_read_tools_return_the_json_of_the_commands(exp):
    assert call(exp, "doctor")["project"] == str(exp.root)
    mc = call(exp, "manifest_check")
    assert mc["status"] == "success" and mc["producers"] == ["hello", "sleepy", "other"]
    assert call(exp, "targets_list")["targets"][0]["name"] == "t"
    tc = call(exp, "targets_check")
    assert tc["status"] == "success" and tc["target"] == "t"
    assert call(exp, "runs")["runs"] == []


def test_a_run_is_detached_and_can_be_followed(exp):
    res = call(exp, "run", producer="hello", params={"n": 4}, seed=3)
    assert res["status"] == "success" and res["detached"] is True
    run_id = res["run_id"]
    final = wait_for(exp, run_id)
    assert final["state"] == "finished" and final["params"] == {"n": 4} and final["seed"] == 3
    first = call(exp, "logs", run=run_id, limit=5)
    assert first["status"] == "success" and first["text"] == "hello" and first["next_offset"] == 5
    rest = call(exp, "logs", run=run_id, offset=first["next_offset"])
    assert rest["text"].startswith(" ['--n', '4']") and rest["next_offset"] > 5
    assert call(exp, "logs", run=run_id, stream="stderr")["text"] == "oops\n"
    assert [r["run_id"] for r in call(exp, "runs", producer="hello", state="finished")["runs"]] == [run_id]
    exported = call(exp, "export", run=run_id)
    assert exported["status"] == "success" and exported["export"].endswith(f"{run_id}.json")


def test_failures_come_back_as_json_not_exceptions(exp):
    res = call(exp, "run", producer="nope")
    assert res["status"] == "failure" and "no producer 'nope'" in res["reason"]
    assert call(exp, "status", run="missing-run")["status"] == "failure"
    assert call(exp, "logs", run="x", stream="both")["status"] == "failure"
    assert call(exp, "targets_check", name="zzz")["code"] == "unknown-target"


def test_cancel_stops_a_running_run(exp):
    run_id = call(exp, "run", producer="sleepy")["run_id"]
    assert call(exp, "run", producer="sleepy")["status"] == "failure"  # the producer is busy, and the tool does not wait
    res = call(exp, "cancel", run=run_id)
    assert res["status"] == "success" and res["state"] == "cancelled"
    assert call(exp, "cancel", run=run_id)["status"] == "no-op"


def test_a_tool_does_not_print(exp, capsys):
    call(exp, "doctor")
    call(exp, "runs")
    assert capsys.readouterr().out == ""


def test_the_server_lists_its_tools_over_stdio(exp):
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    async def go():
        params = StdioServerParameters(command=sys.executable, args=["-m", "acadus_exp", "--project", str(exp.root), "serve", "mcp"])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                init = await session.initialize()
                tools = await session.list_tools()
                result = await session.call_tool("manifest_check", {})
                return init, tools.tools, result

    init, tools, result = asyncio.run(go())
    assert [t.name for t in tools] == EXPECTED
    assert "acadus-exp" in init.instructions
    by = {t.name: t for t in tools}

    def schema(t):
        return getattr(t, "input_schema", None) or t.inputSchema
    def read_only(t):
        return getattr(t.annotations, "read_only_hint", getattr(t.annotations, "readOnlyHint", None))
    assert read_only(by["run"]) is False and read_only(by["status"]) is True
    assert set(schema(by["run"])["properties"]) == {"producer", "target", "params", "seed", "timeout"}
    assert schema(by["run"])["required"] == ["producer"]
    assert set(schema(by["logs"])["properties"]) == {"run", "stream", "offset", "limit"}
    assert not getattr(result, "is_error", getattr(result, "isError", None)) and "hello" in str(result)


def test_serve_without_a_project_is_an_error(tmp_path, monkeypatch, capsys):
    from acadus_exp import cli
    monkeypatch.delenv("ACADUS_PROJECT_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    assert cli.main(["-q", "serve", "mcp"]) == 1
    assert "no project found" in capsys.readouterr().out


def test_serve_without_the_mcp_package_says_so(exp, monkeypatch, capsys):
    from acadus_exp import cli
    monkeypatch.setitem(sys.modules, "mcp", None)
    assert cli.main(["-q", "serve", "mcp"]) == 1
    assert "acadus-exp[mcp]" in capsys.readouterr().out


EXPERIMENT = """\
id: sweep
producer: hello
params: {grid: {n: [1, 2]}}
seeds: {count: 2}
budget: {max_runs: 10}
"""


def test_experiment_tools_run_follow_compare_and_export(exp):
    exp.write(".acadus/experiments/sweep.yaml", EXPERIMENT)
    exp.commit_all()
    listed = call(exp, "experiment_list")["experiments"]
    assert listed[0]["id"] == "sweep" and listed[0]["planned"] == 4 and listed[0]["state"] == "not-started"
    dry = call(exp, "experiment_run", experiment="sweep", dry_run=True)
    assert dry["dry_run"] and dry["to_run"] == 4
    started = call(exp, "experiment_run", experiment="sweep")
    assert started["status"] == "success" and started["detached"] is True
    deadline = time.time() + 40
    while time.time() < deadline:
        st = call(exp, "experiment_status", experiment="sweep")
        if st["state"] not in ("running",):
            break
        time.sleep(0.2)
    assert st["state"] == "complete" and st["counts"]["finished"] == 4
    cmp_ = call(exp, "experiment_compare", experiment="sweep", metrics=["acc"])
    assert cmp_["metrics"] == ["acc"] and cmp_["configurations"][0]["metrics"]["acc"]["n"] == 2
    assert call(exp, "experiment_compare", experiment="sweep", metrics=["zz"])["code"] == "unknown-metric"
    out = call(exp, "experiment_export", experiment="sweep", outcome="mixed", statement="no clear winner")
    assert out["status"] == "success" and out["runs"] == 4 and "--outcome mixed" in out["command"]
    assert call(exp, "experiment_cancel", experiment="sweep")["status"] == "no-op"
    assert call(exp, "experiment_status", experiment="ghost")["code"] == "experiment-not-found"
