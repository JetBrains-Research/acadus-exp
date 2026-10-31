#!/usr/bin/env python3
"""Regenerates the fixtures in this folder from the reference implementation.

    python fixtures/run-format/generate.py

The cases (inputs) are written here by hand. The expected values come from
`acadus_exp.fingerprint` and `acadus_exp.runformat`; `kotlin-check/` recomputes the
parts that v1 defined with the plugin's own Kotlin code (see its README). Refusal
cases carry the expected reason code by hand.
"""
import base64
import copy
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from acadus_exp import fingerprint as fp
from acadus_exp import runformat as rf

HERE = Path(__file__).resolve().parent
ENV_BARE = {"kind": "bare", "identity": "python=3.12.4"}
LEGACY = "interpreter:/usr/bin/python3;version:Python 3.12.4"


def t(text):
    return {"text": text}


def b(data):
    return {"base64": base64.b64encode(data).decode("ascii")}


def put(root, files, dirs=()):
    for d in dirs:
        (root / d).mkdir(parents=True, exist_ok=True)
    for name, spec in files.items():
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(spec["text"].encode("utf-8") if "text" in spec else base64.b64decode(spec["base64"]))


def write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def fingerprint_case(name, description, files, producer, *, env=ENV_BARE, params=None, seed=None, dirs=(),
                     run_started_ms=None, mtimes_ms=None):
    producer = {"inputs": [], "artifacts": [], "args": [], "env": {}, **producer}
    case = {"name": name, "description": description, "files": files, "dirs": list(dirs), "producer": producer,
            "environment_identity": env, "legacy_env_signature": LEGACY}
    if params is not None:
        case["params"] = params
    if seed is not None:
        case["seed"] = seed
    if run_started_ms is not None:
        case["run_started_ms"] = run_started_ms
        case["mtimes_ms"] = mtimes_ms or {}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        put(root, files, dirs)
        for rel, ms in (mtimes_ms or {}).items():
            os.utime(root / rel, ns=(ms * 1_000_000, ms * 1_000_000))
        decl = fp.ProducerDecl.from_dict(producer)
        expect = {
            "input_paths": fp.input_paths(root, decl),
            "inputs_hash": fp.inputs_hash(root, decl, env, params, seed),
            "inputs_hash_v1": fp.inputs_hash(root, decl, legacy_env_signature=LEGACY),
            "outputs_hash": {a.id: fp.output_hash(root, a) for a in decl.artifacts},
            "formatted_values": {a.id: fp.formatted_value(root, a) for a in decl.artifacts if a.kind == "value" and a.selector},
        }
        if run_started_ms is not None:
            expect["written"] = [a.id for a in fp.written_since(root, decl.artifacts, run_started_ms)]
            expect["outputs_hash_written"] = fp.outputs_hash(root, decl.artifacts, run_started_ms)
        if params is not None:
            expect["params_canonical"] = fp.canonical_json(params)
    case["expect"] = expect
    write(HERE / "fingerprint" / f"{name}.json", case)


