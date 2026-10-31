"""The `apptainer` environment: `apptainer exec` (or `singularity`) around the command.

Settings: `image` (a `docker://` reference or the path of a `.sif` file, required), `mounts`, `nv` or
`gpus` (the NVIDIA libraries and devices, `--nv`), `cache`, `extra_args`, and `exe` (the program, for
a host where it is not on `PATH`; the program is `apptainer`, else `singularity`).

What `wrap` puts on the line, in order:

| Part | Value |
|---|---|
| `--cleanenv` | the container starts with a clean environment; variables come in by name (below) |
| `--nv` | with `nv` or `gpus` |
| `--pwd` | `/work`, or `/work/<cwd>` when the producer sets `cwd` |
| `--bind` | the code directory at `/work`, the run directory at `/acadus/run`, the `mounts` of the settings (a relative source resolves against the code directory), and the `data` mappings of the target at their own paths, read-only |
| `extra_args` | as given, before the image |
| image and command | the cached `.sif` (or the `docker://` reference when apptainer is not on the host's login `PATH`), then the command's argv |

Variables. `--cleanenv` drops the host environment, so the prelude (which the scheduler runs in the
shell that starts the command) copies each variable of the job into `APPTAINERENV_<NAME>`, which
apptainer passes in without the prefix: `export APPTAINERENV_X="$X"`. The values come from the
process environment at run time and are in no command line and no file. The `SLURM_JOB_ID` family passes when set, and with `nv`
`CUDA_VISIBLE_DEVICES` and the like, so a Slurm GPU allocation reaches the container.
`ACADUS_PROJECT_ROOT` is `/work` and `ACADUS_RUN_DIR` is `/acadus/run` inside.

The cache. `cache` (default `~/.cache/acadus-exp/apptainer`) holds `sif/` (images, one file per
digest), `oci/` (`APPTAINER_CACHEDIR`), `tmp/` (`APPTAINER_TMPDIR`), and `hash/` (sha256 of local
`.sif` files, keyed by path, size, and modification time). `APPTAINER_CACHEDIR` and `APPTAINER_TMPDIR`
are set for the job, and `SINGULARITY_*` copies of them for `singularity`.

Images. For `docker://REF`, `identity()` asks the registry for the digest of the tag (an anonymous
token, or `APPTAINER_DOCKER_USERNAME` and `APPTAINER_DOCKER_PASSWORD` of the host's environment),
pulls `docker://REPO@DIGEST` once with `apptainer pull` into `sif/<digest>.sif`, and runs from that
file. A moved tag gives a new digest and a new pull. When the registry cannot be asked, the tag is
pulled and the identity is the sha256 of the resulting file (`digest_source` in the details says
which). For a `.sif` path the identity is the sha256 of the file. The record's identity is
`image=<digest>`.
"""
from __future__ import annotations

import hashlib
import posixpath
import re
import shlex
from collections.abc import Mapping
from typing import ClassVar

from ..interfaces import API_VERSION, AcadusExpPluginError, Command, HostError, HostPath, WrappedCommand
from . import VERSION_PROBE, code_path
from .container import CODE_MOUNT, RUN_ENV, RUN_MOUNT, _cache_read, _cache_write

EXES = ("apptainer", "singularity")
INSTALL_DIRS = ("/usr/bin", "/usr/local/bin", "/opt/apptainer/bin", "/opt/singularity/bin")
PULL_TIMEOUT = 3600
TINY_IMAGE = "docker://busybox:1.36"
SLURM_ENV = ("SLURM_JOB_ID", "SLURM_JOB_NAME", "SLURM_ARRAY_JOB_ID", "SLURM_ARRAY_TASK_ID", "SLURM_CPUS_PER_TASK", "SLURM_MEM_PER_NODE")
GPU_ENV = ("CUDA_VISIBLE_DEVICES", "NVIDIA_VISIBLE_DEVICES", "GPU_DEVICE_ORDINAL", "ROCR_VISIBLE_DEVICES", "HIP_VISIBLE_DEVICES")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
DEFAULT_CACHE = "~/.cache/acadus-exp/apptainer"

