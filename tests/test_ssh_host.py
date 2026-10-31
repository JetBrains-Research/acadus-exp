"""The ssh host without a server: quoting, the commands it builds, error mapping, and how secrets travel."""
import shlex
import subprocess

import pytest

from acadus_exp.compute import HostSpec
from acadus_exp.hosts import ssh
from acadus_exp.hosts.ssh import SshHost, backslash_path, classify, quote_arg, quote_path, split_path
from acadus_exp.interfaces import HostError, HostPath


def words(text: str) -> list[str]:
    """What a POSIX shell makes of `text` when HOME=/home/u and USER=alice, which is what `bash -c 'printf %s\\\\n ...'` would print."""
    env = {"HOME": "/home/u", "USER": "alice"}
    out = subprocess.run(["bash", "-c", f"printf '%s\\n' {text}"], capture_output=True, text=True, env=env, check=True).stdout
    return out.splitlines()


@pytest.mark.parametrize("path,expected", [
    ("/plain/path", "/plain/path"),
    ("/with space/and 'quote'/and\"dq\"", "/with space/and 'quote'/and\"dq\""),
    ("~/runs/my dir", "/home/u/runs/my dir"),
    ("$HOME/runs/x y", "/home/u/runs/x y"),
    ("/data/$USER/acadus", "/data/alice/acadus"),
    ("/data/${USER}/a b", "/data/alice/a b"),
    ("/data/${NOPE:-fallback}/x", "/data/fallback/x"),
    ("/semi;colon/$(echo hacked)/`id`", "/semi;colon/$(echo hacked)/`id`"),
    ("/star/*/glob", "/star/*/glob"),
])
def test_quote_path_expands_variables_and_quotes_the_rest(path, expected):
    assert words(quote_path(path)) == [expected]


def test_quote_path_keeps_a_literal_dollar_that_is_not_a_reference():
    assert words(quote_path("/a/$/b")) == ["/a/$/b"]


def test_a_hostpath_is_expanded_in_argv_and_a_plain_string_is_literal():
    line = " ".join(quote_arg(a) for a in ["echo", HostPath("~/x y"), "$HOME", "~/z"])
    assert words(line) == ["echo", "/home/u/x y", "$HOME", "~/z"]


def test_backslash_path_survives_rsync_path_quoting():
    for p in ("/a b/c", "/it's/$d", "~/x y", "/data/$USER/x z"):
        # rsync-path text is parsed by a shell as one word
        assert len(words(backslash_path(p))) == 1
    assert words(backslash_path("/it's a/b")) == ["/it's a/b"]
    assert words(backslash_path("~/x y")) == ["/home/u/x y"]
    assert words(backslash_path("/data/$USER/x z")) == ["/data/alice/x z"]


def test_split_path():
    assert split_path("/a/b/c.txt") == ("/a/b", "c.txt")
    assert split_path("~/x") == ("~", "x")
    assert split_path("/x") == ("/", "x")
    assert split_path("rel") == (".", "rel")


class Recorder:
    """Stands in for the local ssh, scp, and rsync processes."""

    def __init__(self, results=None):
        self.calls = []
        self.results = list(results or [])

    def __call__(self, cmd, stdin, timeout):
        self.calls.append((cmd, stdin, timeout))
        return self.results.pop(0) if self.results else (0, b"", b"")


@pytest.fixture
def rec(monkeypatch):
    r = Recorder()
    monkeypatch.setattr(ssh, "_run_process", r)
    return r


def host(**kw):
    h = SshHost(HostSpec("ssh", "box", kw.get("user"), kw.get("port")))
    return h


def test_connection_options(rec):
    h = host(user="bob", port=2222)
    h.run(["true"])
    cmd = rec.calls[0][0]
    joined = " ".join(cmd)
    assert cmd[0] == "ssh" and cmd[-2] == "box"
    for opt in ("BatchMode=yes", "ControlMaster=auto", "ControlPersist=300", "ConnectTimeout=20"):
        assert f"-o {opt}" in joined
    control = [c for c in cmd if c.startswith("ControlPath=")][0].split("=", 1)[1]
    assert control.startswith("/tmp/acx-") and len(control) < 60  # a short path inside a private folder
    assert "-l bob" in joined and "-p 2222" in joined
    h.close()


def test_run_quotes_argv_and_changes_directory(rec):
    h = host()
    h.run(["python3", "-c", "print('a b')", HostPath("~/my dir/x")], cwd="/data/$USER/work dir")
    command = rec.calls[0][0][-1]
    assert command.startswith("cd /data/\"$USER\"'/work dir' && python3 -c ")
    assert command.endswith(" ~/'my dir/x'")
    h.close()


def test_environment_values_are_not_in_the_command_line(rec):
    h = host()
    secret = "hunter2'; rm -rf / #"
    h.run(["train", "--flag"], cwd="/w", env={"TOKEN": secret, "OTHER": "v"}, stdin="payload\n")
    cmd, stdin, _ = rec.calls[0]
    assert all(secret not in part and "hunter2" not in part for part in cmd)
    assert cmd[-1] == f"bash -c {shlex.quote(ssh.LOADER)}"
    script, _, rest = stdin.partition(b"\0")
    text = script.decode()
    assert f"export TOKEN={shlex.quote(secret)}" in text and "cd /w || exit 1" in text and text.rstrip().endswith("exec train --flag")
    assert rest == b"payload\n"  # what follows the NUL is the command's own input
    h.close()


