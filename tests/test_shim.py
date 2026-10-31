import subprocess
import sys
import warnings

import pytest


def test_importing_acadus_warns_once_in_a_fresh_interpreter():
    code = (
        "import warnings\n"
        "with warnings.catch_warnings(record=True) as w:\n"
        "    warnings.simplefilter('always')\n"
        "    import acadus, acadus.artifact, acadus.runner\n"
        "msgs = [str(x.message) for x in w if issubclass(x.category, DeprecationWarning)]\n"
        "assert len(msgs) == 1, msgs\n"
        "assert 'acadus_exp.artifact' in msgs[0], msgs\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def test_the_warning_is_an_error_under_w_error():
    proc = subprocess.run([sys.executable, "-W", "error::DeprecationWarning", "-c", "import acadus"], capture_output=True, text=True)
    assert proc.returncode != 0 and "DeprecationWarning" in proc.stderr


def test_the_warning_points_at_the_importer():
    sys.modules.pop("acadus", None)
    with warnings.catch_warnings(record=True) as w:
        warnings.simplefilter("always")
        import acadus  # noqa: F401
    [x] = [x for x in w if issubclass(x.category, DeprecationWarning)]
    assert x.filename == __file__


@pytest.fixture
def shim():
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        import acadus
        import acadus.artifact
        import acadus.runner
    return acadus


def test_shim_reexports_the_same_objects(shim):
    from acadus_exp import artifact, manifest_emit

    assert shim.figure is artifact.figure
    assert shim.value is artifact.value
    assert shim.run_context is artifact.run_context
    assert shim.emit_manifest is manifest_emit.emit_manifest
    assert shim.artifact.run_context is artifact.run_context
    assert shim.runner.emit_manifest is manifest_emit.emit_manifest
    assert set(shim.__all__) == {"figure", "value", "run_context", "emit_manifest"}


def test_shim_decorator_writes_a_record(shim, project):
    import json

    @shim.run_context("legacy")
    def main():
        shim.figure("f", "f.png")

    main()
    [path] = (project / ".acadus" / "runs").glob("legacy-*.json")
    assert json.loads(path.read_text())["artifacts"][0]["id"] == "f"


def test_python_m_acadus_runner_emit_manifest(tmp_path):
    proc = subprocess.run([sys.executable, "-W", "ignore", "-m", "acadus.runner", "emit-manifest", str(tmp_path)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    assert (tmp_path / ".acadus" / "manifest.yaml").exists()


def test_python_m_acadus_runner_usage(tmp_path):
    proc = subprocess.run([sys.executable, "-W", "ignore", "-m", "acadus.runner"], capture_output=True, text=True)
    assert proc.returncode == 1 and "Usage" in proc.stdout
