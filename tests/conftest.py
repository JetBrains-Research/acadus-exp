import json
import sys
from pathlib import Path

import pytest

from acadus_exp import artifact


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A project folder with `.acadus/`, found through ACADUS_PROJECT_ROOT, with a fast env signature."""
    root = tmp_path / "proj"
    (root / ".acadus").mkdir(parents=True)
    monkeypatch.setenv("ACADUS_PROJECT_ROOT", str(root))
    monkeypatch.setattr(artifact, "_get_env_signature", lambda: {"python_version": "3.12.0", "interpreter_path": sys.executable})
    return root


def records(root: Path) -> list[dict]:
    runs = root / ".acadus" / "runs"
    return [json.loads(p.read_text()) for p in sorted(runs.glob("*.json"))] if runs.is_dir() else []