def test_the_loader_runs_the_script_and_leaves_the_rest_of_stdin(tmp_path):
    script = SshHost.script(["sh", "-c", 'echo "$TOKEN"; cat'], str(tmp_path), {"TOKEN": "it's \"x\" $y"})
    p = subprocess.run(["bash", "-c", ssh.LOADER], input=script + b"rest of input\n", capture_output=True)
    assert p.stdout == b"it's \"x\" $y\nrest of input\n"


def test_a_bad_variable_name_is_refused(rec):
    with pytest.raises(HostError):
        host().run(["x"], env={"A B": "1"})


@pytest.mark.parametrize("stderr,code", [
    ("ssh: Could not resolve hostname nope: Name or service not known", "host-unreachable"),
    ("ssh: connect to host h port 22: Connection refused", "host-unreachable"),
    ("ssh: connect to host h port 22: Operation timed out", "host-unreachable"),
    ("user@h: Permission denied (publickey,password).", "auth-failed"),
    ("Too many authentication failures", "auth-failed"),
    ("Host key verification failed.", "host-key"),
    ("@@@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @@@", "host-key"),
])
def test_connection_failures_get_codes(stderr, code, rec):
    rec.results = [(255, b"", stderr.encode())]
    with pytest.raises(HostError) as e:
        host().run(["true"])
    assert e.value.code == code and "'box'" in str(e.value)


def test_a_remote_command_that_exits_255_is_not_a_connection_error(rec):
    rec.results = [(255, b"", b"my program failed\n")]
    assert host().run(["x"]).returncode == 255


def test_remote_permission_denied_is_not_an_authentication_failure():
    assert classify("rsync: mkdir /x failed: Permission denied (13)") is None


def test_exists_distinguishes_missing_from_broken(rec):
    h = host()
    rec.results = [(0, b"", b""), (1, b"", b""), (2, b"", b"weird")]
    assert h.exists("/a") is True and h.exists("/b") is False
    with pytest.raises(HostError):
        h.exists("/c")


def test_read_range_commands(rec):
    h = host()
    rec.results = [(0, b"abc", b""), (3, b"", b"")]
    assert h.read_range("/log", 5, 10) == b"abc"
    assert "tail -c +6 /log | head -c 10" in rec.calls[0][0][-1]
    assert h.read_range("/missing") is None


def test_put_folder_uses_rsync_with_the_remote_directory_in_rsync_path(rec, tmp_path, monkeypatch):
    monkeypatch.delenv("ACADUS_EXP_NO_RSYNC", raising=False)
    monkeypatch.setattr(ssh.shutil, "which", lambda name: "/usr/bin/rsync")
    h = host()
    h._remote_rsync = True
    src = tmp_path / "src"
    src.mkdir()
    h.put(src, "/w/my dir/code", exclude=["*.pyc", "/data"], link_dest="../../prev/code", checksum=True)
    cmd = rec.calls[0][0]
    assert cmd[0] == "rsync" and "-a" in cmd and "--checksum" in cmd and "--link-dest=../../prev/code" in cmd
    assert "--exclude=*.pyc" in cmd and "--exclude=/data" in cmd
    assert "--rsync-path=mkdir -p /w/my\\ dir/code && cd /w/my\\ dir/code && rsync" in cmd
    assert cmd[-2] == f"{src}/" and cmd[-1] == "box:./"
    assert "ControlPath=" in cmd[cmd.index("-e") + 1]  # rsync's ssh shares the control connection
    h.close()


def test_get_sends_file_names_in_a_list_not_on_the_command_line(rec, tmp_path, monkeypatch):
    monkeypatch.delenv("ACADUS_EXP_NO_RSYNC", raising=False)
    monkeypatch.setattr(ssh.shutil, "which", lambda name: "/usr/bin/rsync")
    h = host()
    h._remote_rsync = True
    seen = {}

    def fake(cmd, stdin, timeout):
        if cmd[0] == "ssh":
            return 0, b"f\n", b""
        seen["cmd"], seen["stdin"] = cmd, stdin
        folder = cmd[-1].rstrip("/")
        (tmp_path / "x").mkdir(exist_ok=True)
        open(f"{folder}/it's $a.txt", "w").write("data")
        return 0, b"", b""

    monkeypatch.setattr(ssh, "_run_process", fake)
    h.get("/w/odd dir/it's $a.txt", tmp_path / "out" / "got.txt")
    assert seen["stdin"] == b"it's $a.txt\0" and "--files-from=-" in seen["cmd"] and "--from0" in seen["cmd"]
    assert not any("it's" in part for part in seen["cmd"])
    assert (tmp_path / "out" / "got.txt").read_text() == "data"
    h.close()


def test_without_rsync_scp_does_the_copy_and_a_warning_is_kept(rec, tmp_path, monkeypatch):
    monkeypatch.setenv("ACADUS_EXP_NO_RSYNC", "1")
    h = host()
    rec.results = [(0, b"", b""), (0, b"/w/code\n", b""), (0, b"", b""), (0, b"", b"")]
    src = tmp_path / "src"
    (src / "sub").mkdir(parents=True)
    (src / "sub" / "a.py").write_text("x")
    (src / "skip.pyc").write_text("x")
    h.put(src, "/w/code", exclude=["*.pyc"])
    scp = [c[0] for c in rec.calls if c[0][0] == "scp"][0]
    assert scp[-1] == "box:/w/code/" and "-r" in scp
    assert any("scp" in w for w in h.warnings)
    h.close()


def test_a_missing_ssh_binary_is_reported(monkeypatch):
    def boom(*a, **k):
        raise FileNotFoundError()
    monkeypatch.setattr(ssh.subprocess, "run", boom)
    with pytest.raises(HostError) as e:
        ssh._run_process(["ssh", "x"], None, 5)
    assert e.value.code == "ssh-missing"
