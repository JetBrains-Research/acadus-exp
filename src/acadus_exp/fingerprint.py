"""Fingerprint rules of run record v2: the inputs hash, the output hashes, the
environment identity, canonical JSON for params, and the dirty patch hash.

`docs/run-format.md` is the specification; this module is its reference
implementation. The parts that v1 defined (the Acadus plugin's
`FingerprintService`, `JsonSelector`, `CsvSelector`) keep their behaviour, quirks
included, so that existing fingerprints keep their meaning. Each such rule names
the Kotlin code it mirrors.
"""
from __future__ import annotations

import hashlib
import math
import os
import re
import subprocess
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Context, Decimal
from pathlib import Path

CHUNK = 1 << 20
PREFIX = "sha256:"

# Entries the IDE's virtual file system leaves out of a glob walk (its default ignore list).
IGNORED_NAMES = frozenset({".git", ".hg", ".svn", "CVS", "_svn", "__pycache__", ".DS_Store", "vssver.scc", "vssver2.scc"})
IGNORED_SUFFIXES = (".pyc", ".pyo", ".rbc", ".yarb")


class FingerprintError(Exception):
    """An input the rules cannot hash (unsupported format, unrepresentable params)."""


@dataclass
class ArtifactDecl:
    id: str
    kind: str  # "figure" or "value"
    path: str
    selector: str | None = None
    format: str | None = None

    def to_dict(self) -> dict:
        out = {"id": self.id, "kind": self.kind, "path": self.path}
        if self.selector is not None:
            out["selector"] = self.selector
        if self.format is not None:
            out["format"] = self.format
        return out

    @classmethod
    def from_dict(cls, d: dict) -> ArtifactDecl:
        return cls(d["id"], d["kind"], d["path"], d.get("selector"), d.get("format"))


@dataclass
class ProducerDecl:
    """The part of a manifest producer that the fingerprint reads."""
    id: str
    script: str
    inputs: list[str] = field(default_factory=list)
    artifacts: list[ArtifactDecl] = field(default_factory=list)
    args: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, d: dict) -> ProducerDecl:
        return cls(d["id"], d["script"], list(d.get("inputs") or []),
                   [ArtifactDecl.from_dict(a) for a in d.get("artifacts") or []],
                   list(d.get("args") or []), dict(d.get("env") or {}))


# Hashing -----------------------------------------------------------------------------------

def sha256_bytes(data: bytes) -> str:
    return PREFIX + hashlib.sha256(data).hexdigest()


def hash_file(path: str | os.PathLike, chunk: int = CHUNK) -> str:
    """`sha256:<hex>` of the file's bytes, read in chunks. Symbolic links are followed."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            block = f.read(chunk)
            if not block:
                break
            h.update(block)
    return PREFIX + h.hexdigest()


def utf16_key(s: str) -> bytes:
    """Sort key that orders strings by UTF-16 code units, as Kotlin's `String.compareTo` does."""
    return s.encode("utf-16-be", "surrogatepass")


def sorted_utf16(items) -> list[str]:
    return sorted(items, key=utf16_key)


def _utf8(s: str) -> bytes:
    return s.encode("utf-8", "surrogateescape")


# Glob matching (java.nio `glob:` syntax, as FingerprintService uses it) --------------------

def is_glob(path: str) -> bool:
    """`FingerprintService.isGlob`: any of `*`, `?`, `[`. A path with only `{` is literal."""
    return any(c in "*?[" for c in path)


