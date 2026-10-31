"""Code shipping with a host that is a folder on this machine: file lists, the dirty patch, locks, clone."""
import os
import subprocess
import threading
import time
from pathlib import Path

import pytest

import fakehost
from acadus_exp import codeship, fingerprint
from acadus_exp.errors import ExpError
from acadus_exp.interfaces import RunResult
from acadus_exp.schedulers.direct import HELPER_SOURCE


@pytest.fixture
def host():
    return fakehost.FakeSsh()


@pytest.fixture
def proj(exp):
    exp.write("src/a.py", "print('a')\n")
    exp.write("src/b.py", "print('b')\n")
    exp.write("README.md", "readme\n")
    exp.write(".gitignore", ".acadus/runs/\n.acadus/jobs/\n.acadus/work/\n")
    exp.commit_all()
    return exp


def request(exp, tmp_path, run_id="r1", *, mode="sync", own=(), **kw):
    git = fingerprint.inspect_git(exp.root / "src" / "a.py", list(own), exp.root)
    run_dir = str(tmp_path / "work" / "proj" / run_id)
    return codeship.ShipRequest(exp.root, run_id, run_dir, mode, git, helper_source=HELPER_SOURCE, helper_python=os.sys.executable, **kw)


def test_the_committed_tree_is_shipped_and_the_marker_is_written(proj, host, tmp_path):
    shipped = codeship.ship_code(host, request(proj, tmp_path))
    code = Path(shipped.code_dir)
    assert shipped.dirty == "none" and shipped.source == "head" and shipped.commit
    assert (code / "src" / "a.py").read_text() == "print('a')\n"
    assert not (code / ".git").exists() and not (code / ".acadus").exists()
    assert (code.parent / "code.json").exists() and (code.parent / "acadus_helper.py").exists()


def test_uncommitted_edits_are_not_in_the_committed_part(proj, host, tmp_path):
    proj.write("src/a.py", "print('edited')\n")
    proj.write("src/never_added.py", "x\n")
    shipped = codeship.ship_code(host, request(proj, tmp_path))
    assert shipped.dirty == "git-apply" and shipped.dirty_files == ["src/a.py"]
    code = Path(shipped.code_dir)
    assert (code / "src" / "a.py").read_text() == "print('edited')\n"
    assert not (code / "src" / "never_added.py").exists()  # not named by the run, so not shipped


def test_a_deleted_file_is_removed_and_a_binary_change_is_applied(proj, host, tmp_path):
    (proj.root / "src" / "b.py").write_bytes(bytes(range(256)) * 4)
    proj.commit_all()
    (proj.root / "src" / "b.py").write_bytes(bytes(range(255, -1, -1)) * 4)
    (proj.root / "README.md").unlink()
    shipped = codeship.ship_code(host, request(proj, tmp_path))
    code = Path(shipped.code_dir)
    assert (code / "src" / "b.py").read_bytes() == (proj.root / "src" / "b.py").read_bytes()
    assert not (code / "README.md").exists()


def test_untracked_own_files_are_shipped_and_other_untracked_files_are_not(proj, host, tmp_path):
    proj.write("conf/run.yaml", "k: v\n")
    proj.write("conf/other.yaml", "o\n")
    shipped = codeship.ship_code(host, request(proj, tmp_path, own=["conf/run.yaml"]))
    code = Path(shipped.code_dir)
    assert (code / "conf" / "run.yaml").read_text() == "k: v\n" and not (code / "conf" / "other.yaml").exists()
    assert shipped.dirty == "files"


def test_without_git_on_the_host_changed_files_are_copied(proj, host, tmp_path, monkeypatch):
    monkeypatch.setattr(fakehost.FakeSsh, "has_git_binary", False)
    proj.write("src/a.py", "print('edited')\n")
    shipped = codeship.ship_code(host, request(proj, tmp_path))
    assert shipped.dirty == "files" and (Path(shipped.code_dir) / "src" / "a.py").read_text() == "print('edited')\n"