# Runs on the host with its python3: prints `DIGEST=sha256:...` and `REPO=docker://...` (the reference without its tag).
DIGEST_SCRIPT = r'''
import json, re, sys, os, hashlib, urllib.request, urllib.error
ref = sys.argv[1]
assert ref.startswith("docker://"), ref
name = ref[len("docker://"):]
digest = None
if "@" in name:
    name, digest = name.split("@", 1)
tag = "latest"
last = name.rsplit("/", 1)[-1]
if ":" in last:
    name, tag = name.rsplit(":", 1)
parts = name.split("/")
if len(parts) > 1 and ("." in parts[0] or ":" in parts[0] or parts[0] == "localhost"):
    host, repo = parts[0], "/".join(parts[1:])
else:
    host, repo = "index.docker.io", name
    if "/" not in repo:
        repo = "library/" + repo
print("REPO=docker://" + name)
if digest:
    print("DIGEST=" + digest)
    sys.exit(0)
ACCEPT = ", ".join(["application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json",
                    "application/vnd.oci.image.manifest.v1+json", "application/vnd.docker.distribution.manifest.v2+json"])
url = "https://%s/v2/%s/manifests/%s" % (host, repo, tag)
def fetch(token=None, basic=None):
    req = urllib.request.Request(url, headers={"Accept": ACCEPT})
    if token:
        req.add_header("Authorization", "Bearer " + token)
    return urllib.request.urlopen(req, timeout=30)
def challenge(header):
    return dict(re.findall(r'(\w+)="([^"]*)"', header))
try:
    try:
        resp = fetch()
    except urllib.error.HTTPError as e:
        if e.code != 401:
            raise
        info = challenge(e.headers.get("WWW-Authenticate", ""))
        q = "service=%s&scope=%s" % (info.get("service", ""), info.get("scope", "repository:%s:pull" % repo))
        treq = urllib.request.Request(info["realm"] + "?" + q)
        user, pw = os.environ.get("APPTAINER_DOCKER_USERNAME"), os.environ.get("APPTAINER_DOCKER_PASSWORD")
        if user and pw:
            import base64
            treq.add_header("Authorization", "Basic " + base64.b64encode((user + ":" + pw).encode()).decode())
        tok = json.load(urllib.request.urlopen(treq, timeout=30))
        resp = fetch(tok.get("token") or tok.get("access_token"))
    digest = resp.headers.get("Docker-Content-Digest")
    if not digest:
        digest = "sha256:" + hashlib.sha256(resp.read()).hexdigest()
except Exception as e:
    sys.stderr.write("cannot ask %s for %s: %s\n" % (host, ref, e))
    sys.exit(2)
print("DIGEST=" + digest)
'''

# Prints the sha256 of a file, through a cache folder keyed by path, size, and modification time.
HASH_SCRIPT = r'''
import hashlib, os, sys
path, cache = sys.argv[1], sys.argv[2]
st = os.stat(path)
key = hashlib.sha1(("%s %d %d" % (os.path.realpath(path), st.st_size, st.st_mtime_ns)).encode()).hexdigest()
entry = os.path.join(cache, key)
try:
    print(open(entry).read().strip())
    sys.exit(0)
except IOError:
    pass
h = hashlib.sha256()
with open(path, "rb") as f:
    for block in iter(lambda: f.read(1 << 20), b""):
        h.update(block)
digest = "sha256:" + h.hexdigest()
try:
    os.makedirs(cache, exist_ok=True)
    open(entry, "w").write(digest + "\n")
except OSError:
    pass
print(digest)
'''

PULL_SCRIPT = r'''
set -e
exe="$1"; ref="$2"; dest="$3"; cache="$4"
mkdir -p "$cache/sif" "$cache/oci" "$cache/tmp"
if [ -s "$dest" ]; then echo cached; exit 0; fi
tmp="$cache/sif/.pull-$$.sif"
trap 'rm -f "$tmp"' EXIT
export APPTAINER_CACHEDIR="$cache/oci" APPTAINER_TMPDIR="$cache/tmp" SINGULARITY_CACHEDIR="$cache/oci" SINGULARITY_TMPDIR="$cache/tmp"
"$exe" pull "$tmp" "$ref" </dev/null >&2
mv -f "$tmp" "$dest"
echo pulled
'''