def fingerprint_cases():
    P = {"id": "train", "script": "scripts/train.py"}
    script = {"scripts/train.py": t("print('train')\n")}
    fingerprint_case("basic", "A script, two explicit inputs, args that are not files, and env vars.",
                     {**script, "data/raw.csv": t("a,b\n1,2\n"), "config.yaml": t("lr: 0.1\n")},
                     {**P, "inputs": ["data/raw.csv", "config.yaml"], "args": ["--epochs", "3"], "env": {"SEED": "7", "MODE": "fast"},
                      "artifacts": [{"id": "fig", "kind": "figure", "path": "out/fig.png"}]})
    fingerprint_case("script-in-inputs", "The script is also listed in inputs: it enters the hash once.",
                     {**script, "data/raw.csv": t("x\n")}, {**P, "inputs": ["scripts/train.py", "data/raw.csv"]})
    fingerprint_case("globs", "Globs match by java.nio syntax; * stays in a folder, ** crosses folders, braces and classes work; ignored names are skipped.",
                     {**script, "data/a.csv": t("1"), "data/b.csv": t("2"), "data/deep/c.csv": t("3"), "data/deep/more/d.json": t("{}"),
                      "data/e.txt": t("no"), "x/f.dat": t("f"), "y/g.dat": t("g"), "z/h.dat": t("h"),
                      ".git/ignored.csv": t("git"), "data/__pycache__/m.csv": t("py"), "data/note.pyc": t("pyc"), "data/.DS_Store": t("ds"),
                      "files/a1.txt": t("a1"), "files/b2.txt": t("b2"), "files/ab.txt": t("ab")},
                     {**P, "inputs": ["data/*.csv", "data/**/*.json", "{x,y}/*.dat", "files/[ab]?.txt", "scripts/train.py"]})
    fingerprint_case("glob-dedupe", "A file that an explicit input and a glob both name is hashed once.",
                     {**script, "data/a.csv": t("1"), "data/b.csv": t("2")}, {**P, "inputs": ["data/a.csv", "data/*.csv"]})
    fingerprint_case("glob-no-match", "A glob that matches nothing adds nothing.", script, {**P, "inputs": ["nothing/*.csv"]})
    fingerprint_case("args-naming-files", "An argument that does not start with - and names an existing file or folder is an input; a folder is skipped when hashing.",
                     {**script, "data/in.csv": t("1,2\n"), "data/keep.txt": t("k")},
                     {**P, "args": ["--data", "data/in.csv", "-v", "missing.txt", "data", "--out=data/in.csv"]})
    fingerprint_case("env-order", "env pairs are sorted by key in UTF-16 order, so an upper-case key comes before a lower-case one.",
                     script, {**P, "env": {"b": "2", "A": "1", "Z": "26", "a": "0"}})
    fingerprint_case("env-utf16-order", "UTF-16 order puts U+1F600 (a surrogate pair) before U+FF5E, the opposite of code point order.",
                     script, {**P, "env": {"\uff5e": "wide", "\U0001f600": "smile", "e": "x"}})
    fingerprint_case("unicode-paths", "Non-ASCII paths are hashed as UTF-8 and sorted by UTF-16 units: U+1D4B3 (surrogate pair) sorts before U+FF5A.",
                     {**script, "données/résumé.csv": t("é\n"), "日本語/データ.txt": t("日本\n"), "\U0001d4b3/a.txt": t("x"), "\uff5a.txt": t("z")},
                     {**P, "inputs": ["données/résumé.csv", "日本語/データ.txt", "\U0001d4b3/a.txt", "\uff5a.txt"]})
    fingerprint_case("crlf-content", "Line endings are part of the bytes: a CRLF file hashes differently from the LF file.",
                     {**script, "data/crlf.txt": b(b"a\r\nb\r\n"), "data/lf.txt": b(b"a\nb\n")}, {**P, "inputs": ["data/crlf.txt", "data/lf.txt"]})
    fingerprint_case("empty-files", "An empty input and an empty output are hashed; the empty script too.",
                     {"scripts/train.py": t(""), "data/empty.txt": t(""), "out/empty.txt": t("")},
                     {**P, "inputs": ["data/empty.txt"], "artifacts": [{"id": "e", "kind": "figure", "path": "out/empty.txt"}]})
    fingerprint_case("missing-input", "A declared input, and a script, that do not exist are skipped; the output that does not exist has no hash.",
                     {"data/here.csv": t("1")},
                     {**P, "inputs": ["data/here.csv", "data/gone.csv"],
                      "artifacts": [{"id": "fig", "kind": "figure", "path": "out/fig.png"}]})
    fingerprint_case("binary-output", "A figure with NUL and 0xff bytes is hashed as bytes.",
                     {**script, "out/fig.png": b(bytes([0x89, 0x50, 0x4E, 0x47, 0, 0xFF, 0xFE, 0x0D, 0x0A, 0x1A, 0x0A, 0, 0, 0]))},
                     {**P, "artifacts": [{"id": "fig", "kind": "figure", "path": "out/fig.png"}]})
    fingerprint_case("directory-input", "A folder named in inputs is skipped.", {**script, "data/x.txt": t("x")}, {**P, "inputs": ["data"]})
    fingerprint_case("value-artifacts", "A value artifact with a selector hashes its formatted value; without one, the file; a selector that finds nothing gives no hash.",
                     {**script, "res/m.json": t('{"acc": 0.8765, "n": 12, "name": "run", "ok": true, "none": null, "nested": {"k": [1, 2.50, "x"]}}'),
                      "res/log.csv": t("epoch,loss\r\n1,0.9\r\n2,0.5\r\n")},
                     {**P, "artifacts": [
                         {"id": "acc", "kind": "value", "path": "res/m.json", "selector": "$.acc", "format": ".1%"},
                         {"id": "n", "kind": "value", "path": "res/m.json", "selector": "json:.n"},
                         {"id": "k", "kind": "value", "path": "res/m.json", "selector": "$.nested.k"},
                         {"id": "whole", "kind": "value", "path": "res/m.json"},
                         {"id": "miss", "kind": "value", "path": "res/m.json", "selector": "$.absent"},
                         {"id": "loss", "kind": "value", "path": "res/log.csv", "selector": "csv:col=loss,row=last", "format": "%.3f"}]})
    fingerprint_case("params-a", "Params in one key order.", script, {**P}, params={"lr": 0.1, "layers": [64, 32], "opt": {"name": "adam", "beta": [0.9, 0.999]}})
    fingerprint_case("params-b", "The same params in another key order: the same hash as params-a.", script, {**P}, params={"opt": {"beta": [0.9, 0.999], "name": "adam"}, "layers": [64, 32], "lr": 0.1})
    fingerprint_case("params-types", "Canonical JSON of strings, escapes, floats, booleans, null, and unicode keys.", script, {**P},
                     params={"s": "a\"b\\c\nd\u0001é", "f": 1.0, "g": 1e21, "h": 1e-7, "i": 123456789012, "t": True, "n": None, "é": [], "e": {}})
    fingerprint_case("params-empty", "An empty params map enters the hash like no params.", script, {**P}, params={})
    fingerprint_case("seed-present", "A seed enters the hash.", script, {**P}, seed=42)
    fingerprint_case("seed-zero", "Seed 0 is a seed, not an absent one.", script, {**P}, seed=0)
    fingerprint_case("seed-absent", "No seed: nothing is added.", script, {**P})
    fingerprint_case("params-and-seed", "Params, then seed.", script, {**P}, params={"lr": 0.1}, seed=1)
    fingerprint_case("env-docker", "A container environment: its identity is the image digest.", script, {**P},
                     env={"kind": "docker", "identity": "image=sha256:" + "ab" * 32})
    fingerprint_case("env-uv-lock", "A uv environment: interpreter version and lockfile hash.", script, {**P},
                     env={"kind": "uv", "identity": "lock=sha256:" + "cd" * 32 + ";python=3.12.4", "details": {"python": "/home/u/.venv/bin/python"}})
    fingerprint_case("written-since", "Only outputs modified at or after the run start get an outputs hash.",
                     {**script, "out/old.png": t("old"), "out/new.png": t("new"), "out/same.png": t("same")},
                     {**P, "artifacts": [{"id": "old", "kind": "figure", "path": "out/old.png"}, {"id": "new", "kind": "figure", "path": "out/new.png"},
                                         {"id": "same", "kind": "figure", "path": "out/same.png"}, {"id": "gone", "kind": "figure", "path": "out/gone.png"}]},
                     run_started_ms=1_700_000_000_000,
                     mtimes_ms={"out/old.png": 1_699_999_999_999, "out/new.png": 1_700_000_005_000, "out/same.png": 1_700_000_000_000})


