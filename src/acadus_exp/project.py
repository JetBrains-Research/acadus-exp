"""Finding the project: the folder that holds `.acadus/`."""
from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT_ENV = "ACADUS_PROJECT_ROOT"
"""Set by the Acadus plugin when it runs a script; names the project root."""


def find_root(start: Path | str) -> Path | None:
    """The nearest folder at or above `start` that has an `.acadus/` folder, or None."""
    current = Path(start).resolve()
    for candidate in (current, *current.parents):
        if (candidate / ".acadus").is_dir():
            return candidate
    return None


def resolve(explicit: str | os.PathLike | None = None, cwd: Path | str | None = None) -> Path | None:
    """The project root for a command.

    `explicit` (the `--project` flag) wins, then `ACADUS_PROJECT_ROOT`, then the working
    directory. The search walks up from whichever start applies. Returns None when no
    folder on the way up has an `.acadus/` folder.
    """
    if explicit:
        start: Path | str = explicit
    else:
        start = os.environ.get(PROJECT_ROOT_ENV) or cwd or os.getcwd()
    return find_root(start)


def not_found_message(explicit: str | os.PathLike | None = None, cwd: Path | str | None = None) -> str:
    """What to say when `resolve` found no project: where it looked and what to do about it."""
    if explicit:
        where, how = f"--project {explicit}", "Pass the project's folder to --project"
    elif os.environ.get(PROJECT_ROOT_ENV):
        where, how = f"{PROJECT_ROOT_ENV}={os.environ[PROJECT_ROOT_ENV]}", f"Unset {PROJECT_ROOT_ENV} or point it at the project's folder"
    else:
        where, how = str(Path(cwd or os.getcwd()).resolve()), "Run the command inside a project, or pass --project PATH"
    msg = f"no project found: there is no .acadus/ folder at or above {where}. {how}; `mkdir .acadus` makes the current folder a project."
    start = Path(explicit or os.environ.get(PROJECT_ROOT_ENV) or cwd or os.getcwd())
    for name in ("manifest.yaml", "manifest.yml"):
        if (start / name).is_file():
            msg += f" Found {name} here: acadus-exp reads .acadus/{name}, so move it with `mkdir .acadus && mv {name} .acadus/`."
            break
    return msg
