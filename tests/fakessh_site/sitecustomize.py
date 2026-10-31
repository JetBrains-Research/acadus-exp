"""Put this folder on PYTHONPATH and every Python process registers `fakehost.FakeSsh` as the `ssh` host. Lets a detached experiment driver
(a new process) use the fake host of the tests."""
import os
import sys

if os.environ.get("ACADUS_TEST_FAKE_SSH"):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from acadus_exp import registry

    registry.BUILTINS["host"]["ssh"] = "fakehost:FakeSsh"