def glob_to_regex(glob: str) -> re.Pattern:
    """The regular expression of `sun.nio.fs.Globs.toUnixRegexPattern`: `*` and `?` stay inside a
    path segment, `**` crosses `/`, `[...]` is a class (`!` negates), `{a,b}` alternates, `\\` escapes."""
    out = ["^"]
    i, n, in_group = 0, len(glob), False
    while i < n:
        c = glob[i]
        i += 1
        if c == "\\":
            if i == n:
                raise FingerprintError(f"glob {glob!r} ends in a backslash")
            out.append(re.escape(glob[i]))
            i += 1
        elif c == "/":
            out.append("/")
        elif c == "[":
            negated = False
            if i < n and glob[i] == "^":
                body = ["\\^"]
                i += 1
            elif i < n and glob[i] == "!":
                negated = True
                body = []
                i += 1
            else:
                body = []
            first, closed = True, False
            while i < n:
                c = glob[i]
                i += 1
                if c == "]":
                    closed = True
                    break
                if c == "/":
                    raise FingerprintError(f"glob {glob!r} has a '/' inside a character class")
                if c in "\\[&~^":
                    body.append("\\" + c)
                elif c == "-" and first:
                    body.append("\\-")
                else:
                    body.append(c)
                first = False
            if not closed:
                raise FingerprintError(f"glob {glob!r} has an unclosed '['")
            joined = "".join(body)
            out.append(f"[^{joined}/]" if negated else f"(?!/)[{joined}]")
        elif c == "{":
            if in_group:
                raise FingerprintError(f"glob {glob!r} nests '{{'")
            out.append("(?:(?:")
            in_group = True
        elif c == "}":
            if in_group:
                out.append("))")
                in_group = False
            else:
                out.append("\\}")
        elif c == ",":
            out.append(")|(?:" if in_group else ",")
        elif c == "*":
            if i < n and glob[i] == "*":
                out.append(".*")
                i += 1
            else:
                out.append("[^/]*")
        elif c == "?":
            out.append("[^/]")
        else:
            out.append(re.escape(c))
    if in_group:
        raise FingerprintError(f"glob {glob!r} has an unclosed '{{'")
    out.append("$")
    return re.compile("".join(out), re.DOTALL)


def _ignored(name: str) -> bool:
    return name in IGNORED_NAMES or name.endswith(IGNORED_SUFFIXES) or name.endswith("~")


def walk_files(root: Path):
    """Every regular file under `root` as a `/`-separated relative path, leaving out the ignored names.
    A symbolic link to a file is a file; a symbolic link to a directory is not entered."""
    root = Path(root)
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if not _ignored(d)]
        rel_dir = os.path.relpath(dirpath, root)
        for name in filenames:
            if _ignored(name):
                continue
            full = os.path.join(dirpath, name)
            if not os.path.isfile(full):
                continue
            rel = name if rel_dir == "." else f"{rel_dir}/{name}"
            yield rel.replace(os.sep, "/")


def input_paths(root: Path, producer: ProducerDecl, extra: Iterable[str] = ()) -> list[str]:
    """The paths that enter the inputs hash, sorted by UTF-16 code units and without duplicates:
    the explicit inputs, the script, each argument that does not start with `-` and names an existing
    file or folder, and every file that matches an input glob. Folders and missing paths stay in the
    list here and are skipped when hashing."""
    root = Path(root)
    explicit = [p for p in producer.inputs if not is_glob(p)]
    globs = [p for p in producer.inputs if is_glob(p)]
    paths = set(explicit) | set(extra)
    if producer.script not in producer.inputs:
        paths.add(producer.script)
    for arg in producer.args:
        if not arg.startswith("-") and os.path.exists(os.path.join(root, arg)):
            paths.add(arg)
    if globs:
        matchers = [glob_to_regex(g) for g in globs]
        for rel in walk_files(root):
            if any(m.match(rel) for m in matchers):
                paths.add(rel)
    return sorted_utf16(paths)


# Canonical JSON (RFC 8785 subset) for params ----------------------------------------------

_MAX_SAFE = 2 ** 53 - 1


def _es_number(x: float) -> str:
    """ECMAScript `Number::toString`, the number form of RFC 8785."""
    if math.isnan(x) or math.isinf(x):
        raise FingerprintError("params cannot hold NaN or infinity")
    if x == 0:
        return "0"
    sign = "-" if x < 0 else ""
    _, digits, exp = Decimal(repr(abs(x))).as_tuple()
    s = "".join(map(str, digits)).rstrip("0") or "0"
    # value = 0.s * 10**n
    n = len(digits) + exp
    k = len(s)
    if k <= n <= 21:
        body = s + "0" * (n - k)
    elif 0 < n <= 21:
        body = s[:n] + "." + s[n:]
    elif -6 < n <= 0:
        body = "0." + "0" * (-n) + s
    else:
        e = n - 1
        mant = s[0] + ("." + s[1:] if k > 1 else "")
        body = f"{mant}e{'+' if e >= 0 else '-'}{abs(e)}"
    return sign + body


