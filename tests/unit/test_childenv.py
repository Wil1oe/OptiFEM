"""T-249 (G-130): python3 children never inherit FreeCAD's PYTHONHOME.

The offload image's freecadcmd wrapper (0.2.0) exports PYTHONHOME for the
AppImage Python; every system python3 started from inside FreeCAD inherited
it and died with "No module named 'encodings'". Hermetic: the child is a
real host python3 with a deliberately broken PYTHONHOME.
"""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import childenv  # noqa: E402

PYTHON3 = shutil.which("python3")
APPIMAGE = {"PYTHONHOME": "/opt/toolchain/freecad/usr",
            "PREFIX": "/opt/toolchain/freecad/usr",
            "PATH_TO_FREECAD_LIBDIR": "/opt/toolchain/freecad/usr/lib",
            "PATH": "/usr/bin:/bin", "HOME": "/tmp/h"}


class TestPythonEnv(unittest.TestCase):
    def test_appimage_values_are_dropped_for_python(self):
        env = childenv.python_env(APPIMAGE)
        for key in ("PYTHONHOME", "PREFIX", "PATH_TO_FREECAD_LIBDIR"):
            self.assertNotIn(key, env)
        self.assertEqual(env["PATH"], "/usr/bin:/bin")
        self.assertEqual(APPIMAGE["PYTHONHOME"], "/opt/toolchain/freecad/usr")  # copy

    def test_marker_lists_the_freecad_only_names(self):
        env = childenv.python_env({"PREFIX": "/elsewhere", "X_ONLY": "1",
                                   "OPTIFEM_FREECAD_ENV": "PREFIX X_ONLY"})
        self.assertNotIn("PREFIX", env)
        self.assertNotIn("X_ONLY", env)

    def test_unrelated_prefix_is_kept(self):
        env = childenv.python_env({"PREFIX": "/usr/local"})
        self.assertEqual(env["PREFIX"], "/usr/local")

    def test_pythonpath_dropped_outside_the_snap_kept_inside(self):
        self.assertNotIn("PYTHONPATH", childenv.python_env({"PYTHONPATH": "/x"}))
        snap = {"PYTHONPATH": "/snap/freecad/2904/usr/lib/python3/dist-packages",
                "SNAP": "/snap/freecad/2904", "PYTHONHOME": "/bad"}
        env = childenv.python_env(snap)
        self.assertEqual(env["PYTHONPATH"], snap["PYTHONPATH"])
        self.assertNotIn("PYTHONHOME", env)

    def test_extra_values_are_set_after_scrubbing(self):
        env = childenv.python_env(APPIMAGE, PYTHONPATH="/addon/Mod", DROP=None)
        self.assertEqual(env["PYTHONPATH"], "/addon/Mod")

    def test_freecad_children_keep_the_callers_values(self):
        for argv in (["/opt/toolchain/freecad/usr/bin/freecadcmd", "-c", "x"],
                     ["/snap/bin/freecad.cmd", "x.py"], ["FreeCADCmd"],
                     ["/bin/bash", "/addon/cli/optifem-run", "run_study.py"],
                     ["/repo/runner/optifem-run", "run_study.py"]):
            self.assertTrue(childenv.is_freecad_command(argv), argv)
            env = childenv.env_for(argv, APPIMAGE, OPTIFEM_LOCK_TOKEN="t")
            self.assertEqual(env["PYTHONHOME"], APPIMAGE["PYTHONHOME"])
            self.assertEqual(env["OPTIFEM_LOCK_TOKEN"], "t")
        for argv in (["/usr/bin/python3", "worker.py"], ["python3"], [],
                     ["/bin/bash", "-c", "python3 x"]):
            self.assertFalse(childenv.is_freecad_command(argv), argv)
            self.assertNotIn("PYTHONHOME", childenv.env_for(argv, APPIMAGE))