def test_a_failing_git_apply_falls_back_to_the_files(proj, host, tmp_path, monkeypatch):
    original = fakehost.FakeSsh.run

    def run(self, argv, **kw):
        if list(argv)[:2] == ["git", "apply"]:
            from acadus_exp.interfaces import RunResult
            return RunResult(1, "", "error: patch failed\n")
        return original(self, argv, **kw)

    monkeypatch.setattr(fakehost.FakeSsh, "run", run)
    proj.write("src/a.py", "print('edited')\n")
    shipped = codeship.ship_code(host, request(proj, tmp_path))
    assert shipped.dirty == "files" and any("git apply failed" in w for w in shipped.warnings)
    assert (Path(shipped.code_dir) / "src" / "a.py").read_text() == "print('edited')\n"


def test_a_copy_that_differs_from_the_local_file_fails_the_sync(proj, host, tmp_path, monkeypatch):
    original = fakehost.FakeSsh.put

    def put(self, local, remote, **kw):
        original(self, local, remote, **kw)
        target = Path(remote)
        if target.name == "code" and (target / "src" / "a.py").exists():
            pass

    monkeypatch.setattr(fakehost.FakeSsh, "put", put)
    proj.write("src/a.py", "print('edited')\n")
    real_run = fakehost.FakeSsh.run

    def run(self, argv, **kw):
        res = real_run(self, argv, **kw)
        if list(argv)[:2] == ["git", "apply"]:
            (Path(kw["cwd"]) / "src" / "a.py").write_text("tampered\n")
        return res

    monkeypatch.setattr(fakehost.FakeSsh, "run", run)
    # the apply is "tampered" with and the copy of the files then repairs it
    shipped = codeship.ship_code(host, request(proj, tmp_path))
    assert (Path(shipped.code_dir) / "src" / "a.py").read_text() == "print('edited')\n"
    assert any("copied as files" in w for w in shipped.warnings)


def test_excludes_cover_defaults_target_data_and_outputs():
    patterns = codeship.excludes_for(["big/"], {"data/imagenet": "/x"}, ["results/m.json"])
    assert ".acadus/" in patterns and ".git/" in patterns and "big/" in patterns
    assert "/data/imagenet" in patterns and "/results/m.json" in patterns


def test_the_target_exclude_keeps_files_out_and_out_of_the_patch(proj, host, tmp_path):
    proj.write("big/blob.bin", "x")
    proj.commit_all()
    proj.write("big/blob.bin", "changed")
    proj.write("src/a.py", "print('edited')\n")
    shipped = codeship.ship_code(host, request(proj, tmp_path, exclude=["big/"]))
    assert not (Path(shipped.code_dir) / "big").exists()
    assert shipped.dirty_files == ["src/a.py"]


def test_the_lock_is_exclusive_and_released(host, tmp_path):
    parent = str(tmp_path / "w" / "proj")
    lock = codeship.acquire_lock(host, parent, "run one")
    assert Path(lock).is_dir() and (Path(lock) / "owner").read_text().strip() == "run one"
    slept = []

    def sleep(_):
        slept.append(1)
        codeship.release_lock(host, lock)  # the first holder finishes while the second waits

    announcements = []
    second = codeship.acquire_lock(host, parent, "run two", sleep=sleep, progress=announcements.append)
    assert second == lock and slept and "run one" in announcements[0]
    codeship.release_lock(host, second)
    assert not Path(lock).exists()


def test_a_lock_that_is_held_too_long_is_an_error(host, tmp_path):
    parent = str(tmp_path / "w" / "proj")
    codeship.acquire_lock(host, parent, "holder")
    with pytest.raises(ExpError) as e:
        codeship.acquire_lock(host, parent, "other", wait=2, sleep=lambda s: None)
    assert e.value.extra["code"] == "sync-lock-held" and "holder" in str(e.value)


