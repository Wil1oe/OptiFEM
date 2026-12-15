"""T-239 (F-04): offload job package, container entry logic, result zip and
import, with fakes only (no FreeCAD, no solve, no Docker)."""

import hashlib
import io
import json
import os
import shutil
import sqlite3
import sys
import tempfile
import types
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import hardware, offload, study_db  # noqa: E402
from OptiFEM.cli import optifem_job  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "bamboo_joint"


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def copy_study(dest):
    dest.mkdir(parents=True, exist_ok=True)
    for name in ("study.json", "materials.csv", "test-1.FCStd"):
        shutil.copy2(str(FIXTURE / name), str(dest / name))
    return dest / "study.json"


SETTINGS = {"workers": "auto", "threads_per_worker": "auto", "samples": 6,
            "seed": 0, "selection": "direct", "timeout_s": 1800,
            "mesh": {"size": 8.0, "order": 1}}


class TempCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t239-"))

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def package(self, stages=("pilot", "optimize"), settings=None, token="tok1",
                **kwargs):
        study = copy_study(self.tmp / "study")
        built = offload.build_package(study, list(stages), dict(settings or SETTINGS),
                                      out_dir=self.tmp / "out", token=token,
                                      now=1.0e9, full_chain=True, **kwargs)
        return study, built


