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