def _json_string(s: str) -> str:
    out = ['"']
    for ch in s:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\b":
            out.append("\\b")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\f":
            out.append("\\f")
        elif ch == "\r":
            out.append("\\r")
        elif o < 0x20:
            out.append(f"\\u{o:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def canonical_json(value) -> str:
    """Canonical JSON of a params value: no whitespace, object keys sorted by UTF-16 code units at
    every depth, strings escaped minimally, numbers as ECMAScript prints them (so `1.0` is `1`).
    Integers beyond 2**53 - 1 are refused; pass them as strings."""
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, int):
        if abs(value) > _MAX_SAFE:
            raise FingerprintError(f"params integer {value} is beyond 2**53 - 1; pass it as a string")
        return str(value)
    if isinstance(value, float):
        return _es_number(value)
    if isinstance(value, str):
        return _json_string(value)
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(canonical_json(v) for v in value) + "]"
    if isinstance(value, dict):
        for k in value:
            if not isinstance(k, str):
                raise FingerprintError(f"params key {k!r} is not a string")
        return "{" + ",".join(_json_string(k) + ":" + canonical_json(value[k]) for k in sorted_utf16(value)) + "}"
    raise FingerprintError(f"params cannot hold a {type(value).__name__}")


# Environment identity ---------------------------------------------------------------------

ENV_KINDS = ("bare", "venv", "uv", "conda", "modules", "docker", "podman", "apptainer")


def environment_part(identity: dict) -> str:
    """The text of the environment section of the inputs hash: `kind;identity` after a NUL and
    `environment:`. `details`, when present, is informational and never hashed."""
    kind, ident = identity.get("kind"), identity.get("identity")
    if kind not in ENV_KINDS:
        raise FingerprintError(f"environment kind {kind!r} is not one of {', '.join(ENV_KINDS)}")
    if not isinstance(ident, str) or not ident:
        raise FingerprintError("environment identity needs a non-empty identity string")
    return f"\u0000environment:{kind};{ident}"


def identity_string(pairs: dict[str, str]) -> str:
    """The recommended identity string: `key=value` pairs sorted by key and joined by `;`, e.g.
    `lock=sha256:...;python=3.12.4` or `image=sha256:...`."""
    for k, v in pairs.items():
        if ";" in k or "=" in k or ";" in v:
            raise FingerprintError(f"identity pair {k!r}={v!r} holds ';' or '='")
    return ";".join(f"{k}={pairs[k]}" for k in sorted(pairs))


# The inputs hash --------------------------------------------------------------------------

def inputs_hash(root: str | os.PathLike, producer: ProducerDecl, environment: dict | None = None,
                params: dict | None = None, seed: int | None = None, *, legacy_env_signature: str | None = None,
                hashes: Mapping[str, str | None] | None = None, extra_paths: Iterable[str] = ()) -> str:
    """The inputs hash. With `legacy_env_signature` it is the v1 algorithm (`fingerprint_version` 1),
    whose last section is that string (`interpreter:<path>;version:<text>`); otherwise it is v2 and
    `environment` is required. See `docs/run-format.md`, "The inputs hash".

    `hashes` (path to hash, or None for a folder or a missing file) replaces reading the files under
    `root`; a remote run passes the hashes the host helper computed. `extra_paths` adds paths to the
    list, for inputs that exist on the host and not in `root`."""
    root = Path(root)
    h = hashlib.sha256()
    for path in input_paths(root, producer, extra_paths):
        if hashes is not None:
            digest = hashes.get(path)
            if not digest:
                continue
        else:
            full = root / path
            if not full.is_file():
                continue  # a folder or a missing path is skipped (FingerprintService: `?: continue`)
            digest = hash_file(full)
        h.update(_utf8(path))
        h.update(digest.encode("ascii"))
    if producer.args:
        h.update(_utf8("\u0000".join(producer.args)))
    if producer.env:
        h.update(_utf8("\u0000".join(f"{k}={producer.env[k]}" for k in sorted_utf16(producer.env))))
    if legacy_env_signature is not None:
        h.update(_utf8(legacy_env_signature))
    else:
        if environment is None:
            raise FingerprintError("a v2 inputs hash needs the environment identity")
        h.update(_utf8(environment_part(environment)))
        if params:
            h.update(_utf8("\u0000params:" + canonical_json(params)))
        if seed is not None:
            if isinstance(seed, bool) or not isinstance(seed, int):
                raise FingerprintError("the seed is an integer")
            h.update(_utf8(f"\u0000seed:{seed}"))
    return PREFIX + h.hexdigest()