VALUES = [
    # (name, content, selector, format)
    ("json-int", '{"n": 12}', "$.n", None),
    ("json-float-literal", '{"x": 0.50}', "$.x", None),
    ("json-exponent-literal", '{"x": 1E3}', "$.x", None),
    ("json-string", '{"s": "he said \\"hi\\""}', "$.s", None),
    ("json-bool", '{"b": true}', "$.b", None),
    ("json-null", '{"b": null}', "$.b", None),
    ("json-array-index", '{"r": [{"v": 3}, {"v": 4}]}', "$.r[1].v", None),
    ("json-array-whole", '{"r": [1, 2.0, "a"]}', "$.r", None),
    ("json-object-whole", '{"r": {"b": 1, "a": [true, null, "x\\ny"]}}', "$.r", None),
    ("json-root", '[1,2]', "$", None),
    ("json-prefix", '{"a": {"b": 5}}', "json:.a.b", None),
    ("json-selector-trimmed", '{"a": 1}', "  $.a  ", None),
    ("json-missing-key", '{"a": 1}', "$.b", None),
    ("json-index-out-of-range", '{"a": [1]}', "$.a[3]", None),
    ("json-negative-index", '{"a": [1, 2]}', "$.a[-1]", None),
    ("json-plus-index", '{"a": [1, 2]}', "$.a[+1]", None),
    ("json-key-on-array", '[1]', "$.a", None),
    ("json-not-json", "not json", "$.a", None),
    ("json-bad-selector", '{"a": 1}', "a.b", None),
    ("json-empty-key", '{"a": 1}', "$..a", None),
    ("json-duplicate-key", '{"a": 1, "a": 2}', "$.a", None),
    ("json-unicode", '{"é": "ü\\u00e9"}', "$.é", None),
    ("json-control-escapes", '{"s": "a\\u0001b\\tc"}', "$", None),
    ("json-bom", "\ufeff" + '{"a": 1}', "$.a", None),
    ("fmt-fixed-3", '{"a": 0.87654}', "$.a", ".3f"),
    ("fmt-fixed-default", '{"a": 0.87654}', "$.a", "f"),
    ("fmt-fixed-0", '{"a": 2.5}', "$.a", ".0f"),
    ("fmt-fixed-halfup", '{"a": 0.125}', "$.a", ".2f"),
    ("fmt-fixed-halfup-shortest", '{"a": 1.005}', "$.a", ".2f"),
    ("fmt-fixed-negative", '{"a": -0.001}', "$.a", ".2f"),
    ("fmt-fixed-big", '{"a": 1234567.891}', "$.a", ".1f"),
    ("fmt-fixed-exponent-input", '{"a": 1.5e-3}', "$.a", ".4f"),
    ("fmt-fixed-no-dot-precision", '{"a": 3.14159}', "$.a", "4f"),
    ("fmt-fixed-junk-precision", '{"a": 3.14159}', "$.a", "abcf"),
    ("fmt-percent", '{"a": 0.8765}', "$.a", ".2%"),
    ("fmt-percent-1", '{"a": 0.8765}', "$.a", ".1%"),
    ("fmt-percent-no-dot", '{"a": 0.8765}', "$.a", "0%"),
    ("fmt-percent-default", '{"a": 0.8765}', "$.a", "%"),
    ("fmt-percent-junk", '{"a": 0.8765}', "$.a", "x%"),
    ("fmt-printf-4f", '{"a": 0.87654}', "$.a", "%.4f"),
    ("fmt-printf-percent-literal", '{"a": 87.654}', "$.a", "%.1f%%"),
    ("fmt-printf-width", '{"a": 3.14159}', "$.a", "%8.2f"),
    ("fmt-printf-left", '{"a": 3.14159}', "$.a", "%-8.2f|"),
    ("fmt-printf-zero", '{"a": 3.14159}', "$.a", "%08.3f"),
    ("fmt-printf-zero-negative", '{"a": -3.14159}', "$.a", "%08.3f"),
    ("fmt-printf-plus", '{"a": 3.14159}', "$.a", "%+.2f"),
    ("fmt-printf-space", '{"a": 3.14159}', "$.a", "% .2f"),
    ("fmt-printf-comma", '{"a": 1234567.891}', "$.a", "%,.2f"),
    ("fmt-printf-parens", '{"a": -5.5}', "$.a", "%(.1f"),
    ("fmt-printf-default-precision", '{"a": 2.5}', "$.a", "%f"),
    ("fmt-printf-text", '{"a": 2.5}', "$.a", "acc=%.1f units"),
    ("fmt-printf-two-specs", '{"a": 2.5}', "$.a", "%.1f/%.2f"),
    ("fmt-printf-integer-conversion-falls-back", '{"a": 12}', "$.a", "%d"),
    ("fmt-printf-hex-falls-back", '{"a": 12}', "$.a", "%x"),
    ("fmt-printf-unknown-falls-back", '{"a": 12}', "$.a", "%q"),
    ("fmt-printf-trailing-percent-falls-back", '{"a": 12}', "$.a", "%"),
    ("fmt-printf-missing-width-falls-back", '{"a": 12}', "$.a", "%-f"),
    ("fmt-printf-dot-without-digits-falls-back", '{"a": 12}', "$.a", "%.f"),
    ("fmt-plain-text", '{"a": 2.5}', "$.a", "0.00"),
    ("fmt-literal-suffix-f", '{"a": "1.5f"}', "$.a", ".2f"),
    ("fmt-hex-float", '{"a": "0x1p3"}', "$.a", ".1f"),
    ("fmt-padded-number-text", '{"a": " 2.5 "}', "$.a", ".1f"),
    ("fmt-non-number-stays", '{"a": "n/a"}', "$.a", ".2f"),
    ("fmt-bool-stays", '{"a": true}', "$.a", ".2f"),
    ("fmt-nan", '{"a": "NaN"}', "$.a", ".2f"),
    ("fmt-infinity", '{"a": "-Infinity"}', "$.a", ".2f"),
    ("csv-last-by-name", "epoch,acc\n1,0.5\n2,0.75\n", "csv:col=acc,row=last", None),
    ("csv-first-row", "epoch,acc\n1,0.5\n2,0.75\n", "csv:col=acc,row=0", None),
    ("csv-by-index", "epoch,acc\n1,0.5\n2,0.75\n", "csv:col=1,row=1", None),
    ("csv-name-case-insensitive", "Epoch, Acc \n1,0.5\n", "csv:col=acc,row=0", None),
    ("csv-crlf", "epoch,acc\r\n1,0.5\r\n2,0.75\r\n", "csv:col=acc,row=last", None),
    ("csv-cr-only", "epoch,acc\r1,0.5\r2,0.75\r", "csv:col=acc,row=last", None),
    ("csv-blank-lines", "epoch,acc\n\n1,0.5\n   \n2,0.75\n\n", "csv:col=acc,row=last", None),
    ("csv-quoted-comma", 'name,score\n"a,b",3\n', "csv:col=name,row=0", None),
    ("csv-quotes-dropped", 'name,score\n"x ""y"" z",3\n', "csv:col=name,row=0", None),
    ("csv-trim", "a,b\n 1 ,  2  \n", "csv:col=b,row=0", None),
    ("csv-selector-spaces", "a,b\n1,2\n", "csv: col=b , row=0 ", None),
    ("csv-row-last-uppercase", "a\n1\n2\n", "csv:col=a,row=LAST", None),
    ("csv-header-only", "a,b\n", "csv:col=a,row=last", None),
    ("csv-empty", "", "csv:col=a,row=last", None),
    ("csv-missing-column", "a,b\n1,2\n", "csv:col=c,row=0", None),
    ("csv-column-out-of-range", "a,b\n1,2\n", "csv:col=5,row=0", None),
    ("csv-negative-column", "a,b\n1,2\n", "csv:col=-1,row=0", None),
    ("csv-row-out-of-range", "a,b\n1,2\n", "csv:col=a,row=4", None),
    ("csv-short-row", "a,b\n1\n", "csv:col=b,row=0", None),
    ("csv-selector-missing-row", "a,b\n1,2\n", "csv:col=a", None),
    ("csv-formatted", "epoch,acc\n1,0.5\n2,0.756\n", "csv:col=acc,row=last", ".1%"),
    ("csv-unicode-header", "größe,wert\n1,2\n", "csv:col=GRÖSSE,row=0", None),
    ("unsupported-fmt-index", '{"a": 2.5}', "$.a", "%1$f"),
    ("unsupported-fmt-index-second", '{"a": 2.5}', "$.a", "%2$.1f"),
    ("unsupported-fmt-previous-flag", '{"a": 2.5}', "$.a", "%<f"),
    ("unsupported-fmt-hash-flag-f", '{"a": 2.5}', "$.a", "%#.0f"),
    ("unsupported-fmt-hash-flag-d", '{"a": 2.5}', "$.a", "%#d"),
    ("unsupported-fmt-exponent", '{"a": 2.5}', "$.a", "%e"),
    ("unsupported-fmt-general", '{"a": 2.5}', "$.a", "%g"),
    ("unsupported-fmt-string", '{"a": 2.5}', "$.a", "%s"),
    ("unsupported-fmt-boolean", '{"a": 2.5}', "$.a", "%b"),
    ("unsupported-fmt-hex-float", '{"a": 2.5}', "$.a", "%a"),
    ("unsupported-fmt-hash-code", '{"a": 2.5}', "$.a", "%h"),
    ("unsupported-fmt-newline", '{"a": 2.5}', "$.a", "%.1f%n"),
    ("unsupported-fmt-datetime", '{"a": 2.5}', "$.a", "%tY"),
    ("fmt-non-number-ignores-unsupported", '{"a": "n/a"}', "$.a", "%e"),
    ("csv-nbsp-trim", "a\n\u00a05\u00a0\n", "csv:col=a,row=0", None),
]


