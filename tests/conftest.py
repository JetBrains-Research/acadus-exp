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


# --- projects that `acadus-exp run` can use ----------------------------------------------------------

import os  # noqa: E402
import subprocess  # noqa: E402
import textwrap  # noqa: E402


class ExpProject:
    """A project folder with a manifest, scripts, and a target that runs `sys.executable` (`t`, the default)."""

    def __init__(self, root: Path):
        self.root = root

    def write(self, rel: str, text: str) -> Path:
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(textwrap.dedent(text), encoding="utf-8")
        return path

    def manifest(self, text: str) -> None:
        self.write(".acadus/manifest.yaml", text)

    def compute(self, text: str) -> None:
        self.write(".acadus/compute.yaml", text)

    def git(self, *args: str) -> str:
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
               "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True, env=env).stdout

    def commit_all(self) -> str:
        if not (self.root / ".git").exists():
            self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "state")
        return self.git("rev-parse", "HEAD").strip()

    def record(self, run_id: str) -> dict:
        return json.loads((self.root / ".acadus" / "runs" / f"{run_id}.json").read_text())

    def run_ids(self) -> list[str]:
        runs = self.root / ".acadus" / "runs"
        return sorted(p.stem for p in runs.glob("*.json")) if runs.is_dir() else []


MANIFEST = """\
    version: 2
    producers:
      - id: hello
        run: {kind: python, script: scripts/hello.py}
        params:
          n: {default: 3, type: int}
        inputs: [data/in.txt]
        artifacts:
          - {id: acc, kind: value, path: results/m.json, selector: "$.acc", format: ".1%"}
          - {id: fig, kind: figure, path: figures/f.txt}
      - id: sleepy
        run: {kind: python, script: scripts/sleepy.py}
        artifacts: []
      - id: other
        run: {kind: python, script: scripts/hello.py}
        artifacts: []
"""

HELLO = """\
    import json, os, sys, time
    print("hello", sys.argv[1:], os.environ.get("ACADUS_PARAM_N"), flush=True)
    print("oops", file=sys.stderr, flush=True)
    os.makedirs("results", exist_ok=True)
    os.makedirs("figures", exist_ok=True)
    json.dump({"acc": 0.8765}, open("results/m.json", "w"))
    open("figures/f.txt", "w").write("figure bytes")
    code = int(os.environ.get("EXIT", "0"))
    sys.exit(code)
"""

SLEEPY = """\
    import os, signal, sys, time
    if os.environ.get("IGNORE_TERM"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    print("started", flush=True)
    for i in range(1000):
        time.sleep(0.1)
        if i % 5 == 0:
            print("tick", i, flush=True)
"""


@pytest.fixture
def exp(tmp_path, monkeypatch):
    """An `ExpProject` with the producers `hello`, `sleepy`, `other` and a bare target on this interpreter."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("ACADUS_EXP_GRACE", "1")
    monkeypatch.delenv("ACADUS_RUN_ID", raising=False)
    root = tmp_path / "proj"
    (root / ".acadus").mkdir(parents=True)
    monkeypatch.setenv("ACADUS_PROJECT_ROOT", str(root))
    p = ExpProject(root)
    p.manifest(MANIFEST)
    p.compute(f"targets:\n  t: {{host: local, scheduler: direct, env: {{kind: bare, interpreter: {sys.executable}}}}}\ndefault: t\n")
    p.write("scripts/hello.py", HELLO)
    p.write("scripts/sleepy.py", SLEEPY)
    p.write("data/in.txt", "input\n")
    return p


@pytest.fixture
def fake_slurm(tmp_path, monkeypatch):
    """Fake `sbatch`, `squeue`, `sacct`, `scancel`, `sinfo`, and `sacctmgr` on PATH (see `tests/fakeslurm.py`). Returns
    the state folder (the commands are in `../fake-slurm-bin`); `touch hold` in the state folder keeps new jobs PENDING."""
    state = tmp_path / "fake-slurm-state"
    bin_dir = tmp_path / "fake-slurm-bin"
    state.mkdir()
    bin_dir.mkdir()
    script = Path(__file__).parent / "fakeslurm.py"
    for name in ("sbatch", "squeue", "sacct", "scancel", "sinfo", "sacctmgr"):
        exe = bin_dir / name
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" {name} "$@"\n')
        exe.chmod(0o755)
    monkeypatch.setenv("FAKE_SLURM_DIR", str(state))
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")
    monkeypatch.delenv("FAKE_SLURM_SCENARIO", raising=False)
    monkeypatch.delenv("FAKE_SLURM_FAIL_SBATCH", raising=False)
    return state