# Values: selectors and formats ------------------------------------------------------------

class _Lit(str):
    """A JSON number kept as the text the file wrote (kotlinx keeps a number's literal)."""


def _no_constant(name):
    raise ValueError(name)


def _parse_json(text: str):
    return __import__("json").loads(text, parse_int=_Lit, parse_float=_Lit, parse_constant=_no_constant)


def _kotlin_quote(s: str) -> str:
    """kotlinx `printQuoted`: `"`, `\\`, and control characters escaped; everything else as is."""
    out = ['"']
    for ch in s:
        o = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\b":
            out.append("\\b")
        elif o < 0x20 or o == 0x7f:
            out.append(f"\\u{o:04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _kotlin_to_string(node) -> str:
    """`JsonElement.toString()`: compact JSON, numbers as written, strings quoted."""
    if node is None:
        return "null"
    if node is True:
        return "true"
    if node is False:
        return "false"
    if isinstance(node, _Lit):
        return str(node)
    if isinstance(node, str):
        return _kotlin_quote(node)
    if isinstance(node, list):
        return "[" + ",".join(_kotlin_to_string(v) for v in node) + "]"
    if isinstance(node, dict):
        return "{" + ",".join(_kotlin_quote(k) + ":" + _kotlin_to_string(v) for k, v in node.items()) + "}"
    raise TypeError(node)


def _kotlin_int(s: str) -> int | None:
    """`String.toIntOrNull()` for ASCII input: optional sign, digits, within the 32-bit range."""
    m = re.fullmatch(r"[+-]?[0-9]+", s)
    if not m:
        return None
    v = int(s)
    return v if -(2 ** 31) <= v < 2 ** 31 else None


def json_extract(content: str, selector: str) -> str | None:
    """`JsonSelector.extract`: a restricted JSONPath of dotted keys and `[index]`, after a `$` or
    `json:` prefix. A string primitive gives its text, any other primitive its literal, an object or
    array its compact JSON. None when the text is not JSON or the path does not resolve."""
    try:
        node = _parse_json(content)
    except ValueError:
        return None
    s = selector.strip()
    if s.startswith("json:"):
        s = s[5:]
    elif s.startswith("$"):
        s = s[1:]
    else:
        return None
    parts: list[tuple[str, object]] = []
    i = 0
    while i < len(s):
        if s[i] == ".":
            i += 1
            start = i
            while i < len(s) and s[i] not in ".[":
                i += 1
            if i == start:
                return None
            parts.append(("key", s[start:i]))
        elif s[i] == "[":
            i += 1
            start = i
            while i < len(s) and s[i] != "]":
                i += 1
            if i >= len(s):
                return None
            idx = _kotlin_int(s[start:i])
            if idx is None:
                return None
            parts.append(("index", idx))
            i += 1
        else:
            return None
    for kind, part in parts:
        if kind == "key":
            if not isinstance(node, dict) or part not in node:
                return None
            node = node[part]
        else:
            if not isinstance(node, list) or not 0 <= part < len(node):
                return None
            node = node[part]
    if node is None:
        return "null"
    if node is True:
        return "true"
    if node is False:
        return "false"
    if isinstance(node, (str, _Lit)) and not isinstance(node, list):
        return str(node)
    return _kotlin_to_string(node)


def kotlin_is_whitespace(ch: str) -> bool:
    """`Char.isWhitespace()`: Java whitespace or a space separator (so no-break spaces count)."""
    return ch in "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f" or unicodedata.category(ch) in ("Zs", "Zl", "Zp")


def kotlin_trim(s: str) -> str:
    a, b = 0, len(s)
    while a < b and kotlin_is_whitespace(s[a]):
        a += 1
    while b > a and kotlin_is_whitespace(s[b - 1]):
        b -= 1
    return s[a:b]


def _kotlin_lines(text: str) -> list[str]:
    return re.split(r"\r\n|\n|\r", text)


def _equals_ignore_case(a: str, b: str) -> bool:
    return len(a) == len(b) and all(x == y or x.upper() == y.upper() or x.lower() == y.lower() for x, y in zip(a, b))


def _split_csv_row(line: str) -> list[str]:
    fields, current, in_quotes = [], [], False
    for ch in line:
        if ch == '"':
            in_quotes = not in_quotes
        elif ch == "," and not in_quotes:
            fields.append("".join(current))
            current = []
        else:
            current.append(ch)
    fields.append("".join(current))
    return fields


def csv_extract(content: str, selector: str) -> str | None:
    """`CsvSelector.extract`: `csv:col=<name or index>,row=<index or last>`. Quote characters are
    dropped from fields, lines split at `,` outside quotes, blank lines skipped, the first line is
    the header, and a column name matches case-insensitively after trimming."""
    body = selector[4:] if selector.startswith("csv:") else selector
    col = row = None
    for part in (kotlin_trim(p) for p in body.strip().split(",")):
        if part.startswith("col="):
            col = part[4:]
        elif part.startswith("row="):
            row = part[4:]
    if col is None or row is None:
        return None
    lines = [ln for ln in _kotlin_lines(content) if any(not kotlin_is_whitespace(c) for c in ln)]
    if not lines:
        return None
    header = _split_csv_row(lines[0])
    rows = [_split_csv_row(ln) for ln in lines[1:]]
    if not rows:
        return None
    ci = _kotlin_int(col)
    if ci is None:
        ci = next((j for j, name in enumerate(header) if _equals_ignore_case(kotlin_trim(name), col)), -1)
        if ci < 0:
            return None
    if row.lower() == "last":
        picked = rows[-1]
    else:
        ri = _kotlin_int(row)
        if ri is None or not 0 <= ri < len(rows):
            return None
        picked = rows[ri]
    if not 0 <= ci < len(picked):
        return None
    cell = kotlin_trim(picked[ci])
    if len(cell) >= 2 and cell[0] == '"' and cell[-1] == '"':
        cell = cell[1:-1]
    return cell


def extract_value(content: str, selector: str) -> str | None:
    """`FingerprintService.extractValue`: a `csv:` prefix picks the CSV selector, anything else JSON."""
    return csv_extract(content, selector) if selector.startswith("csv:") else json_extract(content, selector)


_DOUBLE = re.compile(
    r"[\x00-\x20]*([+-]?)(NaN|Infinity|(?:(?:[0-9]+\.?[0-9]*|\.[0-9]+)(?:[eE][+-]?[0-9]+)?[fFdD]?)"
    r"|(?:0[xX](?:[0-9a-fA-F]+\.?[0-9a-fA-F]*|\.[0-9a-fA-F]+)[pP][+-]?[0-9]+[fFdD]?))[\x00-\x20]*")


def kotlin_to_double(raw: str) -> float | None:
    """`String.toDoubleOrNull()`: Java's floating-point literal grammar, including a `f` or `d`
    suffix, `NaN`, `Infinity`, and hexadecimal floats."""
    m = _DOUBLE.fullmatch(raw)
    if not m:
        return None
    sign, body = m.group(1), m.group(2)
    if body == "NaN":
        return math.nan
    if body == "Infinity":
        return -math.inf if sign == "-" else math.inf
    if body[-1] in "fFdD" and not body.lower().startswith("0x"):
        body = body[:-1]
    elif body.lower().startswith("0x") and body[-1] in "fFdD":
        body = body[:-1]
    v = float.fromhex(body) if body.lower().startswith("0x") else float(body)
    return -v if sign == "-" else v


_SPEC = re.compile(r"%([0-9]+\$)?([-#+ 0,(<]*)([0-9]+)?(\.[0-9]+)?([tT])?([a-zA-Z%])")


class _JavaFormatError(Exception):
    """`String.format` would throw; the caller then keeps the raw text."""


def _format_f(number: float, flags: str, width: int | None, precision: int | None) -> str:
    if len(set(flags)) != len(flags):
        raise _JavaFormatError("duplicate flags")
    if ("-" in flags or "0" in flags) and width is None:
        raise _JavaFormatError("missing width")
    if "-" in flags and "0" in flags:
        raise _JavaFormatError("illegal flags")
    if "+" in flags and " " in flags:
        raise _JavaFormatError("illegal flags")
    prec = 6 if precision is None else precision
    negative = math.copysign(1.0, number) < 0 and not math.isnan(number)
    if math.isnan(number) or math.isinf(number):
        text = "NaN" if math.isnan(number) else "Infinity"
        sign = "-" if negative else ("+" if "+" in flags and not math.isnan(number) else (" " if " " in flags and not math.isnan(number) else ""))
        if negative and "(" in flags:
            text, sign = "(" + text + ")", ""
        body = sign + text
        zero = False
    else:
        # Java rounds the shortest decimal digits of the double half up (not the exact binary value).
        d = Decimal(repr(abs(number)))
        ctx = Context(prec=2000, rounding=ROUND_HALF_UP)
        q = d.quantize(Decimal(1).scaleb(-prec), context=ctx)
        digits = format(q, "f")
        whole, _, frac = digits.partition(".")
        if "," in flags:
            whole = f"{int(whole):,}"
        digits = whole + ("." + frac if frac else "")
        if negative and "(" in flags:
            body, sign = digits, "("
            tail = ")"
        else:
            sign = "-" if negative else ("+" if "+" in flags else (" " if " " in flags else ""))
            tail = ""
        zero = "0" in flags
        if zero and width is not None:
            pad = max(0, width - len(sign) - len(digits) - len(tail))
            digits = "0" * pad + digits
        body = sign + digits + tail
    if width is not None and len(body) < width:
        body = body + " " * (width - len(body)) if "-" in flags else " " * (width - len(body)) + body
    return body


def java_format(fmt: str, number: float) -> str:
    """`String.format(fmt, number)` for a Double under `Locale.ROOT`, for the subset the format rules
    support: literal text, `%%`, and `%[flags][width][.precision]f` with the flags `-`, `+`, space, `0`,
    `,`, `(`. Where Java throws, `_JavaFormatError` is raised. Other valid conversions raise
    `FingerprintError` (unsupported)."""
    out, pos, consumed = [], 0, 0
    while True:
        j = fmt.find("%", pos)
        if j < 0:
            out.append(fmt[pos:])
            break
        out.append(fmt[pos:j])
        m = _SPEC.match(fmt, j)
        if not m:
            raise _JavaFormatError("unknown conversion")
        index, flags, width, prec, time_prefix, conv = m.groups()
        # Valid in Java, outside the supported set: the reference refuses instead of guessing.
        if index:
            raise FingerprintError("argument indexes (%1$f) are not supported")
        if "<" in flags:
            raise FingerprintError("the '<' flag is not supported")
        if "#" in flags:
            raise FingerprintError("the '#' flag is not supported")
        if time_prefix:
            raise FingerprintError("date and time conversions are not supported")
        w = int(width) if width else None
        p = int(prec[1:]) if prec else None
        if conv == "f":
            consumed += 1
            if consumed > 1:
                raise _JavaFormatError("missing format argument")
            out.append(_format_f(number, flags, w, p))
        elif conv == "%":
            if flags or p is not None:
                raise _JavaFormatError("illegal flags for %%")
            lit = "%"
            out.append(lit.rjust(w) if w else lit)
        elif conv in "doxXcC":
            raise _JavaFormatError("integer conversion of a double")
        elif conv in "sSbBhHeEgGaAn":
            raise FingerprintError(f"the format conversion %{conv} is not supported")
        else:
            raise _JavaFormatError("unknown conversion")
        pos = m.end()
    return "".join(out)


def format_value(raw: str, fmt: str | None) -> str:
    """`JsonSelector.formatValue`. No format, or a raw text that is not a number, stays as it is.
    The branches run in order: a format starting with `%` is a printf pattern; one ending in `%`
    is a percentage (`.1%`: the number times 100, that many decimals, and a `%`); one ending in `f`
    (`.3f`) gives that many decimals; anything else is a printf pattern. Where `String.format` throws
    the raw text is kept. Raises `FingerprintError` for a pattern outside the supported subset."""
    if fmt is None:
        return raw
    number = kotlin_to_double(raw)
    if number is None:
        return raw
    try:
        if fmt.startswith("%"):
            return java_format(fmt, number)
        if fmt.endswith("%"):
            spec = fmt[:-1]
            spec = spec[1:] if spec.startswith(".") else spec
            precision = _kotlin_int(spec)
            precision = 2 if precision is None else precision
            return java_format(f"%.{precision}f", number * 100) + "%"
        if fmt.endswith("f"):
            spec = fmt[:-1]
            spec = spec[1:] if spec.startswith(".") else spec
            precision = _kotlin_int(spec)
            precision = 2 if precision is None else precision
            return java_format(f"%.{precision}f", number)
        return java_format(fmt, number)
    except _JavaFormatError:
        return raw


def _read_text(path: Path) -> str:
    return path.read_bytes().decode("utf-8", errors="replace")


def formatted_value(root: str | os.PathLike, artifact: ArtifactDecl) -> str | None:
    """The formatted value of a value artifact with a selector, or None."""
    full = Path(root) / artifact.path
    if artifact.kind != "value" or artifact.selector is None or not full.is_file():
        return None
    extracted = extract_value(_read_text(full), artifact.selector)
    return None if extracted is None else format_value(extracted, artifact.format)


def output_hash(root: str | os.PathLike, artifact: ArtifactDecl) -> str | None:
    """`FingerprintService.outputHash`: the hash of the file's bytes, or for a value artifact with a
    selector the hash of its UTF-8 formatted value. None when the file is missing or the selector finds
    nothing (v1 wrote an empty string and dropped the entry)."""
    full = Path(root) / artifact.path
    if not full.is_file():
        return None
    if artifact.kind == "value" and artifact.selector is not None:
        text = formatted_value(root, artifact)
        return None if text is None else sha256_bytes(text.encode("utf-8"))
    return hash_file(full)


def written_since(root: str | os.PathLike, artifacts: list[ArtifactDecl], started_ms: int) -> list[ArtifactDecl]:
    """`ExecutionService.artifactsWrittenSince`: the artifacts whose file exists and was last modified
    at or after the run started (milliseconds since the epoch, mtime truncated to milliseconds)."""
    out = []
    for a in artifacts:
        full = Path(root) / a.path
        if full.is_file() and full.stat().st_mtime_ns // 1_000_000 >= started_ms:
            out.append(a)
    return out


def outputs_hash(root: str | os.PathLike, artifacts: list[ArtifactDecl], started_ms: int | None = None) -> dict[str, str]:
    """The `outputs_hash` map of a run: artifact id to hash, for the artifacts written since
    `started_ms` (all of them when None) that have a hash."""
    chosen = artifacts if started_ms is None else written_since(root, artifacts, started_ms)
    result = {}
    for a in chosen:
        h = output_hash(root, a)
        if h:
            result[a.id] = h
    return result


# Git state and the dirty patch ------------------------------------------------------------

@dataclass
class GitState:
    in_git: bool
    commit: str | None = None
    dirty: bool = False
    root: Path | None = None
    patch_hash: str | None = None
    untracked: list[str] = field(default_factory=list)  # untracked or ignored own files, relative to the repository root


FULL_COMMIT = re.compile(r"^([0-9a-f]{40}|[0-9a-f]{64})$")

DIFF_ARGS = ["-c", "core.quotepath=false", "-c", "diff.noprefix=false", "-c", "diff.mnemonicPrefix=false",
             "-c", "diff.renames=false", "diff", "--binary", "--full-index", "--no-ext-diff", "--no-textconv",
             "--no-color", "--no-renames", "HEAD", "--"]


def _git(cwd: Path, *args: str, timeout: float = 15) -> bytes | None:
    try:
        p = subprocess.run(["git", "--no-optional-locks", *args], cwd=cwd, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return p.stdout if p.returncode == 0 else None


def normalize_commit(commit: str | None) -> str | None:
    """`GitHead.normalize`: trimmed and lower-cased when it is a full object id, else None."""
    c = (commit or "").strip().lower()
    return c if FULL_COMMIT.match(c) else None


def repository_root(path: Path) -> Path | None:
    p = Path(path).absolute()
    while not p.is_dir():
        if p.parent == p:
            return None
        p = p.parent
    out = _git(p, "rev-parse", "--show-toplevel")
    text = out.decode("utf-8", "replace").strip() if out else ""
    return Path(text).resolve() if text else None


def _pathspec(path: str, base: Path, root: Path) -> str | None:
    full = (Path(path) if os.path.isabs(path) else base / path).resolve()
    try:
        rel = full.relative_to(root.resolve())
    except ValueError:
        return None
    text = rel.as_posix()
    return (":(glob)" if is_glob(path) else ":(literal)") + text


def _untracked_own_files(root: Path, specs: list[str]) -> list[str]:
    out = _git(root, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored", "--", *specs)
    if not out:
        return []
    files = []
    entries = out.decode("utf-8", "surrogateescape").split("\0")
    i = 0
    while i < len(entries):
        e = entries[i]
        i += 1
        if len(e) < 4:
            continue
        code, path = e[:2], e[3:]
        if code[0] in "RC":
            i += 1  # the original path follows
        if code not in ("??", "!!"):
            continue
        if path.endswith("/"):
            for sub in walk_all(root / path):
                files.append((Path(path) / sub).as_posix())
        else:
            files.append(path)
    return sorted_utf16(set(files))


def walk_all(directory: Path):
    for dirpath, _, filenames in os.walk(directory):
        for name in filenames:
            yield os.path.relpath(os.path.join(dirpath, name), directory).replace(os.sep, "/")


def inspect_git(script: Path, own_files: list[str], base: Path) -> GitState:
    """`GitHead.inspect`: the repository around the producer's script. The tree is dirty when a tracked
    file has changes anywhere in the repository, or when one of the producer's own files (`own_files`,
    paths relative to `base`, globs allowed) is untracked, ignored, or changed. When dirty, `patch_hash`
    is set, see `patch_hash_of`."""
    root = repository_root(script)
    if root is None:
        return GitState(in_git=False)
    head = _git(root, "rev-parse", "HEAD")
    commit = normalize_commit(head.decode() if head else None)
    status = _git(root, "status", "--porcelain=v1", "--untracked-files=no")
    dirty = bool(status and status.strip())
    specs = sorted({s for s in (_pathspec(p, base, root) for p in own_files) if s})
    untracked: list[str] = []
    if specs:
        untracked = _untracked_own_files(root, specs)
        if untracked:
            dirty = True
        elif not dirty:
            changed = _git(root, "status", "--porcelain=v1", "--untracked-files=all", "--ignored", "--", *specs)
            dirty = bool(changed and changed.strip())
    state = GitState(True, commit, dirty, root, untracked=list(untracked))
    if dirty:
        state.patch_hash = patch_hash_of(root, commit is not None, untracked)
    return state


def patch_hash_of(root: Path, has_head: bool, untracked: list[str]) -> str | None:
    """The hash of what a dirty run used that no commit holds: SHA-256 over the bytes of
    `git diff --binary --full-index HEAD` (empty before the first commit), then for each untracked or
    ignored own file in UTF-16 order `NUL "untracked:" path NUL sha256:<hex of its bytes>`. None when
    `git diff` fails (a missing patch hash says the patch could not be computed; empty output is a
    valid, empty diff)."""
    h = hashlib.sha256()
    if has_head:
        diff = _git(root, *DIFF_ARGS)
        if diff is None:
            return None
        h.update(diff)
    for rel in untracked:
        full = root / rel
        if not full.is_file():
            continue
        h.update(b"\x00untracked:" + _utf8(rel) + b"\x00" + hash_file(full).encode("ascii"))
    return PREFIX + h.hexdigest()