@unittest.skipUnless(PYTHON3, "no python3 on PATH")
class TestRealChild(unittest.TestCase):
    """A real python3 child with a broken PYTHONHOME: the defect and the fix."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="t249-pyhome-")
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.broken = dict(os.environ, PYTHONHOME=self.tmp, PREFIX=self.tmp,
                           PATH_TO_FREECAD_LIBDIR=os.path.join(self.tmp, "lib"))

    def run_child(self, env):
        return subprocess.run([PYTHON3, "-c", "import encodings, json; print('ok')"],
                              capture_output=True, text=True, timeout=60, env=env)

    def test_inherited_pythonhome_kills_python3(self):
        proc = self.run_child(self.broken)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("encodings", proc.stderr)

    def test_python_env_child_starts(self):
        proc = self.run_child(childenv.python_env(self.broken))
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "ok")

    def test_report_tex_probe_uses_the_clean_env(self):
        from OptiFEM.core import report
        with mock.patch.dict(os.environ, {"PYTHONHOME": self.tmp}), \
                mock.patch.object(report.shutil, "which", return_value=None):
            seen = []
            real_run = subprocess.run

            def spy(argv, **kwargs):
                seen.append(kwargs.get("env"))
                return real_run(argv, **kwargs)
            with mock.patch.object(report.subprocess, "run", side_effect=spy):
                report.find_pdflatex()
        self.assertTrue(seen)
        self.assertNotIn("PYTHONHOME", seen[0])

    def test_addon_launcher_args_helper_survives_a_broken_pythonhome(self):
        # cli/optifem-run's python3 argument helper must not inherit it.
        launcher = ROOT / "Mod" / "OptiFEM" / "cli" / "optifem-run"
        fake = Path(self.tmp) / "freecadcmd"
        fake.write_text("#!/bin/sh\necho FAKE-FREECAD \"$PYTHONHOME\"\n")
        fake.chmod(0o755)
        script = Path(self.tmp) / "s.py"
        script.write_text("print('x')\n")
        env = dict(self.broken, OPTIFEM_FREECAD=str(fake))
        env.pop("SNAP", None)
        env.pop("SNAP_NAME", None)
        proc = subprocess.run(["bash", str(launcher), str(script), "--flag", "a b"],
                              capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        # FreeCAD itself keeps the caller's PYTHONHOME (the wrapper resets it).
        self.assertIn("FAKE-FREECAD %s" % self.tmp, proc.stdout)


class TestRunnerUsesIt(unittest.TestCase):
    def test_runner_worker_env(self):
        from OptiFEM.core import runner
        captured = {}

        def fake_popen(argv, **kwargs):
            captured["env"] = kwargs.get("env")
            raise OSError("stop here")
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.dict(os.environ, {"PYTHONHOME": "/bad"}), \
                mock.patch.object(runner.subprocess, "Popen", side_effect=fake_popen):
            with self.assertRaises(OSError):
                runner._run_one(["/usr/bin/python3", "worker.py"], Path(tmp) / "job.json",
                                tmp, 10, stub=True, registry=Path(tmp) / "reg")
        self.assertNotIn("PYTHONHOME", captured["env"])
        self.assertTrue(captured["env"]["PYTHONPATH"].endswith("Mod"))


class TestHarnessScrub(unittest.TestCase):
    """The test harness drops the 0.2.0 wrapper's variables inside FreeCAD,
    so the container suite needs no external PYTHONHOME shim."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "run_tests_g130", ROOT / "tests" / "run_tests.py")
        self.rt = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.rt)

    def test_inside_freecad_the_wrapper_values_go(self):
        env = dict(APPIMAGE, PYTHONPATH="/keep")
        removed = self.rt.scrub_freecad_python_env(env, inside_freecad=True)
        self.assertEqual(sorted(removed), ["PATH_TO_FREECAD_LIBDIR", "PREFIX", "PYTHONHOME"])
        self.assertEqual(env["PYTHONPATH"], "/keep")
        self.assertEqual(env["PATH"], "/usr/bin:/bin")

    def test_marker_names_go(self):
        env = {"PREFIX": "/elsewhere", "OPTIFEM_FREECAD_ENV": "PREFIX PYTHONPATH",
               "PYTHONPATH": "/keep"}
        self.assertEqual(self.rt.scrub_freecad_python_env(env, inside_freecad=True),
                         ["PREFIX"])
        self.assertEqual(env["PYTHONPATH"], "/keep")

    def test_plain_python_run_is_untouched(self):
        env = dict(APPIMAGE)
        self.assertEqual(self.rt.scrub_freecad_python_env(env, inside_freecad=False), [])
        self.assertEqual(env, APPIMAGE)

    def test_unrelated_prefix_stays(self):
        env = {"PYTHONHOME": "/opt/fc/usr", "PREFIX": "/usr/local"}
        self.rt.scrub_freecad_python_env(env, inside_freecad=True)
        self.assertEqual(env, {"PREFIX": "/usr/local"})