# ---------------------------------------------------------------- package
class TestPackage(TempCase):
    def test_contents_and_job_json(self):
        study, built = self.package()
        path = Path(built["path"])
        self.assertEqual(path.name, "optifem-job-bamboo-joint-tok1.zip")
        with zipfile.ZipFile(str(path)) as archive:
            names = archive.namelist()
            job = json.loads(archive.read("job.json"))
            manifest = json.loads(archive.read("addon/MANIFEST.json"))
            copy = json.loads(archive.read("study/study.json"))
            readme = archive.read("README.txt").decode()
        for name in ("job.json", "README.txt", "study/study.json", "study/test-1.FCStd",
                     "study/materials.csv", "addon/MANIFEST.json",
                     "addon/Mod/OptiFEM/cli/run_study.py",
                     "addon/Mod/OptiFEM/cli/optifem_job.py",
                     "addon/Mod/OptiFEM/core/offload.py",
                     "addon/Mod/OptiFEM/cli/optifem-run", "addon/Mod/OptiFEM/worker.py"):
            self.assertIn(name, names)
        self.assertFalse([name for name in names if "__pycache__" in name
                          or name.endswith(".pyc")])
        self.assertEqual(job["schema"], "optifem/job/v1")
        self.assertEqual(job["token"], "tok1")
        self.assertEqual(job["created_utc"], "2001-09-09T01:46:40Z")
        self.assertEqual(job["addon"]["tree_sha256"], manifest["tree_sha256"])
        self.assertEqual(job["addon"]["version"], "0.1.0")
        self.assertIn("bundle_sha256", job)
        self.assertEqual([item["stage"] for item in job["stages"]], ["pilot", "optimize"])
        self.assertEqual(job["stages"][0]["run_dir"], "pilot-tok1")
        self.assertEqual(job["resources"], {"workers": "auto", "threads_per_worker": "auto"})
        self.assertEqual(job["expected_toolchain"],
                         {"freecad": "1.1.4", "gmsh": "4.13.1", "ccx": "2.21"})
        self.assertTrue(job["expected_signatures"][0]["signature"])
        roles = {item["role"]: item for item in job["study_files"]}
        self.assertEqual(roles["base_document"]["sha256"], sha(study.parent / "test-1.FCStd"))
        self.assertEqual(roles["study"]["sha256"], sha(study))
        self.assertEqual(copy["base_document"], "test-1.FCStd")
        self.assertEqual(copy["materials_file"], "materials.csv")
        # T-241: packages ask for the slim runner image 0.2.1 + the toolchain.
        self.assertIn("docker load -i optifem-runner-0.2.1.tar.gz", readme)
        self.assertEqual(job["runner_image"], "optifem-runner:0.2.1")
        self.assertIn("--workdir /data/tok1", readme)

    def test_exact_args_of_the_stages(self):
        _study, built = self.package()
        pilot, optimize = built["job"]["stages"]
        self.assertEqual(pilot["args"][:6], ["--samples", "1", "--workers", "1",
                                              "--threads-per-worker", "@THREADS@"])
        self.assertEqual(optimize["args"][:11],
                         ["--optimize", "--optimize-samples", "6", "--optimize-workers",
                          "@WORKERS@", "--optimize-seed", "0", "--threads-per-worker",
                          "@THREADS@", "--selection", "direct"])
        for item in (pilot, optimize):
            self.assertIn("--mesh-size", item["args"])
            self.assertEqual(item["args"][-2:], ["--timeout", "1800"])
            self.assertNotIn("--allow-memory-overcommit", item["args"])
        self.assertEqual(offload.plan_text(built["job"]),
                         "pilot 1 + optimize 6 (Direct) %s workers auto %s threads auto"
                         % (chr(0xB7), chr(0xB7)))

    def test_operator_files_never_change(self):
        study = copy_study(self.tmp / "study")
        before = {name: sha(study.parent / name) for name in os.listdir(study.parent)}
        offload.build_package(study, ["optimize"], SETTINGS, out_dir=self.tmp / "out")
        after = {name: sha(study.parent / name) for name in os.listdir(study.parent)}
        self.assertEqual(before, after)

    def test_deterministic_apart_from_job_json(self):
        _s, first = self.package(token="same")
        data1 = Path(first["path"]).read_bytes()
        Path(first["path"]).unlink()
        _s, second = self.package(token="same")
        self.assertEqual(data1, Path(second["path"]).read_bytes())

    def test_refusals(self):
        study = copy_study(self.tmp / "study")
        cases = [(["export"], "runs locally"), (["optimize", "report"], "runs locally"),
                 (["converge"], "converge needs the optimize"),
                 (["optimize", "pilot"], "order"), (["campaign"], "not offloaded"),
                 ([], "no stage")]
        for stages, needle in cases:
            with self.assertRaises(offload.OffloadError) as ctx:
                offload.build_package(study, stages, SETTINGS, out_dir=self.tmp / "o")
            self.assertIn(needle, str(ctx.exception), stages)
        with self.assertRaises(offload.OffloadError) as ctx:
            offload.build_package(study, ["optimize"],
                                  dict(SETTINGS, allow_memory_overcommit=True),
                                  out_dir=self.tmp / "o")
        self.assertIn("memory guard", str(ctx.exception))
        (study.parent / "test-1.FCStd").rename(study.parent / "moved.FCStd")
        with self.assertRaises(offload.OffloadError) as ctx:
            offload.build_package(study, ["optimize"], SETTINGS, out_dir=self.tmp / "o")
        self.assertIn("base model is missing", str(ctx.exception))
        bad = self.tmp / "bad.json"
        bad.write_text("{}")
        with self.assertRaises(offload.OffloadError) as ctx:
            offload.build_package(bad, ["optimize"], SETTINGS, out_dir=self.tmp / "o")
        self.assertIn("study is invalid", str(ctx.exception))
        self.assertFalse((self.tmp / "o").exists() and list((self.tmp / "o").iterdir()))

    def test_absolute_base_document_is_rewritten_in_the_copy_only(self):
        study = copy_study(self.tmp / "study")
        data = json.loads(study.read_text())
        model = self.tmp / "elsewhere" / "model.FCStd"
        model.parent.mkdir()
        shutil.copy2(str(study.parent / "test-1.FCStd"), str(model))
        shutil.copy2(str(study.parent / "materials.csv"), str(model.parent))
        data["base_document"] = str(model)
        study.write_text(json.dumps(data))
        original = study.read_text()
        built = offload.build_package(study, ["optimize"], SETTINGS, out_dir=self.tmp / "o")
        with zipfile.ZipFile(built["path"]) as archive:
            copy = json.loads(archive.read("study/study.json"))
            self.assertIn("study/model.FCStd", archive.namelist())
        self.assertEqual(copy["base_document"], "model.FCStd")
        self.assertEqual(study.read_text(), original)

    def test_stage_plan_helpers(self):
        self.assertEqual(offload.stages_from_settings({"full_chain": True}),
                         ["pilot", "optimize"])
        self.assertEqual(offload.stages_from_settings({"mode": "convergence"}), ["converge"])
        self.assertEqual(offload.stages_from_settings({"mode": "export"}), ["export"])
        args = offload.stage_args("converge", {"workers": 6, "threads_per_worker": 2})
        self.assertEqual(args[:5], ["--converge", "--workers", "2",
                                    "--threads-per-worker", "2"])
        with self.assertRaises(offload.OffloadError):
            offload.stage_args("optimize", {"workers": 0})
        # T-239: auto stays auto (run_study sizes each phase); explicit wins
        self.assertEqual(offload.resolve_resources({"workers": "auto",
                                                    "threads_per_worker": "auto"}, 4),
                         ("auto", "auto"))
        self.assertEqual(offload.resolve_resources({"workers": "auto",
                                                    "threads_per_worker": 2}, 12), (5, 2))
        self.assertEqual(offload.resolve_resources({"workers": 3,
                                                    "threads_per_worker": "auto"}, 12),
                         (3, "auto"))
        self.assertEqual(offload.resolve_args(
            ["--optimize-workers", "@WORKERS@", "--threads-per-worker", "@THREADS@",
             "--workers", "@WORKERS_MAX2@"], 5, 1),
            ["--optimize-workers", "5", "--threads-per-worker", "1", "--workers", "2"])
        self.assertEqual(offload.resolve_args(
            ["--optimize-workers", "@WORKERS@", "--threads-per-worker", "@THREADS@",
             "--workers", "@WORKERS_MAX2@"], "auto", "auto"),
            ["--optimize-workers", "auto", "--threads-per-worker", "auto",
             "--workers", "auto"])