def values_fixture():
    cases = []
    for name, content, selector, fmt in VALUES:
        raw = fp.extract_value(content, selector)
        unsupported = False
        try:
            expected = None if raw is None else fp.format_value(raw, fmt)
        except fp.FingerprintError:
            expected, unsupported = None, True
        if name.startswith("unsupported-") != unsupported:
            raise SystemExit(f"{name}: unsupported is {unsupported}")
        case = {"name": name, "content": content, "selector": selector, "format": fmt, "extracted": raw, "expected": expected}
        if unsupported:
            case["unsupported"] = True
        cases.append(case)
    write(HERE / "values.json", {"description": "Selector and format cases for value artifacts. `expected` is the formatted value, null when no value is found.",
                                 "cases": cases})


CANON = [
    {"x": 1}, {"b": 1, "a": 2}, [1, 2, 3], "é\u0001\"\\/", 0.1, 1.0, -0.0, 1e21, 1e-7, 123456789.125, 1e300, 5e-324, 2 ** 53 - 1, True, None,
    {"z": {"b": 1, "a": 2}, "\uff5e": 1, "\U0001f600": 2}, [], {}, {"": 0},
]


def canonical_fixture():
    write(HERE / "canonical-json.json", {
        "description": "Canonical JSON (RFC 8785 subset) of params. `value` is JSON text; `canonical` is the exact output.",
        "cases": [{"value": json.dumps(v, ensure_ascii=False), "canonical": fp.canonical_json(v)} for v in CANON]})