class TestWrapperForNextImage(unittest.TestCase):
    def test_wrapper_no_longer_exports_pythonhome(self):
        text = (ROOT / "tools" / "offload" / "freecadcmd").read_text()
        self.assertIn("unset PYTHONHOME", text)
        self.assertNotIn('PYTHONHOME="$HERE/usr"', text)
        self.assertIn('OPTIFEM_FREECAD_ENV="PREFIX PATH_TO_FREECAD_LIBDIR"', text)
        export = [line for line in text.splitlines() if line.startswith("export")]
        self.assertTrue(export and "PYTHONHOME" not in " ".join(export))

    def test_wrapper_runs_a_freecad_without_pythonhome(self):
        with tempfile.TemporaryDirectory() as tmp:
            tool = Path(tmp) / "freecad" / "usr" / "bin"
            tool.mkdir(parents=True)
            fake = tool / "freecadcmd"
            fake.write_text("#!/bin/sh\necho \"HOME=[${PYTHONHOME:-}] "
                            "MARK=[$OPTIFEM_FREECAD_ENV] PREFIX=[$PREFIX]\"\n")
            fake.chmod(0o755)
            env = dict(os.environ, OPTIFEM_TOOLCHAIN_ROOT=tmp, PYTHONHOME="/inherited")
            proc = subprocess.run(["sh", str(ROOT / "tools" / "offload" / "freecadcmd")],
                                  capture_output=True, text=True, timeout=60, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("HOME=[]", proc.stdout)
        self.assertIn("MARK=[PREFIX PATH_TO_FREECAD_LIBDIR]", proc.stdout)
        self.assertIn("PREFIX=[%s/freecad/usr]" % tmp, proc.stdout)


class TestOptifemRunHelper(unittest.TestCase):
    """T-250 (G-099/G-130 leftover): runner/optifem-run's python3 argv helper
    runs without FreeCAD's PYTHONHOME/PYTHONPATH."""

    def test_helper_survives_a_bad_pythonhome(self):
        import re
        import subprocess
        text = (ROOT / "runner" / "optifem-run").read_text()
        line = next(item for item in text.splitlines() if "python3 -c" in item
                    and "ARGS_JSON" in item)
        self.assertIn("env -u PYTHONHOME -u PYTHONPATH python3", line)
        start = text.index('ARGS_JSON="$(')
        end = text.index("|| exit 2", start)
        snippet = text[start:end].strip()
        script = 'set -- "a b" "c"\n%s\necho "$ARGS_JSON"\n' % snippet
        env = dict(os.environ, PYTHONHOME="/nonexistent-freecad", PYTHONPATH="/x")
        proc = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                              env=env, timeout=60)
        self.assertEqual(proc.stdout.strip(), '["a b", "c"]', proc.stderr)
        self.assertTrue(re.search(r"G-130", text))


if __name__ == "__main__":
    unittest.main(verbosity=2)
