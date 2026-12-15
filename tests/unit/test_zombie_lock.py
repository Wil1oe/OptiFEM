"""T-253 (S7-ACC-001, "Resume works after cancel"): a zombie holds no lock.

In the runner container the stopped campaign was re-parented to PID 1, the
test runner, which never reaps it; its exited process stayed a zombie, the
CLI's _pid_alive() (os.kill(pid, 0)) still saw it as alive, and --resume
after --stop was refused with 'workdir locked by pid N'. A zombie is now dead
for the lock, the stop's lock release and the stage-alive checks.
Hermetic: a short-lived child that this test deliberately does not reap.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.cli import run_study  # noqa: E402

LINUX_PROC = Path("/proc/self/stat").is_file()


@unittest.skipUnless(LINUX_PROC, "needs /proc (Linux)")
class TestZombieIsNotAlive(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t253-zombie-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.child = subprocess.Popen([sys.executable, "-c", "pass"])
        self.addCleanup(self.child.wait)
        deadline = time.time() + 30
        while time.time() < deadline and not run_study._zombie(self.child.pid):
            time.sleep(0.05)
        self.assertTrue(run_study._zombie(self.child.pid), "child never became a zombie")

    def test_zombie_pid_is_dead_and_a_live_one_is_alive(self):
        os.kill(self.child.pid, 0)  # the kernel still has the entry...
        self.assertFalse(run_study._pid_alive(self.child.pid))  # ...but it is dead
        self.assertTrue(run_study._pid_alive(os.getpid()))
        self.assertFalse(run_study._pid_alive(0x3FFFFFFF))
        self.assertFalse(run_study._pid_alive(None))

    def write_lock(self, workdir):
        return run_study._write_lock(workdir, {"pid": self.child.pid, "pgid": self.child.pid,
                                               "workdir": str(workdir), "token": "old"})

    def test_resume_takes_over_a_lock_held_by_a_zombie(self):
        workdir = self.tmp / "run"
        self.write_lock(workdir)
        lock = run_study._acquire_lock(workdir, workdir / "study.db", resume=True)
        self.assertEqual(lock["pid"], os.getpid())
        self.assertNotEqual(lock["token"], "old")

    def test_a_fresh_start_on_a_zombie_lock_asks_for_resume(self):
        workdir = self.tmp / "run"
        self.write_lock(workdir)
        with self.assertRaises(SystemExit) as caught:
            run_study._acquire_lock(workdir, workdir / "study.db")
        self.assertIn("stale lock from dead pid %d" % self.child.pid, str(caught.exception))

    def test_stop_releases_a_lock_held_by_a_zombie(self):
        workdir = self.tmp / "run"
        self.write_lock(workdir)
        result = run_study._stop(workdir, grace=0.1, rescan=0.1)
        self.assertIsNone(run_study._read_lock(workdir), result)


if __name__ == "__main__":
    unittest.main()