# Git cases ---------------------------------------------------------------------------------

def git_case(name, description, files, *, init=True, commit=(), then=None, stage=(), own=(), script="scripts/train.py", ignore=None):
    case = {"name": name, "description": description, "files": files, "git": {"init": init, "commit": list(commit),
            "then_files": then or {}, "stage": list(stage)}, "script": script, "own_files": list(own)}
    if ignore is not None:
        case["git"]["gitignore"] = ignore
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        setup_git(root, case)
        st = fp.inspect_git(root / script, case["own_files"], root)
        case["expect"] = {"in_git": st.in_git, "has_commit": st.commit is not None, "dirty": st.dirty, "patch_hash": st.patch_hash}
    write(HERE / "git" / f"{name}.json", case)


def setup_git(root, case):
    put(root, case["files"])
    g = case["git"]
    if g.get("gitignore") is not None:
        (root / ".gitignore").write_text(g["gitignore"])
    env = {**os.environ, "GIT_AUTHOR_NAME": "a", "GIT_AUTHOR_EMAIL": "a@x", "GIT_COMMITTER_NAME": "a", "GIT_COMMITTER_EMAIL": "a@x",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}
    if g["init"]:
        run = lambda *a: subprocess.run(["git", *a], cwd=root, env=env, check=True, capture_output=True)
        run("init", "-q", "-b", "main")
        if g["commit"]:
            paths = list(g["commit"]) + ([".gitignore"] if g.get("gitignore") is not None else [])
            run("add", "--", *paths)
            run("commit", "-q", "-m", "init")
    put(root, g.get("then_files") or {})
    if g["init"] and g.get("stage"):
        subprocess.run(["git", "add", "--", *g["stage"]], cwd=root, env=env, check=True, capture_output=True)


