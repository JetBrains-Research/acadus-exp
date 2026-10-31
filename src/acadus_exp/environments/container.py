"""The shared base of the `docker` and `podman` environments.

`wrap` turns a command into `<tool> run --rm ...`. The host helper runs outside the container: it
starts the `docker run` or `podman run` process, which is the job's command, so `status.json`, the
logs, the output hashes, and the cancel signal path are the ones of every other environment, and the
host needs no Python inside the image for them. (Running the helper inside the container, for a host
without `python3`, is not built.)

What `wrap` puts on the line, in order:

| Part | Value |
|---|---|
| name | `acadus-<run id>` (characters Docker does not accept become `_`), so `cleanup` can remove the container |
| `--init` | a small init process runs as PID 1 and forwards SIGTERM, so the helper's cancel signal stops the command inside |
| user | docker: `--user UID:GID` of the invoking user (and `HOME=/tmp`), so files written to the mounted folders belong to that user. podman: nothing, a rootless podman maps the invoking user to the container's root, which gives the same ownership. `user: "UID:GID"` forces a mapping (podman adds `--userns=keep-id`); `user: false` adds none |
| mounts | the code directory at `/work` (also the working directory) and the run directory at `/acadus/run` (`--mount type=bind`, so a `:` in a path is fine), then the `mounts` of the settings (relative sources resolve against the code directory) and `data_mounts` |
| GPUs | docker `--gpus all` (or a count, or `"device=0,1"`); podman CDI devices `--device nvidia.com/gpu=all` (or one per index) |
| variables | `-e NAME` for every variable of the command (the value comes from the helper's own environment, never from the argument list), plus the run's `ACADUS_RUN_ID`, `ACADUS_PRODUCER_ID`, `ACADUS_SEED`, and the literal `ACADUS_PROJECT_ROOT=/work` and `ACADUS_RUN_DIR=/acadus/run` |
| `extra_args` | the settings' `extra_args`, as given |
| image and command | the `image` setting, then the command's argv |

Identity: `image_digest` (the image's content digest: the first repository digest, else the image
id; the digest of a tag is looked up every run, so a moved tag changes the identity),
`interpreter_version` (the version of `python3` or `python` inside the image, from one short
container run that is cached per digest in the user's cache folder), and informational `image`,
`tool_version`. The run record's identity is `image=<digest>` (see `docs/run-format.md`); the Python
version goes into the record's details and its `env_signature`.

Pull policy (`pull`): `missing` pulls only when the image is not present, `always` pulls on every
run, `never` fails when the image is not present.
"""
from __future__ import annotations

import json
import os
import posixpath
import re
from collections.abc import Mapping
from pathlib import Path
from typing import ClassVar

from ..interfaces import API_VERSION, AcadusExpPluginError, Command, HostError, WrappedCommand
from . import VERSION_PROBE, code_path

CODE_MOUNT = "/work"
RUN_MOUNT = "/acadus/run"
RUN_ENV = ("ACADUS_RUN_ID", "ACADUS_PRODUCER_ID", "ACADUS_SEED")
PULL_TIMEOUT = 3600
_NAME_BAD = re.compile(r"[^A-Za-z0-9_.-]")
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")


def cache_file() -> Path:
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return Path(base) / "acadus-exp" / "image-python.json"


