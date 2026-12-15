"""T-239 check kit: build, run_checks.sh --dry-run (no docker, no solve) and
the hub-side verifier's parity and zip logic."""

import copy
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod", ROOT / "tools" / "offload"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

import build_check_kit  # noqa: E402
import verify_check_results  # noqa: E402
from tests.unit.test_offload import copy_study  # noqa: E402

GOLDEN = json.loads((ROOT / "tests/fixtures/bamboo_joint/golden.json").read_text())


@unittest.skipIf(shutil.which("bash") is None, "bash not available")
class TestKit(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t239-kit-"))
        study = copy_study(self.tmp / "study")
        self.kit = build_check_kit.build(study, self.tmp / "out", image_id="sha256:abc",
                                         token="kit1")
        with zipfile.ZipFile(self.kit["path"]) as archive:
            self.names = archive.namelist()
            archive.extractall(str(self.tmp / "x"))
        self.root = self.tmp / "x" / "optifem-check-kit-0.1.0"
        for path in self.root.rglob("*.sh"):
            path.chmod(path.stat().st_mode | stat.S_IXUSR)
        self.tar = self.tmp / "optifem-runner-0.1.0.tar.gz"
        self.tar.write_bytes(b"fake image")
        subprocess.run("sha256sum %s > %s.sha256" % (self.tar.name, self.tar.name),
                       shell=True, cwd=str(self.tmp), check=True)
        # A docker that must never be called in a dry run.
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        (self.bin / "docker").write_text("#!/bin/sh\necho called >> %s/docker-called\nexit 9\n"
                                         % self.tmp)
        (self.bin / "docker").chmod(0o755)

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    @staticmethod
    def nproc():
        """What run_checks.sh sees: nproc, else its fallback 4."""
        try:
            return subprocess.run(["nproc"], capture_output=True, text=True,
                                  check=True).stdout.strip() or "4"
        except (OSError, subprocess.CalledProcessError):
            return "4"

    def meminfo(self, available_gb):
        path = self.tmp / ("meminfo-%g" % available_gb)
        path.write_text("MemTotal:       %d kB\nMemAvailable:   %d kB\n"
                        % (32 * 1048576, int(available_gb * 1048576)))
        return str(path)

    def dry(self, *extra, available_gb=16):
        env = dict(os.environ, PATH="%s:%s" % (self.bin, os.environ["PATH"]))
        if "--meminfo-file" not in extra:
            extra = list(extra) + ["--meminfo-file", self.meminfo(available_gb)]
        return subprocess.run(["bash", str(self.root / "run_checks.sh"), str(self.tar),
                               str(self.tmp / "data"), "--dry-run"] + list(extra),
                              capture_output=True, text=True, env=env, timeout=120)

    def commands(self):
        found = list((self.tmp / "data").glob("optifem-check-results-*/commands.txt"))
        self.assertEqual(len(found), 1)
        return found[0].read_text()

    def test_kit_contents(self):
        for name in ("README.txt", "run_checks.sh", "scripts/parity_container.sh",
                     "scripts/cgroup_guarded.py", "scripts/child_check.py",
                     "repo/run_study.py",
                     "repo/runner/optifem-run", "repo/runner/childcmd.py",
                     "package/optifem-job-bamboo-joint-kit1.zip",
                     "fixture/bamboo_joint/golden.json", "fixture/bamboo_joint/make.py",
                     "KIT_INFO.json", "IMAGE_ID"):
            self.assertIn("optifem-check-kit-0.1.0/" + name, self.names)
        self.assertFalse([name for name in self.names if name.endswith(".tar.gz")])
        info = json.loads((self.root / "KIT_INFO.json").read_text())
        self.assertEqual(info["image_id"], "sha256:abc")
        self.assertIn("pilot 1 + optimize 6 (Direct)", info["plan"])
        self.assertLessEqual(len((self.root / "README.txt").read_text().splitlines()), 5)

    def test_dry_run_prints_guarded_commands_and_never_calls_docker(self):
        proc = self.dry()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertFalse((self.tmp / "docker-called").exists())
        self.assertIn("dry run only", proc.stdout)
        text = self.commands()
        self.assertIn("docker load -i %s" % self.tar, text)
        runs = [line for line in text.splitlines() if " docker run " in " " + line[2:]]
        self.assertGreaterEqual(len(runs), 5)
        for line in runs:
            self.assertIn("--name optifem-check-", line)
            self.assertIn("--user %d:%d" % (os.getuid(), os.getgid()), line)
            self.assertNotIn("overcommit", line)
        for line in runs[:-1]:
            # --memory auto: 16 GB available - max(1 GB, 10 %) = 14.4 -> 14g;
            # --cpus: all host cores (the runner keeps 2 free inside).
            self.assertIn("--memory 14g", line)
            self.assertIn("--cpus %s " % self.nproc(), line)
        self.assertIn("plan /job/optifem-job-bamboo-joint-kit1.zip", text)
        self.assertIn("--memory 14g (auto: MemAvailable 16.0 GB", proc.stdout)
        self.assertIn("/kit/scripts/parity_container.sh", text)
        self.assertIn("run /job/optifem-job-bamboo-joint-kit1.zip --workdir /data/job", text)
        self.assertIn("docker run -d --name optifem-check-sr-", text)
        self.assertIn("docker stop -t 60 optifem-check-sr-", text)
        self.assertIn("resume --workdir /data/job", text)
        self.assertNotIn("rmi", text)
        self.assertNotIn("prune", text)

    def test_memory_auto(self):
        self.assertEqual(self.dry(available_gb=5).returncode, 0)
        self.assertIn("--memory 4g", self.commands())          # 5 - 1 GB
        shutil.rmtree(str(self.tmp / "data"))
        proc = self.dry(available_gb=1.5)                        # 0.5 GB left
        self.assertEqual(proc.returncode, 2)
        self.assertIn("less than 1 GB", proc.stderr)
        env = dict(os.environ, PATH="%s:%s" % (self.bin, os.environ["PATH"]))
        proc = subprocess.run(["bash", str(self.root / "run_checks.sh"), str(self.tar),
                               str(self.tmp / "d3"), "--meminfo-file",
                               self.meminfo(16)], capture_output=True, text=True,
                              env=env)
        self.assertEqual(proc.returncode, 2)                     # never for a real run
        self.assertIn("only for --dry-run", proc.stderr)
        self.assertFalse((self.tmp / "docker-called").exists())

    def test_only_parity_with_the_image_already_loaded(self):
        # A docker that reports the kit's image id as loaded; runs succeed
        # without output (so parity itself is a FAIL here: nothing measured).
        (self.bin / "docker").write_text(
            "#!/bin/sh\necho \"$*\" >> %s/docker-calls\n"
            "if [ \"$1 $2\" = \"image inspect\" ]; then echo sha256:abc; fi\nexit 0\n"
            % self.tmp)
        env = dict(os.environ, PATH="%s:%s" % (self.bin, os.environ["PATH"]))
        proc = subprocess.run(["bash", str(self.root / "run_checks.sh"), str(self.tar),
                               str(self.tmp / "data"), "--only", "parity",
                               "--memory", "4g"],
                              capture_output=True, text=True, env=env, timeout=120)
        calls = (self.tmp / "docker-calls").read_text()
        self.assertIn("already loaded with id sha256:abc (load skipped)", proc.stdout)
        self.assertNotIn("load -i", calls)
        self.assertIn("/kit/scripts/parity_container.sh", calls)
        for word in (" plan /job", "run /job", "resume", " -d "):
            self.assertNotIn(word, calls)
        self.assertEqual(proc.returncode, 1)            # nothing was measured
        self.assertIn("STEP parity: FAIL", proc.stdout)

    def test_options(self):
        proc = self.dry("--memory", "10g", "--cpus", "3", "--only", "e2e")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        text = self.commands()
        self.assertIn("--memory 10g --cpus 3", text)
        self.assertNotIn("parity_container", text)
        self.assertNotIn("resume", text)

    def test_overcommit_and_bad_tar_are_refused(self):
        env = dict(os.environ, PATH="%s:%s" % (self.bin, os.environ["PATH"]))
        proc = subprocess.run(["bash", str(self.root / "run_checks.sh"), str(self.tar),
                               str(self.tmp / "d2"), "--allow-memory-overcommit"],
                              capture_output=True, text=True, env=env)
        self.assertEqual(proc.returncode, 2)
        self.tar.write_bytes(b"changed")
        proc = self.dry()
        self.assertEqual(proc.returncode, 1)
        self.assertIn("sha256 check", proc.stdout)
        self.assertFalse((self.tmp / "docker-called").exists())


class TestVerifier(unittest.TestCase):
    def measured(self):
        values = copy.deepcopy(GOLDEN["values"])
        return values

    def test_parity_passes_at_the_pins_and_fails_outside(self):
        rows = verify_check_results.parity_rows(self.measured(), GOLDEN)
        self.assertTrue(all(ok in (True, None) for _name, ok, _d in rows))
        bad = self.measured()
        bad["reference"]["max_stress_mpa"] *= 1.031   # just outside 3 %
        rows = dict((name, ok) for name, ok, _d in verify_check_results.parity_rows(bad, GOLDEN))
        self.assertFalse(rows["reference.max_stress_mpa"])
        near = self.measured()
        near["reference"]["max_stress_mpa"] *= 1.029
        rows = dict((name, ok) for name, ok, _d in verify_check_results.parity_rows(near, GOLDEN))
        self.assertTrue(rows["reference.max_stress_mpa"])

    def test_make_golden_output_shape(self):
        """container-measured.json is what make_golden.py --out writes: the
        golden document shape with the numbers under 'values' (operator run
        2026-11-18: identical to golden)."""
        document = {key: copy.deepcopy(GOLDEN[key]) for key in GOLDEN}
        document["generated_utc"] = "2026-11-18T02:40:00Z"
        rows = verify_check_results.parity_rows(document, GOLDEN)
        self.assertTrue(all(ok in (True, None) for _name, ok, _d in rows))
        stress = dict((name, detail) for name, _ok, detail in rows)
        self.assertIn("(0.000%", stress["baseline.max_stress_mpa"])

    def test_parity_only_output_zip_passes(self):
        tmp = Path(tempfile.mkdtemp(prefix="t239-parity-only-"))
        try:
            root = tmp / "optifem-check-results-host-x"
            (root / "parity").mkdir(parents=True)
            (root / "steps.tsv").write_text("load\tPASS\tskipped\nparity\tPASS\tok\n")
            (root / "parity" / "container-measured.json").write_text(json.dumps(
                {"schema": GOLDEN["schema"], "tolerances": GOLDEN["tolerances"],
                 "values": GOLDEN["values"]}))
            out = tmp / "out.zip"
            with zipfile.ZipFile(str(out), "w") as archive:
                for path in root.rglob("*"):
                    if path.is_file():
                        archive.write(str(path), str(path.relative_to(tmp)))
            table, text = verify_check_results.verify(out, tmp / "study.json", tmp / "ev")
            self.assertFalse(table.failed, text)
            self.assertIn("| e2e | not run |", text)
            self.assertIn("OVERALL PASS", text)
        finally:
            shutil.rmtree(str(tmp), ignore_errors=True)

    def test_tolerances_are_the_golden_ones(self):
        self.assertEqual(GOLDEN["tolerances"]["max_stress_rel"], 0.03)
        self.assertEqual(GOLDEN["tolerances"]["mass_rel"], 0.005)

    def test_resources_lines_checked_against_remote_cores(self):
        manifest = {"remote": {"cores": 12}, "stages": [{"resources": {
            "doe": "resources: 6 workers \u00d7 1 thread (memory: 1.9 GB/run)",
            "verify": "resources: 1 worker \u00d7 10 threads (x)"}}]}
        table = verify_check_results.Table()
        self.assertTrue(verify_check_results.check_resources(table, "e2e", manifest))
        manifest["stages"][0]["resources"]["doe"] = "resources: 6 workers \u00d7 2 threads (x)"
        self.assertFalse(verify_check_results.check_resources(table, "e2e", manifest))
        self.assertFalse(verify_check_results.check_resources(
            table, "e2e", {"remote": {"cores": 12}, "stages": [{}]}))

    def test_table(self):
        table = verify_check_results.Table()
        table.add("a", True, "x")
        table.add("b", "info", "y")
        self.assertFalse(table.failed)
        table.add("c", False, "z")
        self.assertTrue(table.failed)
        self.assertIn("OVERALL FAIL", table.text())


class TestParityEnvironment(unittest.TestCase):
    """The parity measure gets UTF-8 output and never FreeCAD's PYTHONHOME
    for /usr/bin/python3 children (operator run, 2026-11-17)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t239-parity-env-"))

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def guarded(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "kit_cgroup_guarded", ROOT / "tools/offload/check_kit/cgroup_guarded.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

    def test_guarded_prepare(self):
        import io
        environ = {"PYTHONHOME": "/opt/freecad/squashfs-root/usr", "PREFIX": "/x",
                   "PATH": "/usr/bin"}
        raw = io.BytesIO()
        stream = io.TextIOWrapper(raw, encoding="ascii")
        removed = self.guarded().prepare(environ, streams=[stream])
        self.assertEqual(sorted(removed), ["PREFIX", "PYTHONHOME"])
        self.assertNotIn("PYTHONHOME", environ)
        self.assertEqual(environ["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(environ["LC_ALL"], "C.UTF-8")
        stream.write("2 per worker \u00d7 3\n")      # the print that crashed
        stream.flush()
        self.assertIn("\u00d7".encode("utf-8"), raw.getvalue())

    def fake_kit(self):
        kit = self.tmp / "kit"
        (kit / "repo" / "runner").mkdir(parents=True)
        (kit / "scripts").mkdir()
        (kit / "fixture" / "bamboo_joint").mkdir(parents=True)
        (kit / "repo" / "run_study.py").write_text("")
        (kit / "repo" / "runner" / "childcmd.py").write_text("")
        # A launcher that only records its environment and argv (no FreeCAD).
        (kit / "repo" / "runner" / "optifem-run").write_text(
            "#!/bin/bash\nenv > %s/env.txt\necho \"$@\" > %s/args.txt\n"
            % (self.tmp, self.tmp))
        (kit / "scripts" / "cgroup_guarded.py").write_text("")
        addon = self.tmp / "addon" / "Mod" / "OptiFEM"
        addon.mkdir(parents=True)
        (self.tmp / "out").mkdir()
        return kit

    def run_script(self, setup_only):
        kit = self.fake_kit()
        env = dict(os.environ, PYTHONHOME="/opt/freecad/squashfs-root/usr",
                   PARITY_KIT=str(kit), PARITY_ADDON=str(self.tmp / "addon" / "Mod"),
                   PARITY_OUT=str(self.tmp / "out"), PARITY_WORK=str(self.tmp / "w"),
                   PARITY_SETUP_ONLY="1" if setup_only else "0")
        env.pop("LC_ALL", None)
        proc = subprocess.run(["bash", str(ROOT / "tools/offload/check_kit/parity_container.sh")],
                              env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        environ = dict(line.split("=", 1) for line in
                       (self.tmp / "env.txt").read_text().splitlines() if "=" in line)
        return environ, (self.tmp / "args.txt").read_text()

    def test_measure_command_environment(self):
        environ, args = self.run_script(setup_only=False)
        self.assertEqual(environ.get("PYTHONIOENCODING"), "utf-8")
        self.assertEqual(environ.get("LC_ALL"), "C.UTF-8")
        self.assertNotIn("PYTHONHOME", environ)
        self.assertIn("cgroup_guarded.py", args)
        self.assertIn("make_golden.py --workdir", args)
        self.assertIn("--out %s/container-measured.json" % (self.tmp / "out"), args)

    def test_setup_only_environment(self):
        environ, args = self.run_script(setup_only=True)
        self.assertNotIn("PYTHONHOME", environ)
        self.assertIn("child_check.py", args)        # last launcher call
        self.assertNotIn("make_golden", args)


class TestVerifierPaths(unittest.TestCase):
    def test_relative_paths_and_no_reuse(self):
        tmp = Path(tempfile.mkdtemp(prefix="t239-verify-"))
        cwd = os.getcwd()
        try:
            os.chdir(str(tmp))
            (tmp / "ev" / "returned").mkdir(parents=True)
            with self.assertRaises(SystemExit) as ctx:
                verify_check_results.verify("out.zip", "study/study.json", "ev")
            text = str(ctx.exception)
            self.assertIn(str(tmp / "ev"), text)          # resolved to absolute
            self.assertIn("pass a new --evid", text)
        finally:
            os.chdir(cwd)
            shutil.rmtree(str(tmp), ignore_errors=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