def git_cases():
    base = {"scripts/train.py": t("print(1)\n"), "data/in.csv": t("a\n1\n"), "notes.txt": t("hello\n")}
    tracked = ["scripts/train.py", "data/in.csv", "notes.txt"]
    own = ["data/in.csv"]
    git_case("not-in-git", "No repository: in_git is false and nothing is dirty.", base, init=False, own=own)
    git_case("clean", "Everything committed: clean, with a commit.", base, commit=tracked, own=own)
    git_case("dirty-tracked-anywhere", "A tracked file the producer does not use is modified: the tree is dirty, and the patch holds the diff.",
             base, commit=tracked, then={"notes.txt": t("changed\n")}, own=own)
    git_case("dirty-own-input", "A tracked input is modified.", base, commit=tracked, then={"data/in.csv": t("a\n2\n")}, own=own)
    git_case("untracked-script", "The script was never added: the run used code no commit holds.",
             base, commit=["data/in.csv", "notes.txt"], own=own)
    git_case("untracked-unrelated", "An untracked file the producer does not use does not make the tree dirty.",
             base, commit=tracked, then={"scratch.txt": t("tmp\n")}, own=own)
    git_case("untracked-input", "An untracked own input makes the tree dirty; its hash is part of the patch hash.",
             base, commit=["scripts/train.py", "notes.txt"], own=own)
    git_case("untracked-glob-input", "An untracked file that matches an input glob makes the tree dirty.",
             base, commit=tracked, then={"data/new.csv": t("n\n")}, own=["data/*.csv"])
    git_case("ignored-input", "An ignored own input makes the tree dirty.", base, commit=tracked, then={"cache/x.bin": t("x")},
             own=["cache/x.bin"], ignore="cache/\n")
    git_case("no-commit-yet", "A repository with no commit: in_git is true, there is no commit, and the producer's files are untracked.",
             base, commit=[], own=own)
    git_case("staged-change", "A change that is staged with `git add` is part of `git diff HEAD`.", base, commit=tracked,
             then={"data/in.csv": t("a\n3\n")}, stage=["data/in.csv"], own=own)
    git_case("unstaged-change", "The same change left unstaged gives the same diff against HEAD, so the same patch hash as staged-change.", base,
             commit=tracked, then={"data/in.csv": t("a\n3\n")}, own=own)
    git_case("staged-new-file", "A new file that is staged is tracked, so it is not an untracked own file: it is in the diff, not in the untracked section.", base,
             commit=["scripts/train.py", "notes.txt"], then={"data/in.csv": t("a\n1\n")}, stage=["data/in.csv"], own=own)


# Records and exports -----------------------------------------------------------------------

COMMIT = "0123456789abcdef0123456789abcdef01234567"
H = lambda c: "sha256:" + c * 64
IDEA = "idea-trust-calibration-probe-k3x5q2"


def v1_record(**kw):
    d = {"producer_id": "train", "script": "scripts/train.py", "inputs": ["data/raw.csv"],
         "artifacts": [{"id": "fig", "kind": "figure", "path": "out/fig.png"}, {"id": "acc", "kind": "value", "path": "res/m.json", "selector": "$.acc", "format": ".1%"}],
         "exit_code": 0, "env_signature": None, "timestamp": "2026-10-30T09:15:00.123Z", "duration_ms": 4200,
         "stdout_file": "train-2026-10-30T09-15-00-123.out", "stderr_file": None, "timed_out": False, "cancelled": False,
         "run_id": "train-2026-10-30T09-15-00-123", "inputs_hash": H("1"), "outputs_hash": {"fig": H("2"), "acc": H("3")},
         "produced_at_commit": COMMIT, "produced_at": "2026-10-30T09:15:04.400Z", "produced_dirty": False, "in_git": True,
         "repo_root": None, "tests": [{"kb": None, "idea": IDEA, "version": 2}]}
    d.update(kw)
    return d


def v2_record(**kw):
    d = {"schema_version": 2, "run_id": "train-2026-10-31T10-00-00-001", "producer_id": "train", "runner": "acadus-exp",
         "state": "finished",
         "state_history": [{"state": "queued", "at": "2026-10-31T10:00:00.001Z"}, {"state": "running", "at": "2026-10-31T10:00:01.000Z"},
                           {"state": "finished", "at": "2026-10-31T10:00:09.500Z"}],
         "timestamp": "2026-10-31T10:00:00.001Z", "script": "scripts/train.py", "inputs": ["data/raw.csv"],
         "artifacts": [{"id": "fig", "kind": "figure", "path": "out/fig.png"}, {"id": "acc", "kind": "value", "path": "res/m.json", "selector": "$.acc", "format": ".1%"}],
         "exit_code": 0, "duration_ms": 8500, "stdout_file": "train-2026-10-31T10-00-00-001.out", "timed_out": False, "cancelled": False,
         "inputs_hash": H("a"), "outputs_hash": {"fig": H("b"), "acc": H("c")}, "produced_at_commit": COMMIT,
         "produced_at": "2026-10-31T10:00:09.700Z", "produced_dirty": False, "in_git": True,
         "tests": [{"kb": None, "idea": IDEA, "version": 2}], "fingerprint_version": 2,
         "target": {"name": "cluster", "host": {"kind": "ssh", "alias": "delftblue"},
                    "scheduler": {"kind": "slurm", "partition": "gpu-a100", "time": "04:00:00"},
                    "environment": {"kind": "apptainer", "image": "docker://ghcr.io/lab/train:2026-10"}},
         "job_id": "8123456", "command": ["apptainer", "exec", "train.sif", "python", "scripts/train.py", "--lr", "0.1"],
         "cwd": "/scratch/u/acadus/proj/train-2026-10-31T10-00-00-001", "host_name": "login1.delftblue.example",
         "params": {"lr": 0.1}, "seed": 7, "experiment_id": "exp-lr-sweep",
         "environment_identity": {"kind": "apptainer", "identity": "image=sha256:" + "d" * 64},
         "stdout_hash": H("e"), "stderr_hash": H("f"), "started_at": "2026-10-31T10:00:01.000Z", "ended_at": "2026-10-31T10:00:09.500Z"}
    d.update(kw)
    return d


