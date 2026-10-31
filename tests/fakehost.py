"""A host that behaves like `ssh` (kind `ssh`, paths resolved on the host, hard-link sync) but runs on this machine.

`remote_pipeline` registers it as the built-in `ssh` host, so the whole remote code path (code shipping, the run
directory on the host, fetching artifacts, hashing on the host) runs in the tests without a server.
"""
import os
import shutil
from pathlib import Path

from acadus_exp.hosts.local import LocalHost, expand


class FakeSsh(LocalHost):
    kind = "ssh"
    has_git_binary = True
    corrupt_gets: tuple[str, ...] = ()  # names of files whose copy from the host is altered

    def __init__(self, spec=None):
        super().__init__(spec)
        self.warnings = []
        self.calls = []

    def run(self, argv, **kw):
        self.calls.append((list(argv), kw))
        return super().run(argv, **kw)

    def resolve(self, path):
        out = expand(path)
        assert os.path.isabs(out), out
        return out

    def has_git(self):
        return self.has_git_binary and shutil.which("git") is not None

    def put(self, local, remote, *, exclude=(), delete=False, link_dest=None, checksum=False):
        dst = Path(expand(remote))
        super().put(local, remote, exclude=exclude, delete=delete)
        if link_dest and Path(local).is_dir():
            previous = (dst / link_dest).resolve()
            if previous.is_dir():
                for path in dst.rglob("*"):
                    other = previous / path.relative_to(dst)
                    if path.is_file() and not path.is_symlink() and other.is_file() and other.read_bytes() == path.read_bytes():
                        path.unlink()
                        os.link(other, path)

    def get(self, remote, local, *, exclude=()):
        super().get(remote, local, exclude=exclude)
        if Path(remote).name in self.corrupt_gets and Path(local).is_file():
            Path(local).write_bytes(Path(local).read_bytes() + b"x")
