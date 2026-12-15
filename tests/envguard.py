"""Shared environment guards for tests that cannot run everywhere (T-214).

Every skip goes through these helpers so the reason is explicit, specific and
listed in the evidence (skips.md): never skip silently.
"""

import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

SNAP_PREFIX = "snap-incompatible (T-214): "


def in_snap():
    """True when this process runs inside a snap (the FreeCAD snap here)."""
    return bool(os.environ.get("SNAP") or os.environ.get("SNAP_NAME"))


def skip_in_snap(reason):
    """Skip inside the snap with a specific reason; runs everywhere else."""
    if not reason or not str(reason).strip():
        raise ValueError("skip_in_snap needs a specific reason")
    return unittest.skipIf(in_snap(), SNAP_PREFIX + str(reason))


_TAR_BLOCKED = None


def tar_extract_blocked():
    """Probe once whether GNU tar can extract a nested tree here.

    Inside the FreeCAD snap, tar fails with 'Cannot mkdir: Operation not
    permitted' for every subdirectory, so install.sh's ParaView/TeX extraction
    cannot be exercised. Off the snap the probe is skipped (always False).
    """
    global _TAR_BLOCKED
    if _TAR_BLOCKED is not None:
        return _TAR_BLOCKED
    if not in_snap():
        _TAR_BLOCKED = False
        return _TAR_BLOCKED
    with tempfile.TemporaryDirectory(prefix="optifem-tarprobe-") as tmp:
        tmp = Path(tmp)
        stage = tmp / "stage" / "probe" / "bin"
        stage.mkdir(parents=True)
        (stage / "x").write_text("x\n")
        archive = tmp / "probe.tar.gz"
        with tarfile.open(archive, "w:gz") as handle:
            handle.add(tmp / "stage" / "probe", arcname="probe")
        out = tmp / "out"
        out.mkdir()
        try:
            proc = subprocess.run(["tar", "-xzf", str(archive), "-C", str(out)],
                                  capture_output=True, text=True, timeout=60)
            ok = proc.returncode == 0 and (out / "probe" / "bin" / "x").is_file()
        except (OSError, subprocess.SubprocessError):
            ok = False
    _TAR_BLOCKED = not ok
    return _TAR_BLOCKED


INSTALL_TAR_REASON = (
    "install.sh is a host-shell script; run inside the FreeCAD snap, its "
    "snap-visibility check rejects the /tmp fixture vendor tree and it falls "
    "back to extracting the fixture tarball, which GNU tar inside the snap "
    "cannot do ('Cannot mkdir: Operation not permitted'). It runs in the host "
    "'python3 tests/run_tests.py --unit'.")


def skip_if_snap_tar_blocked(reason=INSTALL_TAR_REASON):
    """Skip only when we are in the snap AND tar extraction really fails."""
    blocked = tar_extract_blocked()
    return unittest.skipIf(blocked, SNAP_PREFIX + reason)


# T-224 (G-104): the test harness no longer fakes /proc/meminfo globally.
# A unit test that needs a deterministic reading scopes one here; production
# honours OPTIFEM_MEMINFO only together with OPTIFEM_TESTING=1. Never use this
# in a test that launches a worker or a solver.
_MEMINFO_KEYS = ("OPTIFEM_MEMINFO", "OPTIFEM_TESTING")
GIB = 1024 ** 3


class fake_meminfo:
    """Context manager: a fake meminfo file, applied and then restored.

    with fake_meminfo(available_gb=48, total_gb=64): ...
    The previous OPTIFEM_MEMINFO/OPTIFEM_TESTING values (or their absence)
    are restored on exit, even on error.
    """

    def __init__(self, available_gb=48.0, total_gb=64.0):
        self.available_gb = float(available_gb)
        self.total_gb = float(total_gb)
        self.path = None
        self._saved = None
        self._tmp = None

    def __enter__(self):
        self._saved = {key: os.environ.get(key) for key in _MEMINFO_KEYS}
        self._tmp = tempfile.TemporaryDirectory(prefix="optifem-meminfo-")
        self.path = os.path.join(self._tmp.name, "meminfo")
        with open(self.path, "w", encoding="ascii") as handle:
            handle.write("MemTotal:       %d kB\nMemFree:        %d kB\n"
                         "MemAvailable:   %d kB\n"
                         % (int(self.total_gb * GIB / 1024),
                            int(self.available_gb * GIB / 1024),
                            int(self.available_gb * GIB / 1024)))
        os.environ["OPTIFEM_MEMINFO"] = self.path
        os.environ["OPTIFEM_TESTING"] = "1"
        return self

    def __exit__(self, *exc):
        for key, value in (self._saved or {}).items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        if self._tmp is not None:
            self._tmp.cleanup()
            self._tmp = None
        return False


class FakeMeminfoMixin:
    """unittest mixin: a roomy fake meminfo for each test, restored after.

    Put it before unittest.TestCase in the bases. Override FAKE_MEMINFO_GB as
    (available_gb, total_gb) to change the reading.
    """

    FAKE_MEMINFO_GB = (48.0, 64.0)

    def setUp(self):
        available, total = self.FAKE_MEMINFO_GB
        self._fake_meminfo = fake_meminfo(available, total)
        self._fake_meminfo.__enter__()
        self.addCleanup(self._fake_meminfo.__exit__, None, None, None)
        super().setUp()


# G-137 (T-249): the memory guard refusing a solve in a test's setUp or
# setUpClass is a SKIP with the guard's message, never a stopped suite (the
# guard's SystemExit escaped unittest's 'except Exception' in setUpClass) or
# a class error. tests/run_tests.py counts these skips separately.
MEMORY_GUARD_SKIP = "memory guard refused: "
_GUARD_TEXTS = ("cannot continue (memory", "cannot start: memory:")
_GUARD_ERRORS = ("RunnerMemoryError",)


def guard_refusal(value):
    """The guard's refusal text in an exception or a child's output, or None.

    Recognised: core.runner.RunnerMemoryError, and the guard's SystemExit /
    stderr wording ('cannot continue (memory...' from an optimize phase or
    the probe, 'cannot start: memory: ...' from the launch guard)."""
    if value is None:
        return None
    if isinstance(value, BaseException):
        names = {klass.__name__ for klass in type(value).__mro__}
        text = str(value.code if isinstance(value, SystemExit) else value)
        if names & set(_GUARD_ERRORS):
            return text.strip() or type(value).__name__
        if not isinstance(value, SystemExit):
            return None
    else:
        text = value if isinstance(value, str) else str(value)
    for line in str(text).splitlines():
        if any(token in line for token in _GUARD_TEXTS):
            return line.strip()
    return None


def skip_for_guard(value):
    """unittest.SkipTest('memory guard refused: ...') for a refusal, else None."""
    message = guard_refusal(value)
    if message is None:
        return None
    return unittest.SkipTest(MEMORY_GUARD_SKIP + message)


def skip_if_guard_refused(*outputs):
    """Raise the guard SKIP when any child output shows a guard refusal."""
    for output in outputs:
        skip = skip_for_guard(output)
        if skip is not None:
            raise skip


class guard_as_skip:
    """Context manager: a guard refusal inside becomes the guard SKIP.

    with guard_as_skip(): run_something_that_may_hit_the_guard()
    Any other exception (and any other SystemExit) passes through unchanged.
    """

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc is None:
            return False
        skip = skip_for_guard(exc)
        if skip is not None:
            raise skip from None
        return False


def is_memory_guard_skip(reason):
    return str(reason or "").startswith(MEMORY_GUARD_SKIP)