def record_cases():
    cases = {
        "v1-plugin-finished": (v1_record(), "train-2026-10-30T09-15-00-123", "A record the plugin wrote in v1."),
        "v1-failed": (v1_record(exit_code=2, run_id="train-2026-10-30T09-20-00-000", timestamp="2026-10-30T09:20:00Z"), None, "Exit code 2 reads as state failed; a timestamp with no fraction."),
        "v1-timed-out": (v1_record(exit_code=1, timed_out=True), None, "A timeout reads as failed."),
        "v1-cancelled": (v1_record(exit_code=1, cancelled=True), None, "A cancelled v1 run reads as cancelled."),
        "v1-no-run-id": ({k: v for k, v in v1_record().items() if k != "run_id"}, "train-2026-10-30T09-15-00-123", "The file name stands in for a missing run_id."),
        "v1-helper-partial": ({"producer_id": "train", "script": "scripts/train.py", "inputs": [], "artifacts": [], "exit_code": 0,
                               "env_signature": {"python_version": "3.12.4", "interpreter_path": "/usr/bin/python3", "deps_hash": "0123456789abcdef"},
                               "timestamp": "2026-10-30T09:15:00"}, "train-2026-10-30T09-15-00",
                              "What the old Python helper wrote: no run id, no fingerprint, an interpreter path."),
        "v1-minimal": ({"producer_id": "p"}, "p-2026-01-01T00-00-00-000", "Only the producer id: every default applies."),
        "v1-not-in-git": (v1_record(in_git=False, produced_at_commit=None), None, "A project outside git."),
        "v2-remote-finished": (v2_record(), None, "A v2 record from a Slurm run on a cluster."),
        "v2-running": (v2_record(state="running", state_history=[{"state": "queued", "at": "2026-10-31T10:00:00.001Z"}, {"state": "running", "at": "2026-10-31T10:00:01.000Z"}],
                                 ended_at=None, duration_ms=None, exit_code=None, inputs_hash=None, outputs_hash={}), None, "A run in flight has no exit code, no fingerprint, and no end."),
    }
    for name, (rec, file_id, desc) in cases.items():
        rec = copy.deepcopy(rec)
        if name == "v2-running":
            for k in ("exit_code", "duration_ms", "ended_at", "inputs_hash"):
                rec.pop(k, None)
        loaded = rf.record_from_dict(rec, file_id)
        write(HERE / "records" / f"{name}.json", {"name": name, "description": desc, "file_id": file_id, "input": rec, "expect": {"loaded": loaded.to_dict(), "read_version": loaded.read_version}})