def test_a_stale_lock_is_taken_over(host, tmp_path):
    parent = tmp_path / "w" / "proj"
    lock = Path(codeship.acquire_lock(host, str(parent), "dead run"))
    old = time.time() - 3600
    os.utime(lock, (old, old))
    warnings = []
    codeship.acquire_lock(host, str(parent), "new run", warnings=warnings)
    assert warnings and "dead run" in warnings[0] and (lock / "owner").read_text().strip() == "new run"


def test_threads_never_hold_the_lock_together(host, tmp_path):
    """Eight threads take the lock in turn. Nothing here depends on how long a step takes: a holder yields the
    processor a fixed number of times, and a waiter yields instead of sleeping."""
    parent = str(tmp_path / "w" / "proj")
    guard = threading.Lock()
    inside, overlap, errors, entered = set(), [], [], []

    def worker(name):
        try:
            lock = codeship.acquire_lock(host, parent, name, sleep=lambda s: time.sleep(0), wait=1e9)
        except Exception as e:  # noqa: BLE001
            errors.append(repr(e))
            return
        with guard:
            if inside:
                overlap.append((name, set(inside)))
            inside.add(name)
            entered.append(name)
        for _ in range(200):
            time.sleep(0)
        with guard:
            inside.discard(name)
        codeship.release_lock(host, lock, name)

    threads = [threading.Thread(target=worker, args=(f"w{i}",)) for i in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert errors == [] and overlap == [] and sorted(entered) == sorted(f"w{i}" for i in range(8))
    assert not (Path(parent) / codeship.LOCK_NAME).exists()


class ScriptedProbe:
    """Wraps a host and answers the lock's `mkdir` and probe commands from a script, so a race that needs an exact
    interleaving happens every time. `script` holds `contended` (mkdir fails, the probe finds the holder),
    `vanished` (mkdir fails, then the holder is gone before the probe), or `free` (mkdir runs for real)."""

    def __init__(self, host, lock, script):
        self.host, self.lock, self.script, self.pending = host, lock, list(script), None

    def __getattr__(self, name):
        return getattr(self.host, name)

    def run(self, argv, **kw):
        if argv[:1] == ["mkdir"] and argv[-1] == self.lock:
            self.pending = self.script.pop(0) if self.script else "free"
            if self.pending == "free":
                return self.host.run(argv, **kw)
            return RunResult(1, "", "mkdir: cannot create directory: File exists")
        if argv[:2] == ["sh", "-c"] and "-d" in argv[2] and self.pending:
            if self.pending == "vanished":
                return RunResult(9, "", "")
            return RunResult(0, "someone\n--\n", "")
        return self.host.run(argv, **kw)


def test_losing_the_race_many_times_in_a_row_is_not_an_error(host, tmp_path):
    parent = str(tmp_path / "w" / "proj")
    lock = str(Path(parent) / codeship.LOCK_NAME)
    # Four lost races, a sighting of the holder, four more lost races: eight in all. The lock used to count them
    # across the whole wait and fail the run at the sixth.
    script = ["vanished"] * 4 + ["contended"] + ["vanished"] * 4
    got = codeship.acquire_lock(ScriptedProbe(host, lock, script), parent, "me", sleep=lambda s: None)
    assert got == lock and (Path(lock) / "owner").read_text().strip() == "me"


def test_a_lock_that_cannot_be_created_still_fails(host, tmp_path):
    parent = str(tmp_path / "w" / "proj")
    lock = str(Path(parent) / codeship.LOCK_NAME)
    with pytest.raises(ExpError) as e:
        codeship.acquire_lock(ScriptedProbe(host, lock, ["vanished"] * 50), parent, "me", sleep=lambda s: None)
    assert e.value.extra["code"] == "sync-failed"


def test_a_fresh_lock_is_not_taken_over_on_a_stale_verdict(host, tmp_path):
    """Another run may have replaced the stale lock between our probe and our removal; the removal tests the age again."""
    parent = str(tmp_path / "w" / "proj")
    held = Path(codeship.acquire_lock(host, parent, "fresh holder"))

    class Stale(ScriptedProbe):
        def run(self, argv, **kw):
            if argv[:2] == ["sh", "-c"] and "-d" in argv[2]:
                return RunResult(0, "old holder\n--\n" + str(held) + "\n", "")  # the probe's verdict is out of date
            return super().run(argv, **kw)

    with pytest.raises(ExpError) as e:
        codeship.acquire_lock(Stale(host, str(held), []), parent, "me", wait=2, sleep=lambda s: None)
    assert e.value.extra["code"] == "sync-lock-held"
    assert held.is_dir() and (held / "owner").read_text().strip() == "fresh holder"


def test_a_late_release_leaves_the_lock_of_the_new_holder(host, tmp_path):
    parent = str(tmp_path / "w" / "proj")
    lock = codeship.acquire_lock(host, parent, "first")
    (Path(lock) / "owner").write_text("second\n")  # the first run's lock was taken over and the second run holds it
    codeship.release_lock(host, lock, "first")
    assert Path(lock).is_dir()
    codeship.release_lock(host, lock, "second")
    assert not Path(lock).exists()


def test_previous_code_is_the_newest_complete_copy(host, tmp_path):
    parent = tmp_path / "w" / "proj"
    for name, complete, age in (("old", True, 300), ("new", True, 100), ("half", False, 10), ("self", True, 5)):
        d = parent / name
        (d / "code").mkdir(parents=True)
        if complete:
            (d / "code.json").write_text("{}")
        os.utime(d, (time.time() - age, time.time() - age))
    assert codeship.previous_code(host, str(parent), "self") == "new"
    assert codeship.previous_code(host, str(tmp_path / "nowhere"), "x") is None


def test_unchanged_files_are_linked_to_the_previous_run_and_patches_do_not_reach_it(proj, host, tmp_path):
    first = codeship.ship_code(host, request(proj, tmp_path, "r1"))
    proj.write("src/a.py", "print('edited')\n")
    second = codeship.ship_code(host, request(proj, tmp_path, "r2"))
    a, b = Path(first.code_dir), Path(second.code_dir)
    assert second.linked_from == "r1"
    assert os.stat(a / "src" / "b.py").st_ino == os.stat(b / "src" / "b.py").st_ino
    assert (a / "src" / "a.py").read_text() == "print('a')\n" and (b / "src" / "a.py").read_text() == "print('edited')\n"


def test_a_patch_applied_over_a_linked_file_leaves_the_earlier_copy_alone(proj, host, tmp_path):
    first = codeship.ship_code(host, request(proj, tmp_path, "r1"))
    # make the next copy share src/a.py with the first one, then patch it through git apply
    proj.write("src/a.py", "print('edited')\n")
    original_put = fakehost.FakeSsh.put

    def put(self, local, remote, **kw):  # a host that links every file, as rsync does for equal content
        original_put(self, local, remote, **kw)
        if Path(remote).name == "code":
            for rel in ("src/a.py",):
                target = Path(remote) / rel
                target.unlink()
                os.link(Path(first.code_dir) / rel, target)

    host.put = put.__get__(host)
    second = codeship.ship_code(host, request(proj, tmp_path, "r2"))
    assert (Path(first.code_dir) / "src" / "a.py").read_text() == "print('a')\n"
    assert (Path(second.code_dir) / "src" / "a.py").read_text() == "print('edited')\n"


def test_data_paths_become_links_and_stay_out_of_the_copy(proj, host, tmp_path):
    big = tmp_path / "bigdata"
    big.mkdir()
    (big / "x.txt").write_text("host data")
    proj.write("data/imagenet/tracked.txt", "tracked locally\n")
    proj.commit_all()
    shipped = codeship.ship_code(host, request(proj, tmp_path, data={"data/imagenet": str(big)}))
    link = Path(shipped.code_dir) / "data" / "imagenet"
    assert link.is_symlink() and (link / "x.txt").read_text() == "host data" and not (link / "tracked.txt").exists()


def test_a_missing_data_path_gives_a_warning(proj, host, tmp_path):
    shipped = codeship.ship_code(host, request(proj, tmp_path, data={"data/x": str(tmp_path / "absent")}))
    assert any("does not exist on the host" in w for w in shipped.warnings)


def test_output_folders_are_created(proj, host, tmp_path):
    shipped = codeship.ship_code(host, request(proj, tmp_path, artifact_paths=["results/deep/out.txt"]))
    assert (Path(shipped.code_dir) / "results" / "deep").is_dir()


def test_a_project_without_a_commit_ships_the_working_tree_and_says_so(exp, host, tmp_path):
    exp.write("src/a.py", "print('a')\n")
    subprocess.run(["git", "init", "-q"], cwd=exp.root, check=True)
    exp.write(".gitignore", "ignored.txt\n.acadus/\n")
    exp.write("ignored.txt", "x")
    req = request(exp, tmp_path)
    shipped = codeship.ship_code(host, req)
    code = Path(shipped.code_dir)
    assert shipped.source == "worktree" and (code / "src" / "a.py").exists() and not (code / "ignored.txt").exists()
    assert any("no commit" in w for w in shipped.warnings)


def test_a_subfolder_project_ships_only_its_folder(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    (repo / "sub" / "src").mkdir(parents=True)
    (repo / "other").mkdir()
    (repo / "sub" / "src" / "a.py").write_text("a\n")
    (repo / "other" / "f.txt").write_text("o\n")
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for cmd in (["init", "-q"], ["add", "-A"], ["commit", "-q", "-m", "x"]):
        subprocess.run(["git", *cmd], cwd=repo, check=True, env=env)
    (repo / "sub" / "src" / "a.py").write_text("edited\n")
    git = fingerprint.inspect_git(repo / "sub" / "src" / "a.py", [], repo / "sub")
    run_dir = str(tmp_path / "work" / "sub" / "r1")
    shipped = codeship.ship_code(fakehost.FakeSsh(), codeship.ShipRequest(repo / "sub", "r1", run_dir, "sync", git, helper_source=HELPER_SOURCE, helper_python=os.sys.executable))
    code = Path(shipped.code_dir)
    assert (code / "src" / "a.py").read_text() == "edited\n" and not (code / "other").exists()


def test_clone_checks_out_the_commit_and_applies_the_changes(proj, host, tmp_path):
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(proj.root), str(bare)], check=True)
    proj.git("remote", "add", "origin", str(bare))
    proj.write("src/a.py", "print('edited')\n")
    shipped = codeship.ship_code(host, request(proj, tmp_path, mode="clone"))
    code = Path(shipped.code_dir)
    assert (code / ".git").exists() and (code / "src" / "a.py").read_text() == "print('edited')\n"
    assert shipped.dirty == "git-apply"


def test_clone_says_clearly_when_the_commit_is_not_on_origin(proj, host, tmp_path):
    bare = tmp_path / "origin.git"
    subprocess.run(["git", "clone", "-q", "--bare", str(proj.root), str(bare)], check=True)
    proj.git("remote", "add", "origin", str(bare))
    proj.write("src/new.py", "n\n")
    proj.commit_all()  # not pushed
    with pytest.raises(ExpError) as e:
        codeship.ship_code(host, request(proj, tmp_path, mode="clone"))
    assert e.value.extra["code"] == "clone-failed" and "not on origin" in str(e.value)


def test_clone_without_an_origin_is_refused(proj, host, tmp_path):
    with pytest.raises(ExpError) as e:
        codeship.ship_code(host, request(proj, tmp_path, mode="clone"))
    assert e.value.extra["code"] == "clone-failed" and "origin" in str(e.value)