class TestUnpack(TempCase):
    def test_unpack_verifies_the_addon(self):
        _study, built = self.package()
        job = offload.unpack_package(built["path"], self.tmp / "remote" / "package")
        self.assertEqual(job["token"], "tok1")
        self.assertTrue((self.tmp / "remote/package/addon/Mod/OptiFEM/cli/optifem-run")
                        .stat().st_mode & 0o100)

    def test_changed_addon_file_is_refused(self):
        _study, built = self.package()
        tampered = self.tmp / "tampered.zip"
        with zipfile.ZipFile(built["path"]) as source, \
                zipfile.ZipFile(str(tampered), "w") as target:
            for info in source.infolist():
                data = source.read(info.filename)
                if info.filename.endswith("core/runner.py"):
                    data += b"\n# changed\n"
                target.writestr(info, data)
        with self.assertRaises(offload.OffloadError) as ctx:
            offload.unpack_package(tampered, self.tmp / "remote2")
        self.assertIn("addon file changed: core/runner.py", str(ctx.exception))

    def test_unsafe_member_is_refused(self):
        bad = self.tmp / "bad.zip"
        with zipfile.ZipFile(str(bad), "w") as archive:
            archive.writestr("job.json", "{}")
            archive.writestr("../evil", "x")
        with self.assertRaises(offload.OffloadError):
            offload.read_package(bad)


# ---------------------------------------------------------------- cgroups
class TestCgroup(TempCase):
    def write(self, name, text):
        path = self.tmp / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def test_v2_limits(self):
        self.write("cpu.max", "400000 100000\n")
        self.write("memory.max", str(8 * 1024 ** 3))
        self.write("memory.current", str(3 * 1024 ** 3))
        self.write("memory.stat", "anon 100\ninactive_file %d\n" % (1024 ** 3))
        self.assertEqual(hardware.cgroup_cpu_limit(str(self.tmp)), 4.0)
        cg = hardware.cgroup_memory(str(self.tmp))
        self.assertEqual(cg["limit"], 8 * 1024 ** 3)
        self.assertEqual(cg["available"], 6 * 1024 ** 3)
        capped = hardware.cap_meminfo({"total": 15 * 1024 ** 3,
                                       "available": 10 * 1024 ** 3}, cg)
        self.assertEqual(capped["total"], 8 * 1024 ** 3)
        self.assertEqual(capped["available"], 6 * 1024 ** 3)
        low = hardware.cap_meminfo({"total": 15 * 1024 ** 3, "available": 2 * 1024 ** 3}, cg)
        self.assertEqual(low["available"], 2 * 1024 ** 3)  # never raised

    def test_no_limit_and_v1(self):
        self.write("cpu.max", "max 100000\n")
        self.write("memory.max", "max\n")
        self.assertIsNone(hardware.cgroup_cpu_limit(str(self.tmp)))
        self.assertIsNone(hardware.cgroup_memory(str(self.tmp)))
        self.assertEqual(hardware.cap_meminfo({"total": 5, "available": 3}, None if False
                                              else {}), {"total": 5, "available": 3})
        v1 = self.tmp / "v1"
        for name, text in (("cpu/cpu.cfs_quota_us", "200000"),
                           ("cpu/cpu.cfs_period_us", "100000"),
                           ("memory/memory.limit_in_bytes", str(4 * 1024 ** 3)),
                           ("memory/memory.usage_in_bytes", str(1024 ** 3)),
                           ("memory/memory.stat", "total_inactive_file 0\n")):
            path = v1 / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.assertEqual(hardware.cgroup_cpu_limit(str(v1)), 2.0)
        self.assertEqual(hardware.cgroup_memory(str(v1))["available"], 3 * 1024 ** 3)

    def test_guard_reader_is_capped_once(self):
        module = types.SimpleNamespace(meminfo=lambda path=None: {"total": 100,
                                                                  "available": 90})
        cg = {"limit": 50, "available": 20}
        self.assertTrue(hardware.install_cgroup_guard(module, lambda: cg))
        self.assertFalse(hardware.install_cgroup_guard(module, lambda: cg))
        self.assertEqual(module.meminfo(), {"total": 50, "available": 20,
                                            "cgroup_limit": 50})

    def test_cores_capped_by_quota(self):
        with mock.patch.object(hardware, "cgroup_cpu_limit", return_value=2.5):
            self.assertLessEqual(hardware.usable_cores(), 3)
        with mock.patch.object(hardware, "cgroup_cpu_limit", return_value=None):
            self.assertGreaterEqual(hardware.usable_cores(), 1)