def digest_file_name(digest: str) -> str:
    return digest.replace(":", "-") + ".sif"


class ApptainerEnvironment:
    kind: ClassVar[str] = "apptainer"
    api_version: ClassVar[int] = API_VERSION

    def __init__(self, spec, host):
        self.spec = spec
        self.host = host
        self.code_dir: str | None = None
        self.data_mounts: tuple[str, ...] = ()
        self._exe: str | None | bool = False
        self._cache: str | None = None
        self._image: dict | None = None

    # Settings -------------------------------------------------------------------------------

    @property
    def image(self) -> str:
        return self.spec.options["image"]

    @property
    def nv(self) -> bool:
        return bool(self.spec.options.get("nv"))

    def project_python(self) -> str:
        return "python3"

    def _remote(self) -> bool:
        return self.host.kind != "local"

    def _resolve(self, path: str) -> str:
        """An absolute host path for a setting that may start with `~` or `$VAR`."""
        if path.startswith("~") or "$" in path:
            if hasattr(self.host, "resolve"):
                try:
                    return self.host.resolve(path)
                except HostError as e:
                    raise AcadusExpPluginError(f"cannot expand the path {path} on the host: {e}") from e
            import os
            return os.path.expanduser(os.path.expandvars(path))
        return path

    def _arg(self, path: str) -> str:
        return HostPath(path) if self._remote() and (path.startswith("~") or "$" in path) else path

    def cache_dir(self) -> str:
        if self._cache is None:
            self._cache = self._resolve(self.spec.options.get("cache") or DEFAULT_CACHE)
        return self._cache

    # The program ----------------------------------------------------------------------------

    def find_exe(self) -> str | None:
        """The apptainer (else singularity) program on the host, or None."""
        if self._exe is not False:
            return self._exe  # type: ignore[return-value]
        explicit = self.spec.options.get("exe")
        found: str | None = None
        if explicit:
            found = explicit
        else:
            try:
                for name in EXES:
                    res = self.host.run(["sh", "-c", 'command -v "$1"', "sh", name], timeout=30)
                    out = res.stdout.strip().splitlines()
                    if res.returncode == 0 and out and out[-1].startswith("/"):
                        found = out[-1]
                        break
                    for base in INSTALL_DIRS:
                        path = posixpath.join(base, name)
                        if self.host.run(["sh", "-c", 'test -x "$1"', "sh", path], timeout=30).returncode == 0:
                            found = path
                            break
                    if found:
                        break
            except HostError as e:
                if e.code:
                    raise
        self._exe = found
        return found

    def exe(self) -> str:
        """The program for the command line: the one found, else `apptainer` (a `setup` line may provide it at run time)."""
        return self.find_exe() or "apptainer"

    def _tool_env(self) -> dict[str, str]:
        cache = self.cache_dir()
        env = {"APPTAINER_CACHEDIR": f"{cache}/oci", "APPTAINER_TMPDIR": f"{cache}/tmp"}
        env.update({k.replace("APPTAINER", "SINGULARITY"): v for k, v in env.items()})
        return env

    # The image ------------------------------------------------------------------------------

    def _is_remote_ref(self) -> bool:
        return "://" in self.image

    def resolve_image(self) -> dict:
        """`{"ref": what exec runs, "digest": ..., "source": registry|sif|file, "pulled": bool}`. Pulls the image into the cache when it is not there."""
        if self._image is not None:
            return self._image
        if not self._is_remote_ref():
            path = self._resolve(code_path(self.code_dir, self.image, self.host))
            if not self.host.exists(path):
                raise AcadusExpPluginError(f"the image file {path} does not exist on the host")
            digest = self._file_digest(path)
            self._image = {"ref": self._arg(path), "digest": digest, "source": "file", "pulled": False}
            return self._image
        if not self.image.startswith("docker://"):
            raise AcadusExpPluginError(f"the image '{self.image}' is not supported: use a docker:// reference or the path of a .sif file")
        exe = self.find_exe()
        digest, repo, problem = self._registry_digest()
        if digest is None and exe is None:
            raise AcadusExpPluginError(f"cannot identify {self.image}: apptainer is not on the host's PATH and the registry could not be asked ({problem})")
        cache = self.cache_dir()
        if digest is not None:
            dest = f"{cache}/sif/{digest_file_name(digest)}"
            ref = f"{repo}@{digest}"
            if exe is None:  # no program here to pull with: the job runs the pinned reference itself
                self._image = {"ref": ref, "digest": digest, "source": "registry", "pulled": False}
                return self._image
            pulled = self._pull(exe, ref, dest)
            self._image = {"ref": self._arg(dest), "digest": digest, "source": "registry", "pulled": pulled}
            return self._image
        # The registry could not be asked: pull the tag and name the file by its own hash.
        staging = f"{cache}/sif/.tag-{hashlib.sha1(self.image.encode()).hexdigest()[:12]}.sif"
        self._pull(exe, self.image, staging)
        file_digest = self._file_digest(staging)
        dest = f"{cache}/sif/{digest_file_name(file_digest)}"
        mv = self.host.run(["mv", "-f", self._arg(staging), self._arg(dest)], timeout=120)
        if mv.returncode != 0:
            raise AcadusExpPluginError(f"cannot move the pulled image to {dest}: {mv.stderr.strip()}")
        self._image = {"ref": self._arg(dest), "digest": file_digest, "source": "sif", "pulled": True, "note": problem}
        return self._image

    def _registry_digest(self) -> tuple[str | None, str, str | None]:
        """`(digest, repo reference, problem)`: the digest of the image's tag from its registry."""
        try:
            res = self.host.run(["python3", "-c", DIGEST_SCRIPT, self.image], timeout=120)
        except HostError as e:
            return None, self.image, str(e)
        lines = dict(ln.split("=", 1) for ln in res.stdout.splitlines() if "=" in ln)
        if res.returncode == 0 and lines.get("DIGEST", "").startswith("sha256:"):
            return lines["DIGEST"], lines.get("REPO", self.image), None
        return None, self.image, (res.stderr or res.stdout).strip().splitlines()[-1] if (res.stderr or res.stdout).strip() else f"exit {res.returncode}"

    def _pull(self, exe: str, ref: str, dest: str) -> bool:
        try:
            res = self.host.run(["bash", "-c", PULL_SCRIPT, "acadus", self._arg(exe), ref, self._arg(dest), self._arg(self.cache_dir())], timeout=PULL_TIMEOUT)
        except HostError as e:
            raise AcadusExpPluginError(f"cannot pull {ref}: {e}") from e
        if res.returncode != 0:
            tail = (res.stderr or res.stdout).strip().splitlines()
            raise AcadusExpPluginError(f"{posixpath.basename(exe)} could not pull {ref}: {tail[-1] if tail else 'exit ' + str(res.returncode)}. Check the image name and tag, that the host can reach the registry, and `{posixpath.basename(exe)} remote login` for a private image")
        return res.stdout.strip().endswith("pulled")

    def _file_digest(self, path: str) -> str:
        try:
            res = self.host.run(["python3", "-c", HASH_SCRIPT, self._arg(path), self._arg(f"{self.cache_dir()}/hash")], timeout=1800)
        except HostError as e:
            raise AcadusExpPluginError(f"cannot hash {path} on the host: {e}") from e
        out = res.stdout.strip().splitlines()
        if res.returncode != 0 or not out or not out[-1].startswith("sha256:"):
            raise AcadusExpPluginError(f"cannot hash {path} on the host: {(res.stderr or res.stdout).strip()[-200:]}")
        return out[-1]

    # wrap -----------------------------------------------------------------------------------

    def _binds(self, run_dir: str) -> list[str]:
        code = self.code_dir
        if not code:
            raise AcadusExpPluginError("the apptainer environment needs the code directory")
        if not self._remote():
            import os
            code, run_dir = os.path.expanduser(code), os.path.expanduser(run_dir)
        for p in (code, run_dir):
            if "," in p or ":" in p:
                raise AcadusExpPluginError(f"{p} contains ',' or ':', which --bind cannot take; use a folder without them")
        binds = [f"{code}:{CODE_MOUNT}", f"{run_dir}:{RUN_MOUNT}"]
        for m in (*self.spec.options.get("mounts", ()), *self.data_mounts):
            source, _, rest = m.partition(":")
            source = self._resolve(code_path(code, source, self.host))
            target, _, mode = rest.partition(":")
            modes = [x for x in mode.split(",") if x in ("ro", "rw")]
            if "," in source or ":" in source:
                raise AcadusExpPluginError(f"{source} contains ',' or ':', which --bind cannot take")
            binds.append(f"{source}:{target}" + (f":{modes[0]}" if modes else ""))
        return binds

    def _prelude(self, names: list[str]) -> tuple[str, ...]:
        cache = self.cache_dir()
        lines = [f"mkdir -p {shlex.quote(cache)}/oci {shlex.quote(cache)}/tmp"]
        for n in names:
            lines.append(f'if [ "${{{n}+x}}" = x ]; then export APPTAINERENV_{n}="${n}"; fi')
        lines.append(f"export APPTAINERENV_ACADUS_PROJECT_ROOT={CODE_MOUNT} APPTAINERENV_ACADUS_RUN_DIR={RUN_MOUNT}")
        return tuple(lines)

    def wrap(self, command: Command, *, run_dir: str) -> WrappedCommand:
        cwd = CODE_MOUNT
        if command.cwd:
            cwd = posixpath.normpath(posixpath.join(CODE_MOUNT, command.cwd))
            if cwd != CODE_MOUNT and not cwd.startswith(CODE_MOUNT + "/"):
                raise AcadusExpPluginError(f"the working directory '{command.cwd}' leaves the code directory, which is all an apptainer container sees")
        image = self.resolve_image()
        names = sorted({*command.env, *RUN_ENV, *SLURM_ENV, *(GPU_ENV if self.nv else ())})
        names = [n for n in names if _ENV_NAME.match(n) and n not in ("ACADUS_PROJECT_ROOT", "ACADUS_RUN_DIR")]
        argv: list[str] = [self._arg(self.exe()), "exec", "--cleanenv"]
        if self.nv:
            argv.append("--nv")
        argv += ["--pwd", cwd]
        for b in self._binds(run_dir):
            argv += ["--bind", b]
        argv += [*self.spec.options.get("extra_args", ()), image["ref"], *command.argv]
        return WrappedCommand(tuple(argv), self._prelude(names), self._tool_env())

    # identity -------------------------------------------------------------------------------

    def _python_in_image(self, digest: str, ref) -> tuple[str | None, str | None]:
        cache = _cache_read()
        if digest in cache:
            return (cache[digest] or None), (None if cache[digest] else "neither python3 nor python runs in the image")
        exe = self.exe()
        for py in ("python3", "python"):
            try:
                res = self.host.run([self._arg(exe), "exec", "--cleanenv", ref, py, "-c", VERSION_PROBE], env=self._tool_env(), timeout=1800)
            except HostError:
                continue
            out = res.stdout.strip().splitlines()
            if res.returncode == 0 and out:
                _cache_write(digest, out[-1])
                return out[-1], None
        return None, "neither python3 nor python runs in the image"

    def identity(self) -> Mapping[str, str | None]:
        image = self.resolve_image()
        digest = image["digest"]
        out: dict[str, str | None] = {"image_digest": digest, "interpreter_version": None, "lockfile_hash": None, "image": self.image,
                                      "digest_source": image["source"]}
        if image.get("note"):
            out["registry_problem"] = image["note"]
        if self.find_exe() is None:
            out["problem"] = ("apptainer is not on the host's login PATH, so the image is not pulled or probed here; "
                              "the job runs the pinned reference and a `setup` line has to provide apptainer")
            out["interpreter_version"] = None
            return out
        version, problem = self._python_in_image(digest, image["ref"])
        out["interpreter_version"] = version
        if problem:
            out["problem"] = problem
        try:
            v = self.host.run([self._arg(self.exe()), "--version"], timeout=30)
            if v.returncode == 0:
                out["tool_version"] = v.stdout.strip()
        except HostError:
            pass
        return out

    # check ----------------------------------------------------------------------------------

    def check(self) -> list[dict]:
        out: list[dict] = []
        exe = self.find_exe()
        if exe is None:
            return [{"check": "apptainer", "status": "failed",
                     "message": "neither apptainer nor singularity was found on the host (PATH, /usr/bin, /usr/local/bin); load it in `setup`, or set `exe`"}]
        try:
            v = self.host.run([self._arg(exe), "--version"], timeout=60)
        except HostError as e:
            return [{"check": "apptainer", "status": "failed", "message": f"{exe} does not run: {e}"}]
        if v.returncode != 0:
            return [{"check": "apptainer", "status": "failed", "message": f"`{exe} --version` failed"}]
        out.append({"check": "apptainer", "status": "ok", "message": f"{v.stdout.strip()} at {exe}"})
        cache = self.cache_dir()
        probe = self.host.run(["sh", "-c", 'mkdir -p "$1" "$1/oci" "$1/tmp" "$1/sif" && t=$(mktemp "$1/.acadus-check.XXXXXX") && rm -f -- "$t"', "sh", self._arg(cache)], timeout=60)
        out.append({"check": "cache", "status": "ok" if probe.returncode == 0 else "failed",
                    "message": f"the cache folder {cache} is writable" if probe.returncode == 0 else f"the cache folder {cache} is not writable: {probe.stderr.strip()[-150:]}"})
        out.append(self._image_check())
        if self.nv:
            smi = self.host.run(["sh", "-c", "command -v nvidia-smi"], timeout=30)
            out.append({"check": "gpus", "status": "ok" if smi.returncode == 0 else "warning",
                        "message": "nv is set; nvidia-smi is on the host" if smi.returncode == 0 else "nv is set, but nvidia-smi is not on the host's PATH (a GPU node may have it)"})
        for m in (*self.spec.options.get("mounts", ()), *self.data_mounts):
            source = m.partition(":")[0]
            path = code_path(self.code_dir, source, self.host)
            if not self.host.exists(path):
                out.append({"check": "mounts", "status": "warning", "message": f"the mount source {path} does not exist"})
        return out

    def _image_check(self) -> dict:
        """The image, and whether user namespaces work: a trivial `exec` of the image if it is cached or local, else of a tiny image."""
        exe = self.exe()
        try:
            if self._is_remote_ref():
                digest, repo, problem = self._registry_digest()
                cached = False
                ref = None
                if digest is not None:
                    dest = f"{self.cache_dir()}/sif/{digest_file_name(digest)}"
                    cached = self.host.exists(dest)
                    ref = dest if cached else None
                    what = f"{self.image} is {digest}" + (" (cached)" if cached else "; the first run pulls it")
                else:
                    what = f"the registry could not be asked about {self.image} ({problem}); the run pulls the tag"
            else:
                path = self._resolve(code_path(self.code_dir, self.image, self.host))
                if not self.host.exists(path):
                    return {"check": "image", "status": "failed", "message": f"the image file {path} does not exist on the host"}
                ref, what = path, f"{path} exists"
            tiny = ref is None
            res = self.host.run([self._arg(exe), "exec", "--cleanenv", self._arg(ref) if ref else TINY_IMAGE, "true"], env=self._tool_env(), timeout=900)
        except (HostError, AcadusExpPluginError) as e:
            return {"check": "image", "status": "failed", "message": str(e)}
        if res.returncode == 0:
            return {"check": "image", "status": "ok", "message": f"{what}; `apptainer exec` of {'a tiny image' if tiny else 'it'} works, so user namespaces or setuid mode are available"}
        text = (res.stderr or res.stdout).strip()
        tail = text.splitlines()[-1] if text else f"exit {res.returncode}"
        if re.search(r"namespace|permission denied|setuid|operation not permitted|fuse", text, re.I):
            return {"check": "image", "status": "failed", "message": f"{what}; `apptainer exec` failed, which points to user namespaces: {tail}"}
        return {"check": "image", "status": "warning", "message": f"{what}; the test `apptainer exec` failed ({tail}), so user namespaces are not confirmed"}
