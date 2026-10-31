"""`acadus-exp agent install|uninstall claude|codex`: registers this project's MCP server with the
agent's own CLI.

| Agent | MCP registration |
|---|---|
| Claude Code | `claude mcp add --scope user`, `project`, or `local` |
| Codex | `codex mcp add` (the user config, whatever the scope) |

The server is started with `--project`, so one registration serves one project. `local` is Claude
Code's private, per-directory scope: the registration is stored in the user's own config, so the
absolute project path it carries is never committed. `project` writes `.mcp.json` into the project,
which carries that path too; use it only when the folder is the same for everyone who shares it.
There is no skill to copy: the server's instructions carry the guidance.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from . import project
from .errors import ExpError

SERVER = "acadus-exp"
SCOPES = ("user", "project", "local")


def server_command(root: Path | None) -> list[str]:
    if root is None:
        raise ExpError(project.not_found_message(), code="no-project")
    return [sys.executable, "-m", "acadus_exp", "--project", str(root), "serve", "mcp"]


def _run(cmd: list[str], steps: list[str], dry_run: bool, check: bool = True) -> bool:
    steps.append(" ".join(cmd))
    if dry_run:
        return True
    if shutil.which(cmd[0]) is None:
        steps.append(f"{cmd[0]} is not on PATH; run the command above yourself once it is installed")
        return False
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0 and check:
        steps.append(f"failed: {(res.stderr or res.stdout).strip()[:300]}")
        return False
    return True


def _mcp_add(agent: str, name: str, scope: str, command: list[str]) -> list[str]:
    if agent == "claude":
        return ["claude", "mcp", "add", "--scope", scope, name, "--", *command]
    return ["codex", "mcp", "add", name, "--", *command]


def _mcp_remove(agent: str, name: str, scope: str) -> list[str]:
    if agent == "claude":
        return ["claude", "mcp", "remove", "--scope", scope, name]
    return ["codex", "mcp", "remove", name]


def install(agent: str, scope: str = "user", root: Path | None = None, name: str = SERVER, dry_run: bool = False) -> dict:
    steps: list[str] = []
    command = server_command(root)
    _run(_mcp_remove(agent, name, scope), [], dry_run, check=False)
    ok = _run(_mcp_add(agent, name, scope, command), steps, dry_run)
    if agent == "codex" and scope != "user":
        steps.append("note: codex mcp add writes the user config (~/.codex/config.toml) whatever the scope")
    return {"status": "success" if ok else "partial", "agent": agent, "scope": scope, "server": name, "command": command, "steps": steps}


def uninstall(agent: str, scope: str = "user", name: str = SERVER, dry_run: bool = False) -> dict:
    steps: list[str] = []
    ok = _run(_mcp_remove(agent, name, scope), steps, dry_run, check=False)
    return {"status": "success" if ok else "partial", "agent": agent, "scope": scope, "steps": steps}