# ---------------------------------------------------------------- runner
VALUES = [{"Bamboo_OD": 60.0, "Bamboo_Wall_Thickness": 8.0},
          {"Bamboo_OD": 70.0, "Bamboo_Wall_Thickness": 10.0},
          {"Bamboo_OD": 55.0, "Bamboo_Wall_Thickness": 6.0},
          {"Bamboo_OD": 80.0, "Bamboo_Wall_Thickness": 12.0}]


def fake_store(store_dir, values_list, done=None):
    """A store with solved variants (job.json, run/result.json, raw files)."""
    store = study_db.RunStore(Path(store_dir) / "study.db")
    for values in values_list:
        store.enqueue(values, signature="sig1")
    for row in store.rows():
        variant = study_db.variant_dir(store_dir, row)
        (variant / "run" / "work").mkdir(parents=True, exist_ok=True)
        (variant / "job.json").write_text(json.dumps({"run_token": "t", "parameters": []}))
        (variant / "run" / "job.frd").write_bytes(b"F" * 300)
        (variant / "run" / "job.inp").write_text("*NODE\n")
        (variant / "run" / "Body.msh").write_text("mesh")
        (variant / "run" / "work" / "test-1.FCStd").write_bytes(b"doc")
        (variant / "run" / "mesh_meta.json").write_text("{}")
        result = variant / "run" / "result.json"
        result.write_text(json.dumps({"status": "ok", "run_token": "t",
                                      "outputs": {"job.frd": 300},
                                      "toolchain": {"freecad": "1.1.4", "gmsh": "4.13.1",
                                                    "ccx": "2.21", "runtime": "container"},
                                      "results": {"mass_kg": 0.1}}))
        if done is None or row["param_hash"] in done:
            store.finish(row["run_id"], "done", result_path=str(result), wall_time=1.0)
    store.close()


class FakeProcess:
    def __init__(self, code=0, polls=1, on_poll=None):
        self.code = code
        self.left = polls
        self.on_poll = on_poll
        self.pid = 4242
        self.ended = False

    def poll(self):
        if self.on_poll:
            self.on_poll(self)
        if self.ended:
            return self.code
        if self.left > 0:
            self.left -= 1
            return None
        self.ended = True
        return self.code

    def wait(self):
        self.ended = True
        return self.code


class RunnerCase(TempCase):
    def setUp(self):
        super().setUp()
        self.study, self.built = self.package()
        self.job_dir = self.tmp / "data" / "tok1"
        self.launches = []

    def start(self, launcher):
        p = optifem_job.paths(self.job_dir)
        job = offload.unpack_package(self.built["path"], p["package"])
        p["meta"].mkdir(parents=True, exist_ok=True)
        runner = optifem_job.Runner(self.job_dir, launcher=launcher,
                                    stopper=self.stopper, poll_s=0)
        state = runner.new_state(job, self.built["sha256"], self.built["bytes"])
        return runner, state

    def stopper(self, process):
        process.code = -15
        process.ended = True
        return {"killed": [process.pid]}

    def simulate(self, command, run_dir, stage_fail=False):
        """What a stage child leaves behind."""
        work = self.job_dir / "work"
        self.launches.append(command)
        if "--optimize" in command:
            fake_store(work / "doe", VALUES)
            fake_store(work / "verify", [VALUES[2]])
            chosen = {"values": VALUES[2], "mass_kg": 0.05}
            (work / "optimization.json").write_text(json.dumps(
                {"status": "passed", "chosen": chosen, "pareto": [chosen]}))
            (work / "run.log").write_text("optimize log\n")
        else:
            fake_store(run_dir, [VALUES[1]])
            (run_dir / "summary.json").write_text(json.dumps(
                {"completed": 0 if stage_fail else 1, "failed": 1 if stage_fail else 0}))
        return FakeProcess()


