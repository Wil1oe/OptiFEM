"""OptiFEM test package.

G-135 (T-249): a direct unittest entry (python3 -m unittest tests.unit.x,
or a child that imports tests.*) gets the same isolation as
tests/run_tests.py: temp OptiFEM app data, config, logs, settings file and
offload-agent spool, so no test reads or writes the operator's real state.
run_tests.py isolates first and sets OPTIFEM_TEST_ISOLATION, so this is a
no-op under it (and in every child it starts).
"""

import atexit
import os
import shutil


def _isolate_direct_entry():
    if os.environ.get("OPTIFEM_TEST_ISOLATION"):
        return None
    from tests import run_tests
    root = run_tests.isolate_environment()
    atexit.register(shutil.rmtree, root, True)
    return root


_DIRECT_ISOLATION_ROOT = _isolate_direct_entry()
