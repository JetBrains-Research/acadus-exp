from acadus_exp import project


def test_find_root_walks_up(tmp_path):
    (tmp_path / ".acadus").mkdir()
    deep = tmp_path / "a" / "b"
    deep.mkdir(parents=True)
    assert project.find_root(deep) == tmp_path.resolve()
    assert project.find_root(tmp_path) == tmp_path.resolve()


def test_find_root_ignores_a_file_named_acadus(tmp_path):
    (tmp_path / ".acadus").write_text("not a folder")
    assert project.find_root(tmp_path) is None


def test_the_nearest_project_wins(tmp_path):
    (tmp_path / ".acadus").mkdir()
    inner = tmp_path / "inner"
    (inner / ".acadus").mkdir(parents=True)
    (inner / "x").mkdir()
    assert project.find_root(inner / "x") == inner.resolve()


def test_resolve_order(tmp_path, monkeypatch):
    a, b, c = (tmp_path / n for n in "abc")
    for d in (a, b, c):
        (d / ".acadus").mkdir(parents=True)
    monkeypatch.setenv("ACADUS_PROJECT_ROOT", str(b))
    assert project.resolve(a, cwd=c) == a.resolve()
    assert project.resolve(None, cwd=c) == b.resolve()
    monkeypatch.delenv("ACADUS_PROJECT_ROOT")
    assert project.resolve(None, cwd=c) == c.resolve()