class TestRunner(RunnerCase):
    def test_plan_runs_and_writes_the_result_zip(self):
        runner, state = self.start(self.simulate)
        with mock.patch.object(hardware, "usable_cores", return_value=4):
            code = runner.run_plan(state)
        self.assertEqual(code, 0)
        self.assertEqual(state["state"], "completed")
        self.assertEqual(len(self.launches), 2)
        pilot_cmd, opt_cmd = self.launches
        self.assertIn("optifem_job.py", pilot_cmd)
        self.assertEqual(pilot_cmd[pilot_cmd.index("optifem_job.py") + 1], "_stage")
        self.assertIn(str((self.job_dir / "work" / "pilot-tok1").resolve()), pilot_cmd)
        self.assertIn("--force", opt_cmd)
        self.assertNotIn("--allow-memory-overcommit", opt_cmd)
        self.assertEqual(opt_cmd[opt_cmd.index("--optimize-workers") + 1], "auto")
        self.assertEqual(opt_cmd[opt_cmd.index("--threads-per-worker") + 1], "auto")
        self.assertEqual(pilot_cmd[pilot_cmd.index("--workers") + 1], "1")
        zip_path = self.job_dir / "optifem-results-tok1.zip"
        self.assertTrue(zip_path.is_file())
        with zipfile.ZipFile(str(zip_path)) as archive:
            names = set(archive.namelist())
            manifest = json.loads(archive.read("manifest.json"))
        self.assertEqual(manifest["schema"], "optifem/results/v1")
        self.assertEqual(manifest["status"], "completed")
        self.assertEqual(manifest["package_sha256"], self.built["sha256"])
        self.assertEqual(manifest["toolchain"]["freecad"], "1.1.4")
        self.assertEqual([item["state"] for item in manifest["stages"]], ["done", "done"])
        self.assertEqual(manifest["stages"][1]["counts"]["done"], 5)
        self.assertIn("paths", manifest["remote"])
        for name in ("work/optimization.json", "work/doe/study.db", "work/verify/study.db",
                     "work/run.log", "offload/state.json", "offload/job.json",
                     "offload/run.log"):
            self.assertIn(name, names)
        self.assertNotIn("work/campaign/lock.json", names)
        # raw files only for the optimum, baseline candidates and verify
        def has(values, store, name):
            row_dir = "work/%s/variants/%s/run/%s" % (
                store, study_db.canonical_hash(values)[:16], name)
            return row_dir in names
        self.assertTrue(has(VALUES[2], "verify", "job.frd"))
        self.assertTrue(has(VALUES[2], "doe", "job.frd"))    # chosen optimum
        self.assertTrue(has(VALUES[0], "doe", "job.frd"))    # baseline (first DOE row)
        self.assertTrue(has(VALUES[1], "doe", "job.frd"))    # second candidate
        self.assertFalse(has(VALUES[3], "doe", "job.frd"))   # ordinary DOE sample
        self.assertFalse(has(VALUES[3], "doe", "Body.msh"))
        self.assertTrue(has(VALUES[3], "doe", "result.json"))
        self.assertTrue(has(VALUES[3], "doe", "mesh_meta.json"))
        self.assertFalse(has(VALUES[2], "doe", "work/test-1.FCStd"))
        with zipfile.ZipFile(str(zip_path)) as archive:
            pruned = json.loads(archive.read("work/doe/variants/%s/run/result.json"
                                             % study_db.canonical_hash(VALUES[3])[:16]))
            kept = json.loads(archive.read("work/doe/variants/%s/run/result.json"
                                           % study_db.canonical_hash(VALUES[0])[:16]))
        self.assertTrue(pruned["pruned"])
        self.assertNotIn("pruned", kept)
        # sha256 of every member in the manifest
        with zipfile.ZipFile(str(zip_path)) as archive:
            for name, entry in manifest["files"].items():
                self.assertEqual(hashlib.sha256(archive.read(name)).hexdigest(),
                                 entry["sha256"])

    def test_full_keeps_everything(self):
        runner, state = self.start(self.simulate)
        runner.full = True
        runner.run_plan(state)
        with zipfile.ZipFile(str(self.job_dir / "optifem-results-tok1.zip")) as archive:
            names = archive.namelist()
        self.assertIn("work/doe/variants/%s/run/job.frd"
                      % study_db.canonical_hash(VALUES[3])[:16], names)

    def test_failed_pilot_stops_the_plan_honestly(self):
        runner, state = self.start(lambda c, r: self.simulate(c, r, stage_fail=True))
        code = runner.run_plan(state)
        self.assertEqual(code, 1)
        self.assertEqual(state["state"], "failed")
        self.assertEqual(len(self.launches), 1)
        self.assertEqual([item["state"] for item in state["stages"]], ["failed", "pending"])
        with zipfile.ZipFile(str(self.job_dir / "optifem-results-tok1.zip")) as archive:
            manifest = json.loads(archive.read("manifest.json"))
        self.assertEqual(manifest["status"], "failed")
        self.assertIn("pilot sample did not pass", manifest["reason"])

    def test_refused_stage_uses_the_exit_record(self):
        def launcher(command, run_dir):
            self.launches.append(command)
            (run_dir / "campaign").mkdir(parents=True, exist_ok=True)
            (run_dir / "campaign" / "exit.json").write_text(json.dumps(
                {"state": "refused", "reason": "cannot start: memory does not fit"}))
            return FakeProcess(code=2)
        runner, state = self.start(launcher)
        self.assertEqual(runner.run_plan(state), 2)
        self.assertEqual(state["state"], "refused")
        self.assertIn("memory does not fit", state["reason"])

    def test_sigterm_stops_writes_record_and_zip_then_resume_completes(self):
        def launcher(command, run_dir):
            if "--optimize" not in command:
                return self.simulate(command, run_dir)
            self.launches.append(command)
            fake_store(self.job_dir / "work" / "doe", VALUES[:2])

            def poll(process):
                runner.on_signal(15, None)   # docker stop -> SIGTERM
            return FakeProcess(polls=10 ** 6, on_poll=poll)
        runner, state = self.start(launcher)
        code = runner.run_plan(state)
        self.assertEqual(code, 3)
        self.assertEqual(state["state"], "stopped")
        self.assertEqual([item["state"] for item in state["stages"]], ["done", "stopped"])
        record = json.loads((self.job_dir / "work/campaign/stopped.json").read_text())
        self.assertEqual(record["stage"], "optimize")
        self.assertTrue(record["chain_active"])
        self.assertEqual(record["chain_index"], 1)
        self.assertEqual(record["chain_results"], [["pilot", "completed", 0, "ok"]])
        self.assertNotIn("--force", record["args"])
        self.assertEqual(record["run_dir"], str((self.job_dir / "work").resolve()))
        with zipfile.ZipFile(str(self.job_dir / "optifem-results-tok1.zip")) as archive:
            manifest = json.loads(archive.read("manifest.json"))
            self.assertIn("work/campaign/stopped.json", archive.namelist())
        self.assertEqual(manifest["status"], "stopped")
        # resume (a new container on the same /data)
        self.launches = []
        state = optifem_job.read_state(self.job_dir / "offload")
        state["heartbeat_epoch"] = 0
        resumed = optifem_job.Runner(self.job_dir, launcher=self.simulate,
                                     stopper=self.stopper, poll_s=0)
        self.assertEqual(resumed.run_plan(state, resume=True), 0)
        self.assertEqual(len(self.launches), 1)
        self.assertIn("--resume", self.launches[0])
        self.assertNotIn("--force", self.launches[0])
        self.assertEqual(state["state"], "completed")
        self.assertTrue(list((self.job_dir / "previous").glob("*.zip")))

    def test_stop_request_file_from_another_container(self):
        def launcher(command, run_dir):
            self.launches.append(command)
            return FakeProcess(polls=10 ** 6, on_poll=lambda _p: None)
        runner, state = self.start(launcher)
        (self.job_dir / "offload" / "stop.request").write_text("{}")
        # requested before the first stage starts: nothing is launched
        self.assertEqual(runner.run_plan(state), 3)
        self.assertEqual(self.launches, [])

    def test_status_payload(self):
        runner, state = self.start(self.simulate)
        runner.run_plan(state)
        payload = optifem_job.status_payload(self.job_dir)
        self.assertEqual(payload["state"], "completed")
        self.assertEqual(payload["job"], "bamboo-joint-tok1")
        self.assertTrue(payload["result_zip"]["path"].endswith("optifem-results-tok1.zip"))
        stale = json.loads((self.job_dir / "offload/state.json").read_text())
        stale.update(state="running", heartbeat_epoch=1.0)
        (self.job_dir / "offload/state.json").write_text(json.dumps(stale))
        self.assertEqual(optifem_job.status_payload(self.job_dir)["state"], "stalled")


