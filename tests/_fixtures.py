"""Loads and materialises the shared fixtures in `fixtures/run-format/`."""
import base64
import json
import os
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "run-format"


def cases(kind: str):
    return [json.loads(p.read_text(encoding="utf-8")) for p in sorted((ROOT / kind).glob("*.json"))]


def ids(items):
    return [c["name"] for c in items]


def materialize(root: Path, files: dict, dirs=()) -> None:
    for d in dirs:
        (root / d).mkdir(parents=True, exist_ok=True)
    for name, spec in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(spec["text"].encode("utf-8") if "text" in spec else base64.b64decode(spec["base64"]))


def setup_git(root: Path, case: dict) -> None:
    materialize(root, case["files"])
    g = case["git"]
    if g.get("gitignore") is not None:
        (root / ".gitignore").write_text(g["gitignore"])
    env = {**os.environ, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@x", "GIT_COMMITTER_NAME": "a",
               "GIT_COMMITTER_EMAIL": "a@x", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}

    def run(*a):
        subprocess.run(["git", *a], cwd=root, env=env, check=True, capture_output=True)

    if g["init"]:
        run("init", "-q", "-b", "main")
        if g["commit"]:
            run("add", "--", *(list(g["commit"]) + ([".gitignore"] if g.get("gitignore") is not None else [])))
            run("commit", "-q", "-m", "init")
    materialize(root, g.get("then_files") or {})
    if g["init"] and g.get("stage"):
        run("add", "--", *g["stage"])
