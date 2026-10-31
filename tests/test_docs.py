"""docs/cli.md matches the command line: every command, flag, JSON key, and failure code the code has is in the page."""
import argparse
import glob
import json
import re
from pathlib import Path

from acadus_exp import cli
from test_run_commands import run_cli

ROOT = Path(__file__).resolve().parent.parent
CLI_MD = (ROOT / "docs" / "cli.md").read_text(encoding="utf-8")
GLOBAL_FLAGS = {"--project", "--quiet", "--version", "--help"}


def sections() -> dict[str, str]:
    """`## heading` to its text."""
    parts = re.split(r"^## (.+)$", CLI_MD, flags=re.M)
    return {parts[i].strip(): parts[i + 1] for i in range(1, len(parts), 2)}


def commands(parser: argparse.ArgumentParser, path=()):
    """Every (command path, parser) in the argparse tree, leaves and groups."""
    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            for name, child in action.choices.items():
                yield (*path, name), child
                yield from commands(child, (*path, name))


def section_for(path: tuple[str, ...], secs: dict[str, str]) -> str | None:
    for n in range(len(path), 0, -1):
        if " ".join(path[:n]) in secs:
            return secs[" ".join(path[:n])]
    return next((text for heading, text in secs.items() if heading.startswith(" ".join(path) + " ")), None)  # `serve` has `## serve mcp`


def test_every_command_and_flag_is_in_the_section_of_its_command():
    secs = sections()
    problems = []
    for path, parser in commands(cli.build_parser()):
        if any(isinstance(a, argparse._SubParsersAction) for a in parser._actions):
            continue  # a group: its commands have the sections
        text = section_for(path, secs)
        name = " ".join(path)
        if text is None:
            problems.append(f"no section for `{name}`")
            continue
        if len(path) > 1 and name not in text:
            problems.append(f"`{name}` is not in its section")
        for action in parser._actions:
            for flag in action.option_strings:
                if flag.startswith("--") and flag not in GLOBAL_FLAGS and flag not in text:
                    problems.append(f"{flag} of `{name}` is not in its section")
    assert problems == []


def test_the_table_of_commands_lists_every_top_level_command():
    table = CLI_MD.split("| Command | What it does |")[1].split("\n\n")[0]
    top = {a for p in [cli.build_parser()] for act in p._actions if isinstance(act, argparse._SubParsersAction) for a in act.choices}
    assert {c for c in top if f"`{c}" not in table} == set()


def test_the_global_flags_are_described():
    for flag in ("--project", "--quiet", "-q", "--version"):
        assert flag in CLI_MD


def test_the_global_flags_exist_in_the_parser():
    seen = {o for a in cli.build_parser()._actions for o in a.option_strings}
    assert {"--project", "-q", "--quiet", "--version"} <= seen


def test_every_failure_code_in_the_source_is_documented():
    docs = "".join(Path(f).read_text(encoding="utf-8") for f in glob.glob(str(ROOT / "docs" / "*.md")))
    codes = set()
    for path in glob.glob(str(ROOT / "src" / "acadus_exp" / "**" / "*.py"), recursive=True):
        text = Path(path).read_text(encoding="utf-8")
        codes |= set(re.findall(r'code\s*=\s*"([a-z0-9-]+)"', text))
        codes |= set(re.findall(r'"code":\s*"([a-z0-9-]+)"', text))
    assert sorted(c for c in codes if c not in docs) == []


def first_json_block(section: str) -> dict:
    block = re.search(r"```json\n(.*?)```", section, flags=re.S).group(1)
    return json.loads(block)


def test_the_keys_of_the_documented_run_line_are_the_keys_of_a_run(exp, capsys):
    documented = set(first_json_block(sections()["run"]))
    exp.write(".gitignore", ".acadus/runs/\n.acadus/jobs/\n.acadus/work/\nresults/\nfigures/\n")
    exp.commit_all()
    code, out = run_cli(capsys, "run", "hello", "--param", "n=2", "--seed", "7")
    assert code == 0
    assert documented - set(out) == set(), "documented but not printed"
    extra = set(out) - documented
    assert extra == set(), f"printed but not documented: {sorted(extra)}"


def test_the_keys_of_the_documented_doctor_line_are_the_keys_of_doctor(project, capsys):
    documented = set(first_json_block(sections()["doctor"]))
    code, out = run_cli(capsys, "doctor")
    assert documented - set(out) == set()
    assert set(out) - documented <= {"registry", "api_version", "manifest", "config", "problems", "errors", "warnings"}


def test_every_flag_the_page_names_exists():
    known = {o for _, p in commands(cli.build_parser()) for a in p._actions for o in a.option_strings}
    known |= {o for a in cli.build_parser()._actions for o in a.option_strings}
    named = set(re.findall(r"(?<![\w-])(--[a-z][a-z-]+)", CLI_MD))
    assert sorted(named - known) == []