class TestRunCommand(TempCase):
    def test_disk_check_refuses_with_sizes(self):
        job = {"stages": [{"stage": "optimize", "args": ["--optimize-samples", "100"]}]}
        ok, text = optifem_job.disk_check(self.tmp, job, 1000,
                                          environ={"OPTIFEM_OFFLOAD_PER_SOLVE_MB": "1e9"})
        self.assertFalse(ok)
        self.assertIn("158 planned solves", text)
        self.assertIn("free disk", text)
        ok, _text = optifem_job.disk_check(self.tmp, {"stages": []}, 1,
                                           environ={"OPTIFEM_OFFLOAD_PER_SOLVE_MB": "0"})
        self.assertEqual(ok, shutil.disk_usage(str(self.tmp)).free >= 2 * 1024 ** 3 + 4)

    def test_run_refuses_low_disk_and_non_empty_workdir(self):
        _study, built = self.package()
        work = self.tmp / "data" / "x"
        with mock.patch.object(optifem_job, "disk_check", return_value=(False, "free 1 B")):
            self.assertEqual(optifem_job.main(["run", built["path"], "--workdir", str(work)]),
                             2)
        self.assertFalse(work.exists())
        work.mkdir(parents=True)
        (work / "other").write_text("x")
        self.assertEqual(optifem_job.main(["run", built["path"], "--workdir", str(work)]), 2)

    def test_stop_command_writes_request_and_guard_flag(self):
        meta = self.tmp / "j" / "offload"
        meta.mkdir(parents=True)
        (meta / "state.json").write_text(json.dumps(
            {"job": {"id": "x"}, "stages": [{"stage": "optimize", "run_dir": ".",
                                             "state": "running"}]}))
        self.assertEqual(optifem_job.main(["stop", "--workdir", str(self.tmp / "j")]), 0)
        self.assertTrue((meta / "stop.request").is_file())
        self.assertTrue((self.tmp / "j" / "work" / "campaign" / "stop.flag").is_file())

    def test_stage_child_installs_guard_and_refuses_overcommit(self):
        self.assertEqual(optifem_job.stage_main(["--allow-memory-overcommit"]), 2)


