"""T-249 (G-120): the memory guard's own reader is cgroup-aware.

core/mesh_advisor.meminfo() caps a reading of the real /proc/meminfo by the
process' cgroup (min(MemAvailable, limit - usage) over the process' cgroup
and its ancestors, via core/hardware), so run_study in any memory-limited
cgroup is guarded by its own limit - not only behind the optifem-job entry
point. Hermetic: fake cgroup trees and fake /proc/self/cgroup files.
"""

import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import hardware, mesh_advisor  # noqa: E402
from tests.envguard import fake_meminfo  # noqa: E402

GIB = 1024 ** 3


class Tree(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="t249-cg-"))
        self.addCleanup(shutil.rmtree, str(self.root), True)

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
        return path

    def v2_level(self, relative, limit, usage, inactive=0):
        base = relative.strip("/")
        prefix = (base + "/") if base else ""
        self.write(prefix + "memory.max", limit if isinstance(limit, str) else str(limit))
        self.write(prefix + "memory.current", str(usage))
        self.write(prefix + "memory.stat", "anon 1\ninactive_file %d\n" % inactive)


class TestCgroupLevels(Tree):
    def test_slurm_style_limit_on_an_ancestor_without_a_namespace(self):
        # Host view: /sys/fs/cgroup is the real root; the job's limit is set
        # on system.slice/slurmstepd.scope/job_7, the process lives below it.
        self.write("cgroup.controllers", "cpu memory\n")
        self.v2_level("system.slice", "max", 50 * GIB)
        self.v2_level("system.slice/slurmstepd.scope/job_7", 6 * GIB, 1 * GIB)
        self.v2_level("system.slice/slurmstepd.scope/job_7/step_0/user/task_0",
                      "max", 1 * GIB)
        proc = self.write("proc-self-cgroup",
                          "0::/system.slice/slurmstepd.scope/job_7/step_0/user/task_0\n")
        cg = hardware.cgroup_memory(str(self.root), str(proc))
        self.assertEqual(cg["limit"], 6 * GIB)
        self.assertEqual(cg["available"], 5 * GIB)
        self.assertTrue(cg["path"].endswith("job_7"))

    def test_tightest_level_wins(self):
        self.write("cgroup.controllers", "memory\n")
        self.v2_level("a", 8 * GIB, 1 * GIB)          # 7 GB free
        self.v2_level("a/b", 16 * GIB, 6 * GIB)       # 10 GB free
        proc = self.write("pc", "0::/a/b\n")
        cg = hardware.cgroup_memory(str(self.root), str(proc))
        self.assertEqual(cg["available"], 7 * GIB)
        self.assertEqual(cg["limit"], 8 * GIB)
        self.assertEqual(cg["levels"], 2)

    def test_docker_namespace_root(self):
        # Inside docker --memory 6g with a private cgroup namespace.
        self.v2_level("", 6 * GIB, 2 * GIB, inactive=1 * GIB)
        proc = self.write("pc", "0::/\n")
        cg = hardware.cgroup_memory(str(self.root), str(proc))
        self.assertEqual(cg["limit"], 6 * GIB)
        self.assertEqual(cg["available"], 5 * GIB)

    def test_v1_memory_controller_path(self):
        self.write("memory/memory.limit_in_bytes", "9223372036854771712")
        self.write("memory/slurm/uid_1/job_9/memory.limit_in_bytes", str(4 * GIB))
        self.write("memory/slurm/uid_1/job_9/memory.usage_in_bytes", str(GIB))
        self.write("memory/slurm/uid_1/job_9/memory.stat", "total_inactive_file 0\n")
        proc = self.write("pc", "12:memory:/slurm/uid_1/job_9\n3:cpu,cpuacct:/x\n")
        cg = hardware.cgroup_memory(str(self.root), str(proc))
        self.assertEqual(cg["version"], 1)
        self.assertEqual(cg["available"], 3 * GIB)

    def test_no_limit_anywhere(self):
        self.write("cgroup.controllers", "memory\n")
        self.v2_level("user.slice", "max", GIB)
        proc = self.write("pc", "0::/user.slice\n")
        self.assertIsNone(hardware.cgroup_memory(str(self.root), str(proc)))

    def test_unreadable_proc_cgroup_reads_the_root_only(self):
        self.v2_level("", 3 * GIB, GIB)
        cg = hardware.cgroup_memory(str(self.root), str(self.root / "missing"))
        self.assertEqual(cg["available"], 2 * GIB)