def _cache_read() -> dict:
    try:
        data = json.loads(cache_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _cache_write(key: str, value: str) -> None:
    data = _cache_read()
    data[key] = value
    try:
        path = cache_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass  # a cache that cannot be written only costs another probe


def gpu_devices(spec: str) -> list[str]:
    """The device indices behind a `gpus` setting that is a count (`2` is `0,1`) or a list (`0,1`, `device=0,1`)."""
    text = spec.strip()
    if text.startswith("device="):
        text = text[len("device="):]
    elif text.isdigit():
        return [str(i) for i in range(int(text))]
    return [d.strip() for d in text.split(",") if d.strip()]


class ContainerEnvironment:
    """Base class; `DockerEnvironment` and `PodmanEnvironment` set `kind` and `tool`."""

    kind: ClassVar[str] = ""
    tool: ClassVar[str] = ""
    api_version: ClassVar[int] = API_VERSION

    def __init__(self, spec, host):
        self.spec = spec
        self.host = host
        self.code_dir: str | None = None
        # The hook for `data` mappings of a target: extra `SOURCE:/TARGET[:MODE]` mounts the caller sets before `wrap`.
        self.data_mounts: tuple[str, ...] = ()
        self._digest: str | None = None
        self._ids: tuple[str, str] | None = None

    # Settings ---------------------------------------------------------------------------

    @property
    def image(self) -> str:
        return self.spec.options["image"]

    @property
    def pull_policy(self) -> str:
        return self.spec.options.get("pull", "missing")

    @property
    def gpus(self) -> str | None:
        return self.spec.options.get("gpus")

    def project_python(self) -> str:
        return "python3"

    def container_name(self, run_dir: str) -> str:
        return "acadus-" + _NAME_BAD.sub("_", posixpath.basename(run_dir.rstrip("/")) or "run")

    # Host calls -------------------------------------------------------------------------

    def _run(self, *args: str, timeout: float = 120):
        return self.host.run([self.tool, *args], timeout=timeout)

    def _uid_gid(self) -> str:
        if self._ids is None:
            if self.host.kind == "local" and hasattr(os, "getuid"):
                self._ids = (str(os.getuid()), str(os.getgid()))
            else:
                try:
                    uid, gid = self.host.run(["id", "-u"], timeout=30), self.host.run(["id", "-g"], timeout=30)
                except HostError as e:
                    raise AcadusExpPluginError(f"cannot look up the user id on the host for the container's user mapping: {e}") from e
                if uid.returncode != 0 or gid.returncode != 0:
                    raise AcadusExpPluginError("`id` failed on the host; set `user: false` or `user: \"UID:GID\"` for the container")
                self._ids = (uid.stdout.strip(), gid.stdout.strip())
        return ":".join(self._ids)

    # wrap -------------------------------------------------------------------------------

    def _user_args(self) -> tuple[list[str], list[str]]:
        """The user mapping arguments and the extra `-e` ones."""
        setting = self.spec.options.get("user", "auto")
        if setting == "off":
            return [], []
        if setting == "auto":
            if self.kind != "docker":
                return [], []
            return ["--user", self._uid_gid()], ["-e", "HOME=/tmp"]
        args = ["--user", setting]
        if self.kind == "podman":
            args.insert(0, "--userns=keep-id")
        return args, ["-e", "HOME=/tmp"]

    def _gpu_args(self) -> list[str]:
        spec = self.gpus
        if not spec:
            return []
        if self.kind == "docker":
            if spec == "all":
                return ["--gpus", "all"]
            devices = gpu_devices(spec)
            if spec.strip().isdigit():
                return ["--gpus", spec.strip()]
            return ["--gpus", '"device=' + ",".join(devices) + '"']
        out: list[str] = []
        if spec == "all":
            return ["--device", "nvidia.com/gpu=all"]
        for d in gpu_devices(spec):
            out += ["--device", f"nvidia.com/gpu={d}"]
        return out

    def _mount_args(self, run_dir: str) -> tuple[list[str], list[str]]:
        code = self.code_dir
        if not code:
            raise AcadusExpPluginError(f"the {self.kind} environment needs the code directory")
        remote = self.host.kind != "local"
        sources = [code, run_dir] if remote else [os.path.expanduser(code), os.path.expanduser(run_dir)]
        for p in sources:
            if "," in p:
                raise AcadusExpPluginError(f"{p} contains ',', which {self.tool} cannot mount; use a folder without it")
        args = ["--mount", f"type=bind,source={sources[0]},target={CODE_MOUNT}",
                "--mount", f"type=bind,source={sources[1]},target={RUN_MOUNT}"]
        for m in (*self.spec.options.get("mounts", ()), *self.data_mounts):
            source, _, rest = m.partition(":")
            if source.startswith(("/", ".", "~")):
                source = self._host_path(code_path(code, source, self.host))  # a path; a bare name is a named volume
                sources.append(source)
            args += ["-v", f"{source}:{rest}"]
        return args, sources

    def _host_path(self, path: str) -> str:
        """`path` as an absolute path on the host. On a remote host `~/` and `$VAR` are expanded by the host's shell,
        since the container tool reads the path as a plain argument."""
        if self.host.kind != "local" and path.startswith(("~", "$")) and hasattr(self.host, "resolve"):
            cache = self.__dict__.setdefault("_resolved", {})
            if path not in cache:
                try:
                    cache[path] = self.host.resolve(path)
                except HostError as e:
                    raise AcadusExpPluginError(f"cannot expand the path {path} on the host: {e}") from e
            return cache[path]
        return path

    def wrap(self, command: Command, *, run_dir: str) -> WrappedCommand:
        name = self.container_name(run_dir)
        cwd = CODE_MOUNT
        if command.cwd:
            cwd = posixpath.normpath(posixpath.join(CODE_MOUNT, command.cwd))
            if cwd != CODE_MOUNT and not cwd.startswith(CODE_MOUNT + "/"):
                raise AcadusExpPluginError(f"the working directory '{command.cwd}' leaves the code directory, which is all a {self.kind} container sees")
        user_args, user_env = self._user_args()
        mount_args, sources = self._mount_args(run_dir)
        names = [n for n in sorted({*command.env, *RUN_ENV}) if _ENV_NAME.match(n)]
        env_args: list[str] = []
        for n in names:
            if n != "HOME" or not user_env:
                env_args += ["-e", n]
        env_args += ["-e", f"ACADUS_PROJECT_ROOT={CODE_MOUNT}", "-e", f"ACADUS_RUN_DIR={RUN_MOUNT}", *user_env]
        argv = [self.tool, "run", "--rm", "--init", "--name", name, *user_args, *mount_args, "-w", cwd,
                *self._gpu_args(), *env_args, *self.spec.options.get("extra_args", ()), self.image, *command.argv]
        return WrappedCommand(tuple(argv), mounts=tuple(sources))

    def cleanup(self, run_dir: str) -> None:
        """Removes the run's container if it is still there (a cancelled or timed-out run whose `run` process was killed). Idempotent."""
        try:
            self._run("rm", "-f", self.container_name(run_dir), timeout=60)
        except HostError:
            pass

    # identity ---------------------------------------------------------------------------

    def _inspect(self) -> str | None:
        res = self._run("image", "inspect", "--format", "{{.Id}} {{json .RepoDigests}}", self.image, timeout=60)
        if res.returncode != 0:
            return None
        image_id, _, rest = res.stdout.strip().partition(" ")
        try:
            digests = json.loads(rest) or []
        except ValueError:
            digests = []
        for d in digests:
            if "@" in d:
                return d.split("@", 1)[1]
        if not image_id:
            return None
        return image_id if ":" in image_id else "sha256:" + image_id

    def _pull(self) -> None:
        try:
            res = self._run("pull", "--quiet", self.image, timeout=PULL_TIMEOUT)
        except HostError as e:
            raise AcadusExpPluginError(f"cannot pull {self.image}: {e}") from e
        if res.returncode != 0:
            tail = (res.stderr or res.stdout).strip().splitlines()
            raise AcadusExpPluginError(f"{self.tool} could not pull {self.image}: {tail[-1] if tail else 'exit ' + str(res.returncode)}. Check the image name and tag, that the host can reach the registry, and run `{self.tool} login` there for a private image")

    def image_digest(self) -> str:
        """The content digest of the image, pulling it first when the pull policy asks for it."""
        if self._digest:
            return self._digest
        try:
            if self.pull_policy == "always":
                self._pull()
            digest = self._inspect()
            if digest is None:
                if self.pull_policy == "never":
                    raise AcadusExpPluginError(f"the image {self.image} is not present and pull is 'never'; run `{self.tool} pull {self.image}`")
                self._pull()
                digest = self._inspect()
        except HostError as e:
            raise AcadusExpPluginError(f"cannot ask {self.tool} about {self.image}: {e}") from e
        if digest is None:
            raise AcadusExpPluginError(f"{self.tool} has no image {self.image} after pulling it")
        self._digest = digest
        return digest

    def _python_in_image(self, digest: str) -> tuple[str | None, str | None]:
        cache = _cache_read()
        if digest in cache:
            return (cache[digest] or None), (None if cache[digest] else "neither python3 nor python runs in the image")
        for exe in ("python3", "python"):
            try:
                res = self._run("run", "--rm", "--entrypoint", exe, self.image, "-c", VERSION_PROBE, timeout=600)
            except HostError:
                continue
            out = res.stdout.strip().splitlines()
            if res.returncode == 0 and out:
                _cache_write(digest, out[-1])
                return out[-1], None
        _cache_write(digest, "")
        return None, "neither python3 nor python runs in the image"

    def identity(self) -> Mapping[str, str | None]:
        digest = self.image_digest()
        version, problem = self._python_in_image(digest)
        out: dict[str, str | None] = {"image_digest": digest, "interpreter_version": version, "lockfile_hash": None, "image": self.image}
        try:
            v = self._run("--version", timeout=30)
            if v.returncode == 0:
                out["tool_version"] = v.stdout.strip()
        except HostError:
            pass
        if problem:
            out["problem"] = problem
        return out

    # check ------------------------------------------------------------------------------

    def _gpu_check(self) -> dict:
        if self.kind == "docker":
            res = self._run("info", "--format", "{{json .Runtimes}}", timeout=60)
            if res.returncode == 0 and "nvidia" in res.stdout:
                return {"check": "gpus", "status": "ok", "message": f"gpus: {self.gpus}; docker has the nvidia runtime"}
            smi = self.host.run(["nvidia-smi", "-L"], timeout=30) if self._can("nvidia-smi") else None
            hint = "nvidia-smi sees a GPU but docker lists no nvidia runtime (install the NVIDIA Container Toolkit)" if smi and smi.returncode == 0 else "no nvidia runtime in docker and no GPU found; the run will fail unless a GPU is present"
            return {"check": "gpus", "status": "warning", "message": f"gpus: {self.gpus}; {hint}"}
        try:
            res = self.host.run(["nvidia-ctk", "cdi", "list"], timeout=60)
        except HostError:
            res = None
        if res is not None and res.returncode == 0 and "nvidia.com/gpu" in res.stdout:
            return {"check": "gpus", "status": "ok", "message": f"gpus: {self.gpus}; CDI lists NVIDIA devices"}
        return {"check": "gpus", "status": "warning", "message": f"gpus: {self.gpus}; no NVIDIA CDI devices found (generate them with `nvidia-ctk cdi generate --output=/etc/cdi/nvidia.yaml`); the run will fail unless a GPU is present"}

    def _can(self, exe: str) -> bool:
        try:
            return self.host.run([exe, "--version"], timeout=30).returncode in (0, 1, 2)
        except HostError:
            return False

    def check(self) -> list[dict]:
        out: list[dict] = []
        try:
            v = self._run("--version", timeout=30)
            ok = v.returncode == 0
        except HostError:
            ok, v = False, None
        if not ok:
            return [{"check": self.tool, "status": "failed", "message": f"{self.tool} is not on PATH (install it, or choose another environment)"}]
        out.append({"check": self.tool, "status": "ok", "message": v.stdout.strip()})
        out.extend(self._daemon_check())
        if out[-1]["status"] == "failed":
            return out
        out.append(self._image_check())
        if self.gpus:
            out.append(self._gpu_check())
        for m in (*self.spec.options.get("mounts", ()), *self.data_mounts):
            source = m.partition(":")[0]
            if source.startswith(("/", ".", "~")):
                path = code_path(self.code_dir, source, self.host)
                if not self.host.exists(path):
                    out.append({"check": "mounts", "status": "warning", "message": f"the mount source {path} does not exist"})
        return out

    def _daemon_check(self) -> list[dict]:
        raise NotImplementedError

    def _image_check(self) -> dict:
        try:
            present = self._inspect() is not None
        except HostError as e:
            return {"check": "image", "status": "failed", "message": str(e)}
        if present:
            return {"check": "image", "status": "ok", "message": f"{self.image} is present (pull: {self.pull_policy})"}
        if self.pull_policy == "never":
            return {"check": "image", "status": "failed", "message": f"{self.image} is not present and pull is 'never'"}
        try:
            res = self._run("manifest", "inspect", self.image, timeout=60)
            found = res.returncode == 0
        except HostError:
            found = False
        if found:
            return {"check": "image", "status": "ok", "message": f"{self.image} is not present; the registry has it and the first run pulls it"}
        return {"check": "image", "status": "warning", "message": f"{self.image} is not present and the registry did not confirm it (no network, no login, or a wrong name); the first run tries to pull it"}