# ---------------------------------------------------------------- import
class TestImport(RunnerCase):
    def run_job(self, launcher=None):
        runner, state = self.start(launcher or self.simulate)
        runner.run_plan(state)
        return self.job_dir / "optifem-results-tok1.zip"

    def test_import_extracts_into_a_new_folder_and_rewrites_paths(self):
        zip_path = self.run_job()
        result = offload.import_results(zip_path)
        dest = self.study.parent / "run-offload-tok1"
        self.assertEqual(Path(result["dest"]), dest.resolve())
        self.assertTrue((dest / "optimization.json").is_file())
        self.assertTrue((dest / "offload" / "manifest.json").is_file())
        self.assertTrue((dest / "offload" / "import.json").is_file())
        rows = study_db.read_rows(dest / "doe" / "study.db")
        for row in rows:
            self.assertTrue(row["result_path"].startswith(str(dest.resolve())), row)
            self.assertTrue(Path(row["result_path"]).is_file())
        # remote records under offload/ keep the remote paths (provenance)
        self.assertIn(str(self.job_dir), (dest / "offload" / "state.json").read_text())
        for path in dest.rglob("*.json"):
            if "offload" not in path.relative_to(dest).parts:
                self.assertNotIn(str(self.job_dir), path.read_text(), path)
        self.assertIn("imported optifem-results-tok1.zip", (dest / "run.log").read_text())
        self.assertEqual(result["toolchain"]["ccx"], "2.21")
        # the export rule finds the optimum and keeps the toolchain metadata
        from OptiFEM.cli import run_study
        scope = run_study.export_scope(dest)
        self.assertEqual(len(scope["rows"]), 5)
        with self.assertRaises(offload.OffloadError) as ctx:
            offload.import_results(zip_path)
        self.assertIn("never overwritten", str(ctx.exception))

    def test_stop_record_is_local_after_import(self):
        def launcher(command, run_dir):
            if "--optimize" not in command:
                return self.simulate(command, run_dir)
            fake_store(self.job_dir / "work" / "doe", VALUES[:2])
            return FakeProcess(polls=10 ** 6, on_poll=lambda _p: runner.on_signal(15, None))
        runner, state = self.start(launcher)
        runner.run_plan(state)
        result = offload.import_results(self.job_dir / "optifem-results-tok1.zip",
                                        into=self.tmp / "imported")
        record = json.loads((self.tmp / "imported/campaign/stopped.json").read_text())
        self.assertEqual(record["run_dir"], str((self.tmp / "imported").resolve()))
        self.assertEqual(record["study"], str(self.study.resolve()))
        self.assertEqual(result["status"], "stopped")
        from OptiFEM.gui import run_tab as logic
        self.assertEqual(logic.read_stop_record(self.tmp / "imported")["stage"], "optimize")

    def test_changed_local_study_is_refused_with_names(self):
        zip_path = self.run_job()
        with open(str(self.study.parent / "materials.csv"), "a") as handle:
            handle.write("\n")
        with self.assertRaises(offload.OffloadError) as ctx:
            offload.import_results(zip_path)
        self.assertIn("materials.csv", str(ctx.exception))
        self.assertNotIn("test-1.FCStd", str(ctx.exception))
        self.assertFalse((self.study.parent / "run-offload-tok1").exists())

    def test_integrity_problems_are_refused(self):
        zip_path = self.run_job()
        broken = self.tmp / "broken.zip"
        with zipfile.ZipFile(str(zip_path)) as source, \
                zipfile.ZipFile(str(broken), "w") as target:
            for info in source.infolist():
                data = source.read(info.filename)
                if info.filename == "work/optimization.json":
                    data = data.replace(b"passed", b"failed")
                target.writestr(info, data)
        with self.assertRaises(offload.OffloadError) as ctx:
            offload.import_results(broken)
        self.assertIn("sha256 mismatch: work/optimization.json", str(ctx.exception))
        (self.tmp / "junk.zip").write_bytes(b"not a zip")
        with self.assertRaises(offload.OffloadError):
            offload.import_results(self.tmp / "junk.zip")

    def test_cli_import_and_export(self):
        from OptiFEM.cli import run_study
        zip_path = self.run_job()
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            code = run_study.main(["--import-results", str(zip_path), "--into",
                                   str(self.tmp / "cli-import")])
        self.assertEqual(code, 0)
        self.assertIn("Imported cli-import: completed", out.getvalue())
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            code = run_study.main(["--offload-export", str(self.tmp / "pkg") + "/",
                                   "--study", str(self.study), "--report"])
        self.assertEqual(code, 0)  # --report is not a stage flag: pilot
        with mock.patch("sys.stderr", err):
            code = run_study.main(["--offload-export", str(self.tmp / "p2.zip"),
                                   "--study", str(self.study),
                                   "--offload-stages", "optimize,export"])
        self.assertEqual(code, 2)
        self.assertIn("runs locally", err.getvalue())