def export_cases():
    def ok(name, desc, record, project="demo", file_id=None):
        rec = rf.record_from_dict(copy.deepcopy(record), file_id)
        export = rf.build_export(rec, project, file_id)
        write(HERE / "exports" / f"{name}.json", {"name": name, "description": desc, "project": project, "file_id": file_id, "record": record, "expect": {"export": export}})

    def refused(name, desc, record, code, project="demo", file_id=None, repeat=None):
        case = {"name": name, "description": desc, "project": project, "file_id": file_id, "record": record, "expect": {"refused": code}}
        rec = rf.record_from_dict(copy.deepcopy(record), file_id)
        if repeat:
            case["pad_params_bytes"] = repeat
            rec.params = {"pad": "x" * repeat}
        try:
            if repeat:
                rf.export_text(rec, project)
            else:
                rf.build_export(rec, project, file_id)
        except rf.ExportRefused as e:
            assert e.code == code, (name, e.code)
        else:
            raise SystemExit(f"{name} was not refused")
        write(HERE / "exports" / f"{name}.json", case)

    ok("v1-record", "A v1 record exports as acadus-run/2 with fingerprintVersion 1 and runner built-in.", v1_record())
    ok("v2-remote", "A v2 remote run: target reduced to kinds, no cwd, command, or host name.", v2_record())
    ok("v2-dirty", "A dirty run keeps its patch hash.", v2_record(produced_dirty=True, patch_hash=H("9")))
    ok("v2-failed", "A failed run is exportable; the KB decides what to do with it.", v2_record(state="failed", exit_code=1))
    ok("v2-no-git-dirty-no-commit", "No commit and a dirty tree is exportable with a null commit.", v2_record(produced_at_commit=None, produced_dirty=True))
    ok("v2-not-in-git", "Outside git the commit is null.", v2_record(in_git=False, produced_at_commit=None))
    ok("v2-uppercase-commit", "A full commit in upper case is normalised.", v2_record(produced_at_commit=COMMIT.upper()))
    ok("v2-undeclared-output-dropped", "An outputs_hash entry for an artifact that is not declared is dropped.", v2_record(outputs_hash={"fig": H("b"), "ghost": H("c")}))
    ok("v2-backslash-paths", "Backslashes become forward slashes.", v2_record(script="scripts\\train.py", inputs=["data\\raw.csv"]))
    ok("v2-repo-root", "A nested repository is reported as `repo`; an escaping one is dropped.", v2_record(repo_root="sub\\repo"))
    ok("v2-repo-root-escaping", "A repo_root that leaves the project is dropped.", v2_record(repo_root="../other"))
    ok("project-name-cleaned", "The project name is cleaned: bad characters become -, leading punctuation goes.", v2_record(), project="_My Project!")
    ok("v2-env-signature", "env_signature keeps python_version and deps_hash, never the interpreter path.",
       v2_record(env_signature={"python_version": "3.12.4", "interpreter_path": "/usr/bin/python3", "deps_hash": "abc"}))
    refused("refused-not-finished", "A running run is not exported.", v2_record(state="running", state_history=[{"state": "queued", "at": "x"}, {"state": "running", "at": "y"}]), "not-finished")
    refused("refused-lost", "A lost run is not exported.", v2_record(state="lost"), "not-finished")
    refused("refused-no-fingerprint", "No inputs hash.", v2_record(inputs_hash=None), "no-fingerprint")
    refused("refused-blank-fingerprint", "A blank inputs hash.", v2_record(inputs_hash="  "), "no-fingerprint")
    refused("refused-no-script", "No script recorded.", v2_record(script=None), "no-script")
    refused("refused-script-outside-project", "A script outside the project is an absolute path.", v2_record(script="/home/u/other/train.py"), "path-absolute")
    refused("refused-script-drive", "A drive letter is absolute.", v2_record(script="C:\\proj\\train.py"), "path-absolute")
    refused("refused-script-escapes", "A script path with ..", v2_record(script="../x/train.py"), "path-escapes")
    refused("refused-input-escapes", "An input path with ..", v2_record(inputs=["data/../../x"]), "path-escapes")
    refused("refused-artifact-absolute", "An absolute artifact path.", v2_record(artifacts=[{"id": "fig", "kind": "figure", "path": "/tmp/fig.png"}]), "path-absolute")
    refused("refused-empty-input", "An empty input path.", v2_record(inputs=[""]), "path-invalid")
    refused("refused-no-commit-clean", "In git with no commit and a clean tree.", v2_record(produced_at_commit=None, produced_dirty=False), "no-commit-clean-tree")
    refused("refused-short-commit", "An abbreviated commit.", v2_record(produced_at_commit="0123456"), "bad-commit")
    refused("refused-bad-run-id", "A run id outside the name rule.", v2_record(run_id="bad id"), "invalid-name")
    refused("refused-bad-producer-id", "A producer id outside the name rule.", v2_record(producer_id="bad/id"), "invalid-name")
    refused("refused-bad-artifact-id", "An artifact id outside the name rule.", v2_record(artifacts=[{"id": "-x", "kind": "figure", "path": "a"}]), "invalid-name")
    refused("refused-too-many-artifacts", "More than 200 artifacts.", v2_record(artifacts=[{"id": f"a{i}", "kind": "figure", "path": f"o/{i}.png"} for i in range(201)]), "too-many-artifacts")
    refused("refused-too-many-inputs", "More than 1000 inputs.", v2_record(inputs=[f"d/{i}" for i in range(1001)]), "too-many-inputs")
    refused("refused-too-many-tests", "More than 100 tests entries.", v2_record(tests=[{"idea": IDEA, "version": i + 1} for i in range(101)]), "too-many-tests")
    refused("refused-hash-too-long", "An inputs hash over 256 characters.", v2_record(inputs_hash="sha256:" + "a" * 300), "inputs-hash-too-long")
    refused("refused-too-large", "An export over 1,000,000 bytes: a runner adds params {\"pad\": \"x\" * 1100000} to the record.", v2_record(), "too-large", repeat=1_100_000)


def main():
    for sub in ("fingerprint", "git", "records", "exports"):
        for old in (HERE / sub).glob("*.json"):
            old.unlink()
    fingerprint_cases()
    values_fixture()
    canonical_fixture()
    git_cases()
    record_cases()
    export_cases()
    print("wrote", sum(1 for _ in HERE.rglob("*.json")), "fixture files")


if __name__ == "__main__":
    sys.exit(main())