class TestGuardReader(Tree):
    REAL = ("MemTotal:       32000000 kB\nMemFree:        1000 kB\n"
            "MemAvailable:   20000000 kB\n")

    def real_meminfo(self):
        """A fake file standing in for /proc/meminfo at its real path."""
        fake = self.write("meminfo", self.REAL)
        real_read = mesh_advisor.Path.read_text

        def read_text(path, *args, **kwargs):
            if str(path) == "/proc/meminfo":
                return fake.read_text()
            return real_read(path, *args, **kwargs)
        return mock.patch.object(mesh_advisor.Path, "read_text", read_text)

    def test_real_reading_is_capped_by_the_cgroup(self):
        cg = {"limit": 6 * GIB, "usage": GIB, "reclaimable": 0,
              "available": 5 * GIB, "version": 2}
        with self.real_meminfo(), \
                mock.patch.object(mesh_advisor, "_cgroup_memory", return_value=cg), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OPTIFEM_MEMINFO", None)
            info = mesh_advisor.meminfo()
        self.assertEqual(info["available"], 5 * GIB)
        self.assertEqual(info["total"], 6 * GIB)
        self.assertEqual(info["cgroup_limit"], 6 * GIB)
        budget = mesh_advisor.memory_budget(info)
        self.assertEqual(budget["total"], 6 * GIB)
        self.assertEqual(budget["budget"], 5 * GIB - mesh_advisor.reserve_bytes(6 * GIB))

    def test_without_a_limit_the_reading_is_unchanged(self):
        with self.real_meminfo(), \
                mock.patch.object(mesh_advisor, "_cgroup_memory", return_value=None):
            os.environ.pop("OPTIFEM_MEMINFO", None)
            info = mesh_advisor.meminfo()
        self.assertEqual(info, {"total": 32000000 * 1024, "available": 20000000 * 1024})

    def test_cap_only_lowers(self):
        cg = {"limit": 64 * GIB, "available": 60 * GIB}
        with self.real_meminfo(), \
                mock.patch.object(mesh_advisor, "_cgroup_memory", return_value=cg):
            os.environ.pop("OPTIFEM_MEMINFO", None)
            info = mesh_advisor.meminfo()
        self.assertEqual(info["available"], 20000000 * 1024)

    def test_test_fakes_are_not_capped(self):
        cg = {"limit": GIB, "available": GIB}
        with fake_meminfo(available_gb=48, total_gb=64), \
                mock.patch.object(mesh_advisor, "_cgroup_memory", return_value=cg) as probe:
            self.assertEqual(mesh_advisor.meminfo()["available"], 48 * GIB)
        explicit = self.write("explicit", self.REAL)
        with mock.patch.object(mesh_advisor, "_cgroup_memory", return_value=cg) as probe:
            self.assertEqual(mesh_advisor.meminfo(str(explicit))["available"],
                             20000000 * 1024)
        probe.assert_not_called()

    def test_watchdog_and_free_ram_use_the_capped_reader(self):
        cg = {"limit": 6 * GIB, "available": 5 * GIB}
        with self.real_meminfo(), \
                mock.patch.object(mesh_advisor, "_cgroup_memory", return_value=cg):
            os.environ.pop("OPTIFEM_MEMINFO", None)
            self.assertEqual(mesh_advisor.free_ram_bytes(), 5 * GIB)

    def test_entry_point_guard_is_already_built_in(self):
        self.assertTrue(getattr(mesh_advisor.meminfo, "cgroup_capped", False))
        module = type("M", (), {"meminfo": staticmethod(mesh_advisor.meminfo)})
        self.assertFalse(hardware.install_cgroup_guard(module))

    def test_broken_cgroup_reader_does_not_blind_the_guard(self):
        with self.real_meminfo(), \
                mock.patch.object(mesh_advisor, "_cgroup_memory",
                                  side_effect=OSError("denied")):
            os.environ.pop("OPTIFEM_MEMINFO", None)
            info = mesh_advisor.meminfo()
        self.assertEqual(info["available"], 20000000 * 1024)


if __name__ == "__main__":
    unittest.main(verbosity=2)