# ---------------------------------------------------------------- toolchain
class TestToolchain(unittest.TestCase):
    def test_toolchain_metadata(self):
        from OptiFEM.core import result_signature
        sys.modules.pop("OptiFEM.worker", None)
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "t239_worker", ROOT / "Mod" / "OptiFEM" / "worker.py")
        worker = importlib.util.module_from_spec(spec)
        try:
            spec.loader.exec_module(worker)
        except Exception as exc:  # pragma: no cover - FreeCAD-only import chain
            self.skipTest("worker not importable here: %s" % exc)
        tool = worker.collect_toolchain({"freecad": "1.1.4", "gmsh": "4.13.1",
                                         "ccx": "2.21", "python": "3.11"},
                                        environ={"OPTIFEM_RUNNER_IMAGE": "optifem-runner:0.1.0"})
        self.assertEqual(tool["runtime"], "container")
        self.assertEqual(tool["image"], "optifem-runner:0.1.0")
        self.assertEqual(worker.collect_toolchain({}, environ={"SNAP_NAME": "freecad"})
                         ["runtime"], "snap")
        self.assertEqual(result_signature.toolchain_text(tool),
                         "FreeCAD 1.1.4, gmsh 4.13.1, ccx 2.21 (container)")
        self.assertNotIn("toolchain", result_signature.COMPONENTS)


if __name__ == "__main__":
    unittest.main(verbosity=2)


class TestSafeStreams(unittest.TestCase):
    """A print of '×' to an ASCII stdout never crashes run_study, optifem_job
    or the worker (operator parity run, 2026-11-17)."""

    def test_ascii_stream_does_not_crash(self):
        from OptiFEM.cli import run_study
        modules = [run_study, optifem_job]
        for module in modules:
            raw = io.BytesIO()
            stream = io.TextIOWrapper(raw, encoding="ascii")
            module.safe_streams([stream])
            stream.write("threads: 2 per worker × 3\n")
            stream.flush()
            self.assertIn(b"2 per worker ? 3", raw.getvalue(), module)
        # objects without reconfigure (StringIO, FreeCAD consoles) are left alone
        run_study.safe_streams([io.StringIO()])

    def test_worker_and_dockerfile(self):
        text = (ROOT / "Mod" / "OptiFEM" / "worker.py").read_text(encoding="utf-8")
        self.assertIn("def safe_streams", text)
        self.assertIn("    safe_streams()\n", text)
        docker = (ROOT / "tools" / "offload" / "Dockerfile").read_text()
        self.assertIn("PYTHONIOENCODING=utf-8", docker)
        self.assertIn("LANG=C.UTF-8", docker)
