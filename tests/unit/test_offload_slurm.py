"""T-254 (F-04 part 4): the Slurm package, hermetic (no FreeCAD, no solve,
no Slurm, no Apptainer, no Docker): package contents and rendered scripts,
resource maths, array index mapping, gather merge/missing logic, resume index
selection, the runtime shim's argv (apptainer and docker), the emulator's
scheduling, and the import of a Slurm result zip."""

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import mesh_advisor, offload, offload_slurm, study_db  # noqa: E402
from OptiFEM.cli import optifem_job  # noqa: E402
from tests.envguard import FakeMeminfoMixin  # noqa: E402
from tests.unit.test_offload import (SETTINGS, VALUES, FakeProcess,  # noqa: E402
                                     copy_study, fake_store)

GIB = 1024 ** 3
BASH = shutil.which("bash")
# Inside FreeCADCmd sys.executable is FreeCAD itself: the emulator needs python3.
PYTHON3 = shutil.which("python3")


class SlurmCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t254-"))

    def tearDown(self):
        shutil.rmtree(str(self.tmp), ignore_errors=True)

    def build(self, mode="array", settings=None, **kwargs):
        study = copy_study(self.tmp / "study")
        values = dict(SETTINGS, workers=3, threads_per_worker=1, samples=6)
        values.update(settings or {})
        built = offload_slurm.build_slurm_package(
            study, kwargs.pop("stages", ["pilot", "optimize"]), values,
            out=self.tmp / "out", mode=mode, token=kwargs.pop("token", "tok254"),
            now=1.0e9, full_chain=True, volumes=None, **kwargs)
        return study, built

    def unzip(self, built, name="kit"):
        kit = self.tmp / name
        with zipfile.ZipFile(built["path"]) as archive:
            archive.extractall(str(kit))
        for path in (kit / "slurm").iterdir():
            path.chmod(0o755)
        return kit


# ---------------------------------------------------------------- package
class TestPackage(SlurmCase):
    def test_array_package_layout_and_job_json(self):
        study, built = self.build("array", max_array=3, partition="short",
                                  account="aq1")
        path = Path(built["path"])
        self.assertEqual(path.name, "optifem-slurm-bamboo-joint-tok254.zip")
        self.assertTrue(Path(built["readme"]).is_file())
        self.assertEqual(Path(built["readme"]).name,
                         "optifem-slurm-bamboo-joint-tok254.README.md")
        with zipfile.ZipFile(str(path)) as archive:
            names = archive.namelist()
            job = json.loads(archive.read("job.json"))
            modes = {info.filename: (info.external_attr >> 16) & 0o777
                     for info in archive.infolist()}
            readme = archive.read("slurm/README.md").decode()
        for name in ("job.json", "README.txt", "study/study.json", "addon/MANIFEST.json",
                     "addon/Mod/OptiFEM/cli/optifem_job.py",
                     "addon/Mod/OptiFEM/core/offload_slurm.py",
                     "addon/Mod/OptiFEM/resources/slurm/common.sh",
                     "slurm/README.md", "slurm/env.sh", "slurm/common.sh",
                     "slurm/check_cluster.sh", "slurm/build_sif.sh",
                     "slurm/setup_toolchain.sh", "slurm/submit.sh", "slurm/pilot.sbatch",
                     "slurm/doe_array.sbatch", "slurm/gather.sbatch"):
            self.assertIn(name, names)
        self.assertNotIn("slurm/stage.sbatch", names)
        # neither the image nor the toolchain travels in the zip
        self.assertFalse([name for name in names if name.endswith((".tar.gz", ".sif"))])
        for name in ("slurm/submit.sh", "slurm/doe_array.sbatch", "slurm/check_cluster.sh"):
            self.assertEqual(modes[name], 0o755)
        self.assertEqual(modes["slurm/env.sh"], 0o644)
        self.assertEqual(job["runner"], "slurm (array)")
        self.assertEqual(job["package_name"], path.name)
        self.assertEqual(job["slurm"]["mode"], "array")
        self.assertEqual(job["resources"], {"workers": 3, "threads_per_worker": 1})
        self.assertEqual(set(job["slurm"]["requests"]), {"pilot", "task", "gather"})
        self.assertEqual(job["slurm"]["optimize"]["samples"], 6)
        self.assertEqual(readme, Path(built["readme"]).read_text())
        # the package is still a valid job package (the unchanged runner reads it)
        job2, _names = offload.read_package(path)
        self.assertEqual(job2["id"], job["id"])
        offload.unpack_package(path, self.tmp / "unpacked")

    def test_rendered_scripts_have_no_placeholder_and_parse(self):
        for mode in ("single", "array"):
            _study, built = self.build(mode, token="t" + mode)
            kit = self.unzip(built, "kit-" + mode)
            for path in sorted((kit / "slurm").iterdir()):
                text = path.read_text()
                self.assertFalse(re.findall(r"@[A-Z0-9_]+@", text), path)
                self.assertNotIn("/" + "home/", text, path)
                if path.suffix in (".sh", ".sbatch") and BASH:
                    check = subprocess.run([BASH, "-n", str(path)], capture_output=True,
                                           text=True)
                    self.assertEqual(check.returncode, 0, "%s: %s" % (path, check.stderr))

    def test_sbatch_headers_follow_the_plan(self):
        _study, built = self.build("array", max_array=3, partition="short")
        kit = self.unzip(built)
        roles = built["plan"]["roles"]
        task = (kit / "slurm" / "doe_array.sbatch").read_text()
        self.assertIn("#SBATCH --array=0-5%3", task)
        self.assertIn("#SBATCH --mem=%dM" % roles["task"]["mem_mb"], task)
        self.assertIn("#SBATCH --cpus-per-task=1", task)
        self.assertIn("#SBATCH --time=%s" % roles["task"]["time"], task)
        self.assertIn("#SBATCH --partition=short", task)
        self.assertNotIn("--account", task)
        gather = (kit / "slurm" / "gather.sbatch").read_text()
        self.assertIn("#SBATCH --cpus-per-task=3", gather)
        self.assertIn("optifem_job gather --workdir \"/data/$OPTIFEM_TOKEN\"", gather)
        self.assertIn('optifem_job array-task --index "${SLURM_ARRAY_TASK_ID:?not an '
                      'array task}"', task)
        pilot = (kit / "slurm" / "pilot.sbatch").read_text()
        self.assertIn("optifem_job array-prepare /job --workdir", pilot)
        # the #SBATCH block comes right after the shebang (sbatch stops at
        # the first command)
        for text in (task, gather, pilot):
            lines = text.splitlines()
            self.assertTrue(lines[1].startswith("#SBATCH"))

    def test_single_stage_script_runs_then_resumes(self):
        _study, built = self.build("single")
        kit = self.unzip(built)
        stage = (kit / "slurm" / "stage.sbatch").read_text()
        self.assertIn('optifem_job resume --workdir "/data/$OPTIFEM_TOKEN"', stage)
        self.assertIn('optifem_job run /job --workdir "/data/$OPTIFEM_TOKEN"', stage)
        self.assertIn("#SBATCH --cpus-per-task=3", stage)
        self.assertEqual(built["job"]["runner"], "slurm (single)")

    def test_readme_states_the_runtime_and_uses_the_scripts(self):
        _study, built = self.build("array")
        kit = self.unzip(built)
        readme = (kit / "slurm" / "README.md").read_text()
        self.assertIn("No CalculiX, gmsh or FreeCAD module is needed on the cluster",
                      readme)
        self.assertLess(readme.index("check_cluster.sh"), readme.index("build_sif.sh"))
        commands = [line.strip() for line in readme.splitlines()
                    if line.startswith("    ")]
        scripts = {path.name for path in (kit / "slurm").iterdir()}
        used = set()
        for command in commands:
            for match in re.findall(r"slurm/([A-Za-z_]+\.(?:sh|sbatch))", command):
                self.assertIn(match, scripts, command)
                used.add(match)
        self.assertTrue({"check_cluster.sh", "build_sif.sh", "setup_toolchain.sh",
                         "submit.sh"} <= used)
        self.assertIn("bash slurm/submit.sh --resume", readme)
        self.assertIn("srun --mem=1G --time=5 bash slurm/check_cluster.sh --in-job", readme)
        # the options the README passes exist in the scripts' option parsing
        submit = (kit / "slurm" / "submit.sh").read_text()
        self.assertIn("--resume) RESUME=1", submit)
        check = (kit / "slurm" / "check_cluster.sh").read_text()
        self.assertIn("--in-job) IN_JOB=1", check)
        build = (kit / "slurm" / "build_sif.sh").read_text()
        self.assertIn('build "$PART" "docker-archive://$TAR"', build)
        self.assertIn("apptainer build optifem-runner-0.2.1.sif "
                      "docker-archive://optifem-runner-0.2.1.tar.gz", readme)
        flat = " ".join(readme.split())
        self.assertIn("Not tested by OptiFEM", flat)
        self.assertIn("NOT tested: a real Slurm scheduler, a real `apptainer build` / "
                      "`apptainer exec`, and multi-node shared filesystems", flat)

    def test_env_sh_module_and_paths(self):
        _study, built = self.build("single")
        kit = self.unzip(built)
        env = (kit / "slurm" / "env.sh").read_text()
        self.assertIn('OPTIFEM_APPTAINER_MODULE="${OPTIFEM_APPTAINER_MODULE-apptainer}"', env)
        self.assertIn("apptainer/1.4.5", env)
        for name in ("OPTIFEM_SIF", "OPTIFEM_TOOLCHAIN", "OPTIFEM_WORK", "OPTIFEM_RUNTIME"):
            self.assertIn('%s="${%s:-' % (name, name), env)
        for script in ("stage.sbatch", "build_sif.sh", "setup_toolchain.sh"):
            self.assertIn("optifem_load_runtime", (kit / "slurm" / script).read_text())

    def test_refusals(self):
        with self.assertRaises(offload_slurm.SlurmError) as ctx:
            self.build("array", stages=["pilot"])
        self.assertIn("array mode needs the optimize stage", str(ctx.exception))
        with self.assertRaises(offload_slurm.SlurmError):
            self.build("cluster")
        with self.assertRaises(offload_slurm.SlurmError):
            self.build("single", time="soon")
        with self.assertRaises(offload_slurm.SlurmError):
            self.build("single", partition="a b")
        with self.assertRaises(offload.OffloadError):
            self.build("single", settings={"allow_memory_overcommit": True})

    def test_cli_writes_the_package(self):
        from OptiFEM.cli import run_study
        study = copy_study(self.tmp / "cli")
        out = self.tmp / "cli-out"
        code = run_study.main(["--study", str(study), "--optimize", "--optimize-samples",
                               "6", "--selection", "direct", "--offload", "slurm",
                               "--slurm-out", str(out), "--slurm-mode", "array",
                               "--slurm-max-array", "2", "--slurm-time", "01:00:00",
                               "--offload-stages", "pilot,optimize",
                               "--offload-workers", "2", "--offload-threads", "1"])
        self.assertEqual(code, 0)
        zips = list(out.glob("optifem-slurm-*.zip"))
        self.assertEqual(len(zips), 1)
        with zipfile.ZipFile(str(zips[0])) as archive:
            task = archive.read("slurm/doe_array.sbatch").decode()
        self.assertIn("#SBATCH --array=0-5%2", task)
        self.assertIn("#SBATCH --time=01:00:00", task)
        with self.assertRaises(SystemExit):
            run_study.main(["--study", str(study), "--offload", "slurm"])


# ---------------------------------------------------------------- resources
class TestResources(unittest.TestCase):
    def test_time_parse_and_format(self):
        self.assertEqual(offload_slurm.parse_time("30"), 1800)
        self.assertEqual(offload_slurm.parse_time("01:30"), 90)
        self.assertEqual(offload_slurm.parse_time("02:00:00"), 7200)
        self.assertEqual(offload_slurm.parse_time("1-02"), 93600)
        self.assertEqual(offload_slurm.parse_time("1-00:00:30"), 86430)
        for bad in ("", "x", "1:2:3:4", "0"):
            with self.assertRaises(offload_slurm.SlurmError):
                offload_slurm.parse_time(bad)
        self.assertEqual(offload_slurm.format_time(5400), "01:30:00")
        self.assertEqual(offload_slurm.format_time(90000), "1-01:00:00")

    def test_time_request_is_estimate_x_1_5_min_30_min(self):
        self.assertEqual(offload_slurm.request_time_s(60), 1800)
        self.assertEqual(offload_slurm.request_time_s(3600), 5400)
        self.assertEqual(offload_slurm.request_time_s(3601), 5460)

    def test_memory_request_covers_the_guard_reserve(self):
        for need in (0, 700 * 1024 ** 2, 2.3 * GIB, 6 * GIB, 30 * GIB):
            mem = offload_slurm.request_mem_mb(need)
            self.assertEqual(mem % offload_slurm.MEM_STEP_MB, 0)
            budget = offload_slurm.guard_budget_bytes(mem)
            self.assertGreaterEqual(budget, need, (need, mem))
            # and not much more than needed (one step of rounding)
            smaller = mem - offload_slurm.MEM_STEP_MB
            self.assertLess(offload_slurm.guard_budget_bytes(smaller), need + 0.2 * GIB)
        # reserve rule: max(2 GiB, 15 %)
        self.assertEqual(mesh_advisor.reserve_bytes(8 * GIB), 2 * GIB)

    def test_plan_requests_per_mode(self):
        study = copy_study(Path(tempfile.mkdtemp(prefix="t254-plan-")) / "s")
        try:
            job = offload.build_package(study, ["pilot", "optimize"],
                                        dict(SETTINGS, samples=12, workers=3,
                                             threads_per_worker=2),
                                        out_dir=study.parent / "o", token="p1",
                                        full_chain=True)["job"]
            per_run = {"pilot": 1.0 * GIB, "optimize DOE/infill": 1.0 * GIB,
                       "optimize verify": 3.0 * GIB}

            def fake_plan(job, study_path, cores, info, volumes=None, calib=None):
                return {"stages": [{"phase": name, "per_run_bytes": int(value),
                                    "size": 8.0 if "verify" not in name else 5.0,
                                    "line": name, "probe": False}
                                   for name, value in per_run.items()], "volume": None}

            with mock.patch.object(offload, "resource_plan", side_effect=fake_plan):
                single = offload_slurm.slurm_plan(job, study, "single", 3, 2)
                array = offload_slurm.slurm_plan(job, study, "array", 3, 2)
            stage = single["roles"]["stage"]
            self.assertEqual(stage["cpus"], 6)
            self.assertEqual(stage["need_bytes"], int(3 * GIB))       # max(3 x 1, 3)
            self.assertEqual(stage["mem_mb"], offload_slurm.request_mem_mb(3 * GIB))
            # no measured basis: the per-sample timeout (1800 s) per run
            self.assertEqual(stage["time_s"], offload_slurm.request_time_s(
                offload_slurm.JOB_OVERHEAD_S + 1800 * stage["runs"]))
            self.assertEqual(array["roles"]["task"]["cpus"], 2)
            self.assertEqual(array["roles"]["task"]["need_bytes"], int(GIB))
            self.assertEqual(array["roles"]["pilot"]["need_bytes"], int(GIB))
            self.assertEqual(array["roles"]["gather"]["cpus"], 6)
            self.assertEqual(array["roles"]["gather"]["need_bytes"], int(3 * GIB))
            self.assertEqual(array["optimize"]["verify_total"], 1)
            self.assertEqual(array["optimize"]["infill_rounds"], 0)
            # time: no measured basis -> the per-sample timeout (1800 s) per run
            self.assertEqual(array["roles"]["task"]["time_s"],
                             offload_slurm.request_time_s(offload_slurm.JOB_OVERHEAD_S
                                                          + 1800))
        finally:
            shutil.rmtree(str(study.parent.parent), ignore_errors=True)

    def test_default_resources(self):
        self.assertEqual(offload_slurm.default_resources({"samples": 12}), (4, 1))
        self.assertEqual(offload_slurm.default_resources({"samples": 2}), (2, 1))
        self.assertEqual(offload_slurm.default_resources(
            {"workers": "3", "threads_per_worker": 2}), (3, 2))


# ---------------------------------------------------------------- indices
class TestArrayIndices(unittest.TestCase):
    def test_spec_round_trip(self):
        self.assertEqual(offload_slurm.array_spec(range(12), 3), "0-11%3")
        self.assertEqual(offload_slurm.array_spec([7, 3, 4, 5, 9]), "3-5,7,9")
        self.assertEqual(offload_slurm.array_spec([2]), "2")
        for spec in ("0-11%3", "3-5,7,9", "1,3,5-7%2", "0-10:2"):
            indices, limit = offload_slurm.parse_array_spec(spec)
            again = offload_slurm.parse_array_spec(offload_slurm.array_spec(indices, limit))
            self.assertEqual(again, (indices, limit))
        self.assertEqual(offload_slurm.parse_array_spec("0-10:5"), ([0, 5, 10], None))
        with self.assertRaises(offload_slurm.SlurmError):
            offload_slurm.array_spec([])

    def test_doe_index_selects_the_same_rows_as_the_full_doe(self):
        from OptiFEM.cli import run_study
        from OptiFEM.core import doe as doe_mod
        tmp = Path(tempfile.mkdtemp(prefix="t254-doe-"))
        try:
            study = copy_study(tmp / "s")
            ran = []

            def fake_run_fea(study_, study_path, values_list, workdir, workers, **kw):
                ran.append([dict(item) for item in values_list])
                return [{"ok": True, "param_hash": study_db.canonical_hash(v)}
                        for v in values_list]

            with mock.patch.object(run_study, "_run_fea", side_effect=fake_run_fea), \
                    mock.patch.object(run_study, "_optimize_volumes", return_value=None), \
                    mock.patch.object(run_study.runner, "memory_guard",
                                      return_value=(1, {})):
                code = run_study.optimize_study(study, tmp / "w", seed=3, samples=6,
                                                workers=1, selection="direct",
                                                doe_indices=[4])
            self.assertEqual(code, 0)
            from OptiFEM.core import parameters
            space = parameters.build_space(run_study._study_load(study))
            norm = doe_mod.latin_hypercube(6, len(run_study._active_variables(space)), 3)
            expected = run_study._values_from_norm(space, norm[4])
            self.assertEqual(ran, [[expected]])
            record = json.loads((tmp / "w" / "doe-task.json").read_text())
            self.assertEqual(record["indices"], [4])
            self.assertEqual(record["hashes"], [study_db.canonical_hash(expected)])
            self.assertEqual(record["state"], "finished")
            with mock.patch.object(run_study, "_optimize_volumes", return_value=None):
                with self.assertRaises(SystemExit) as ctx:
                    run_study.optimize_study(study, tmp / "w2", seed=3, samples=6,
                                             workers=1, doe_indices=[6])
            self.assertIn("outside 0..5", str(ctx.exception))
        finally:
            shutil.rmtree(str(tmp), ignore_errors=True)

    def test_doe_index_cli_validation(self):
        from OptiFEM.cli import run_study
        for argv in (["--doe-index", "1"], ["--optimize", "--doe-index", "x"],
                     ["--optimize", "--doe-index", "-1"]):
            with self.assertRaises(SystemExit):
                run_study.main(["--study", "nowhere.json"] + argv)


# ---------------------------------------------------------------- tasks/gather
def make_task(job_dir, index, values, state="done", row_status="done", final=True,
              frd=True):
    folder = (offload_slurm.task_final(job_dir, index) if final
              else offload_slurm.task_partial(job_dir, index))
    work = folder / "work"
    fake_store(work / "doe", [values], done=None if row_status == "done" else [])
    if row_status == "failed":
        store = study_db.RunStore(work / "doe" / "study.db")
        row = store.rows()[0]
        store.finish(row["run_id"], "failed", "S001", None, 1.0)
        store.close()
    if not frd:
        for path in work.rglob("job.frd"):
            path.write_bytes(b"F" * 10)
    digest = study_db.canonical_hash(values)
    (work / "doe-task.json").write_text(json.dumps({"hashes": [digest], "values": [values],
                                                   "indices": [index]}))
    (folder / "task.json").write_text(json.dumps(
        {"index": index, "state": state, "param_hash": digest, "wall_s": 12.0,
         "slurm": {"job_id": str(2000 + index), "array_job_id": "1999",
                   "array_task_id": str(index), "node": "n%d" % (index % 2)}}))
    return folder


class TestGather(SlurmCase):
    def values(self, count):
        return [{"Bamboo_OD": 55.0 + index, "Bamboo_Wall_Thickness": 6.0 + index / 10.0}
                for index in range(count)]

    def test_scan_reports_missing_with_reasons_and_rejects_incomplete(self):
        job = self.tmp / "job"
        values = self.values(5)
        make_task(job, 0, values[0])
        make_task(job, 1, values[1], row_status="failed", state="failed-sample")
        make_task(job, 2, values[2], state="stopped", final=False)
        make_task(job, 3, values[3], frd=False)                 # truncated job.frd
        record = make_task(job, 4, values[4], state="running", final=False)
        scan = offload_slurm.scan_tasks(job, 6)
        self.assertEqual(scan["complete"], [0, 1])
        self.assertEqual(scan["missing"], [2, 3, 4, 5])
        self.assertIn("stopped", scan["reasons"][2])
        self.assertIn("job 2002", scan["reasons"][2])
        self.assertIn("rejected", scan["reasons"][3])
        self.assertIn("job.frd", scan["reasons"][3])
        self.assertTrue((job / "tasks" / "3.rejected-1").is_dir())
        self.assertFalse((job / "tasks" / "3").exists())
        self.assertIn("no final record", scan["reasons"][4])
        self.assertTrue(record.is_dir())
        self.assertIn("never started", scan["reasons"][5])

    def test_merge_in_index_order_with_paths_and_measurements(self):
        job = self.tmp / "job"
        values = self.values(4)
        for index in (2, 0, 3, 1):
            make_task(job, index, values[index])
        db = offload_slurm.task_final(job, 1) / "work" / "doe" / "study.db"
        connection = sqlite3.connect(str(db))
        study_db.record_measurement(connection, {"run_id": 1, "param_hash": "x",
                                                 "peak_rss_bytes": 123, "elements": 9})
        connection.close()
        work = self.tmp / "job" / "work"
        merged = offload_slurm.merge_tasks(job, [0, 1, 2, 3], work)
        self.assertEqual((merged["rows"], merged["done"], merged["failed"]), (4, 4, 0))
        rows = study_db.read_rows(work / "doe" / "study.db")
        self.assertEqual([row["run_id"] for row in rows], [1, 2, 3, 4])
        self.assertEqual([row["param_hash"] for row in rows],
                         [study_db.canonical_hash(item) for item in values])
        for row in rows:
            self.assertTrue(row["result_path"].startswith(str(work / "doe")), row)
            self.assertTrue(Path(row["result_path"]).is_file())
            self.assertEqual(row["signature"], "sig1")
        measures = study_db.read_measurements(work / "doe" / "study.db")
        self.assertEqual([(item["run_id"], item["peak_rss_bytes"]) for item in measures],
                         [(2, 123)])
        self.assertTrue(offload_slurm.doe_store_complete(
            work, [study_db.canonical_hash(item) for item in values]))
        # the task folders stay (the honest record)
        self.assertTrue(offload_slurm.task_final(job, 0).is_dir())
        with self.assertRaises(offload_slurm.SlurmError):
            offload_slurm.merge_tasks(job, [0], work)

    def prepared(self, samples=3):
        """A job folder after array-prepare (unpacked package + state)."""
        _study, built = self.build("array", settings={"samples": samples})
        job_dir = self.tmp / "data" / "tok254"
        p = optifem_job.paths(job_dir)
        job = offload.unpack_package(built["path"], p["package"])
        p["meta"].mkdir(parents=True, exist_ok=True)
        runner = optifem_job.Runner(job_dir, poll_s=0)
        state = runner.new_state(job, built["sha256"], built["bytes"])
        state["array"] = optifem_job.array_info(job)
        state["stages"][0]["state"] = "done"
        state["state"] = "array"
        optifem_job.save_state(p["meta"], state)
        (p["meta"] / optifem_job.ARRAY_READY).write_text("x")
        return job_dir, p, built

    def test_gather_reports_missing_then_merges_and_finishes(self):
        job_dir, p, _built = self.prepared(3)
        values = self.values(3)
        make_task(job_dir, 0, values[0])
        make_task(job_dir, 2, values[2])
        make_task(job_dir, 1, values[1], state="stopped", final=False)
        args = type("A", (), {"workdir": str(job_dir), "full": False})()
        env = {"SLURM_JOB_ID": "3001", "SLURMD_NODENAME": "gnode", "OPTIFEM_SLURM_MODE":
               "array"}
        with mock.patch.dict(os.environ, env):
            code = optifem_job.cmd_gather(args)
        self.assertEqual(code, 4)
        state = optifem_job.read_state(p["meta"])
        self.assertEqual(state["state"], "incomplete")
        self.assertEqual(state["array"]["missing"], [1])
        gather = json.loads((p["meta"] / "gather.json").read_text())
        self.assertEqual(gather["missing"], [1])
        self.assertIn("missing indices 1", (p["meta"] / "run.log").read_text())
        self.assertFalse((p["work"] / "doe").exists())
        # the re-run task completes; a second gather merges and runs optimize
        shutil.rmtree(str(offload_slurm.task_partial(job_dir, 1)))
        make_task(job_dir, 1, values[1])
        launched = []

        def run_plan(self_, state, resume=False, stop_before=None):
            launched.append([item.get("state") for item in state["stages"]])
            return 0

        with mock.patch.dict(os.environ, env), \
                mock.patch.object(optifem_job.Runner, "run_plan", run_plan):
            code = optifem_job.cmd_gather(args)
        self.assertEqual(code, 0)
        self.assertEqual(launched, [["done", "merged"]])
        rows = study_db.read_rows(p["work"] / "doe" / "study.db")
        self.assertEqual(len(rows), 3)
        state = optifem_job.read_state(p["meta"])
        self.assertEqual(state["runner"], "slurm (array)")
        self.assertEqual(state["array"]["merged"]["rows"], 3)
        self.assertEqual([item["state"] for item in state["slurm"]["tasks"]],
                         ["done", "done", "done"])
        self.assertEqual(state["slurm"]["nodes"], ["gnode", "n0", "n1"])
        self.assertEqual(state["slurm"]["jobs"][-1]["role"], "gather")

    def test_array_task_runs_its_row_and_renames_atomically(self):
        job_dir, p, _built = self.prepared(3)
        values = self.values(3)
        commands = []

        def launch(self_, command, run_dir):
            commands.append(command)
            work = Path(command[command.index("--workdir") + 1])
            fake_store(work / "doe", [values[2]])
            (work / "doe-task.json").write_text(json.dumps(
                {"hashes": [study_db.canonical_hash(values[2])]}))
            return FakeProcess()

        args = type("A", (), {"workdir": str(job_dir), "index": 2})()
        env = {"SLURM_JOB_ID": "4002", "SLURM_ARRAY_JOB_ID": "4000",
               "SLURM_ARRAY_TASK_ID": "2", "SLURMD_NODENAME": "n7"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(optifem_job.Runner, "_launch", launch), \
                mock.patch.object(optifem_job.hardware, "usable_cores", return_value=1):
            self.assertEqual(optifem_job.cmd_array_task(args), 0)
        command = commands[0]
        self.assertEqual(command[command.index("--doe-index") + 1], "2")
        self.assertEqual(command[command.index("--optimize-workers") + 1], "1")
        self.assertEqual(command[command.index("--threads-per-worker") + 1], "1")
        self.assertIn("--force", command)
        self.assertNotIn("--allow-memory-overcommit", command)
        final = offload_slurm.task_final(job_dir, 2)
        self.assertTrue(final.is_dir())
        self.assertFalse(offload_slurm.task_partial(job_dir, 2).exists())
        record = json.loads((final / "task.json").read_text())
        self.assertEqual(record["state"], "done")
        self.assertEqual(record["slurm"]["array_task_id"], "2")
        self.assertEqual(record["slurm"]["node"], "n7")
        with mock.patch.object(optifem_job.Runner, "_launch", launch):
            self.assertEqual(optifem_job.cmd_array_task(args), 0)   # already complete
        self.assertEqual(len(commands), 1)

    def test_array_task_refused_by_the_guard_keeps_a_record(self):
        job_dir, p, _built = self.prepared(2)

        def launch(self_, command, run_dir):
            work = Path(command[command.index("--workdir") + 1])
            (work / "campaign").mkdir(parents=True, exist_ok=True)
            (work / "campaign" / "exit.json").write_text(json.dumps(
                {"state": "refused", "reason": "optimize: cannot start: mesh 7.5 mm "
                 "needs ~767 MB per run; 0 B available after reserve"}))
            return FakeProcess(code=1)

        args = type("A", (), {"workdir": str(job_dir), "index": 0})()
        err = []
        with mock.patch.dict(os.environ, {"SLURM_JOB_ID": "5", "SLURM_MEM_PER_NODE":
                                          "1500"}), \
                mock.patch.object(optifem_job.Runner, "_launch", launch), \
                mock.patch.object(sys, "stderr") as stderr:
            stderr.write.side_effect = err.append
            self.assertEqual(optifem_job.cmd_array_task(args), 2)
        text = "".join(err)
        self.assertIn("array task 0 refused by the memory guard", text)
        self.assertIn("--mem=1500M", text)
        record = json.loads((offload_slurm.task_partial(job_dir, 0) / "task.json")
                            .read_text())
        self.assertEqual(record["state"], "refused")
        self.assertFalse(offload_slurm.task_final(job_dir, 0).exists())
        # the next attempt keeps this one aside
        with mock.patch.object(optifem_job.Runner, "_launch", launch), \
                mock.patch.object(sys, "stderr"):
            optifem_job.cmd_array_task(args)
        self.assertTrue((job_dir / "tasks" / "0.attempt-1" / "task.json").is_file())

    def test_array_task_sigterm_is_a_stop(self):
        job_dir, p, _built = self.prepared(2)
        stops = []

        def launch(self_, command, run_dir):
            def poll(process):
                self_.signalled = True
            return FakeProcess(polls=5, on_poll=poll)

        def stop(self_, process):
            stops.append(process)
            process.ended = True
            process.code = -15

        args = type("A", (), {"workdir": str(job_dir), "index": 1})()
        with mock.patch.object(optifem_job.Runner, "_launch", launch), \
                mock.patch.object(optifem_job.Runner, "_stop_stage", stop):
            self.assertEqual(optifem_job.cmd_array_task(args), 3)
        self.assertEqual(len(stops), 1)
        record = json.loads((offload_slurm.task_partial(job_dir, 1) / "task.json")
                            .read_text())
        self.assertEqual(record["state"], "stopped")
        self.assertIn("SIGTERM", record["reason"])

    def test_array_task_needs_the_pilot(self):
        job_dir, p, _built = self.prepared(2)
        (p["meta"] / optifem_job.ARRAY_READY).unlink()
        args = type("A", (), {"workdir": str(job_dir), "index": 0})()
        with mock.patch.object(sys, "stderr"):
            self.assertEqual(optifem_job.cmd_array_task(args), 2)
            args.index = 7
            (p["meta"] / optifem_job.ARRAY_READY).write_text("x")
            self.assertEqual(optifem_job.cmd_array_task(args), 2)


# ---------------------------------------------------------------- shell scripts
@unittest.skipUnless(BASH, "bash not available")
class TestScripts(SlurmCase):
    def env(self, kit, **extra):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("OPTIFEM_", "SLURM_"))}
        env.update({"OPTIFEM_HOME": str(self.tmp / "home"),
                    "OPTIFEM_WORK": str(self.tmp / "work"), "PATH": os.environ["PATH"]})
        env.update(extra)
        return env

    def dry(self, kit, script, *args, **extra):
        return subprocess.run([BASH, str(kit / "slurm" / script)] + list(args),
                              capture_output=True, text=True, cwd=str(self.tmp),
                              env=self.env(kit, **extra))

    def shim(self, kit, *args, **extra):
        code = ('. "%s/slurm/common.sh"; optifem_job %s' %
                (kit, " ".join("'%s'" % item for item in args)))
        out = subprocess.run([BASH, "-c", code], capture_output=True, text=True,
                             env=self.env(kit, OPTIFEM_DRY_RUN="1", **extra))
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout.splitlines()

    def test_runtime_shim_apptainer(self):
        _study, built = self.build("array")
        kit = self.unzip(built)
        argv = self.shim(kit, "array-task", "--index", "3", "--workdir", "/data/tok254",
                         SLURM_JOB_ID="77", SLURM_ARRAY_TASK_ID="3",
                         SLURM_MEM_PER_NODE="3584")
        work, home = str(self.tmp / "work"), str(self.tmp / "home")
        self.assertEqual(argv[:9], ["apptainer", "exec", "--containall",
                                    "--bind", work + ":/data", "--bind",
                                    home + "/toolchain/fc1.1.4-gmsh4.13.1-ccx2.21-r1:"
                                    + offload.TOOLCHAIN_MOUNT + ":ro",
                                    "--bind", str(kit) + ":/job:ro"])
        self.assertIn("OPTIFEM_JOB_PY=/job/addon/Mod/OptiFEM/cli/optifem_job.py", argv)
        self.assertIn("SLURM_ARRAY_TASK_ID=3", argv)
        self.assertIn("OPTIFEM_SLURM_MODE=array", argv)
        tail = argv[argv.index(home + "/optifem-runner-0.2.1.sif"):]
        self.assertEqual(tail, [home + "/optifem-runner-0.2.1.sif", "optifem-job",
                                "array-task", "--index", "3", "--workdir", "/data/tok254"])
        # only options that Apptainer 1.2 has
        for option in [item for item in argv if item.startswith("--")
                       and item not in ("--index", "--workdir")]:
            self.assertIn(option, ("--containall", "--bind", "--env"))

    def test_runtime_shim_docker_for_testing(self):
        _study, built = self.build("single")
        kit = self.unzip(built)
        argv = self.shim(kit, "run", "/job", "--workdir", "/data/tok254",
                         OPTIFEM_RUNTIME="docker", OPTIFEM_DOCKER_PREFIX="optifem-t254-",
                         SLURM_JOB_ID="88", SLURM_MEM_PER_NODE="5376",
                         SLURM_CPUS_PER_TASK="3")
        self.assertEqual(argv[:6], ["docker", "run", "--rm", "--name", "optifem-t254-88",
                                    "--user"])
        for pair in (("--memory", "5376m"), ("--memory-swap", "5376m"), ("--cpus", "3")):
            self.assertEqual(argv[argv.index(pair[0]) + 1], pair[1])
        self.assertIn("OPTIFEM_JOB_PY=/job/addon/Mod/OptiFEM/cli/optifem_job.py", argv)
        self.assertEqual(argv[-5:], ["optifem-runner:0.2.1", "run", "/job", "--workdir",
                                     "/data/tok254"])
        bad = subprocess.run([BASH, "-c", '. "%s/slurm/common.sh"; optifem_job run' % kit],
                             capture_output=True, text=True,
                             env=self.env(kit, OPTIFEM_RUNTIME="podman"))
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("OPTIFEM_RUNTIME=podman", bad.stderr)

    def test_module_load_when_apptainer_is_missing(self):
        _study, built = self.build("single")
        kit = self.unzip(built)
        fake = self.tmp / "fakebin"
        fake.mkdir()
        code = ('module() { echo "module $*" >> "%s/module.log"; '
                'printf "#!/bin/sh\\necho apptainer version 1.3.5\\n" > "%s/apptainer"; '
                'chmod +x "%s/apptainer"; }; '
                '. "%s/slurm/common.sh"; optifem_load_runtime; echo rc=$? '
                'loaded=$OPTIFEM_APPTAINER_LOADED' % (self.tmp, fake, fake, kit))
        out = subprocess.run([BASH, "-c", code], capture_output=True, text=True,
                             env=self.env(kit, PATH="%s:%s" % (fake, "/usr/bin:/bin")))
        self.assertIn("rc=0 loaded=apptainer", out.stdout)
        self.assertEqual((self.tmp / "module.log").read_text(), "module load apptainer\n")
        failing = ('module() { return 1; }; . "%s/slurm/common.sh"; optifem_load_runtime; '
                   'echo rc=$?' % kit)
        out = subprocess.run([BASH, "-c", failing], capture_output=True, text=True,
                             env=self.env(kit, PATH="/usr/bin:/bin",
                                          OPTIFEM_APPTAINER_MODULE="apptainer/1.4.5"))
        self.assertIn("rc=1", out.stdout)
        self.assertEqual(len(out.stderr.strip().splitlines()), 1)
        self.assertIn("module load apptainer/1.4.5 failed", out.stderr)

    def submit(self, kit, *args):
        out = self.dry(kit, "submit.sh", "--dry-run", *args)
        self.assertEqual(out.returncode, 0, out.stderr)
        return out.stdout, out.stderr

    def test_submit_array_dependencies(self):
        _study, built = self.build("array", max_array=3)
        kit = self.unzip(built)
        stdout, commands = self.submit(kit)
        lines = commands.strip().splitlines()
        self.assertEqual(len(lines), 3)
        self.assertTrue(lines[0].endswith("slurm/pilot.sbatch"))
        self.assertIn("--dependency=afterok:DRY-pilot --kill-on-invalid-dep=yes "
                      "--array=0-5%3", lines[1])
        self.assertIn("--dependency=afterany:DRY-array --kill-on-invalid-dep=yes", lines[2])
        self.assertTrue(lines[2].endswith("slurm/gather.sbatch"))
        for line in lines:
            self.assertIn("--parsable", line)
            self.assertIn("--output=%s/tok254/slurm/%%x-%%j.out" % (self.tmp / "work"),
                          line)
        self.assertIn("pilot job DRY-pilot", stdout)

    def test_submit_resume_selects_only_missing_indices(self):
        _study, built = self.build("array", max_array=3)
        kit = self.unzip(built)
        job_dir = self.tmp / "work" / "tok254"
        (job_dir / "offload").mkdir(parents=True)
        (job_dir / "offload" / "state.json").write_text("{}")
        (job_dir / "offload" / "array-ready").write_text("x")
        for index in (0, 1, 3, 5):
            (job_dir / "tasks" / str(index)).mkdir(parents=True)
            (job_dir / "tasks" / str(index) / "task.json").write_text("{}")
        (job_dir / "tasks" / "2.partial").mkdir()
        (job_dir / "tasks" / "2.partial" / "task.json").write_text("{}")
        out = self.dry(kit, "submit.sh", "--dry-run")
        self.assertNotEqual(out.returncode, 0)
        self.assertIn("use slurm/submit.sh --resume", out.stderr)
        stdout, commands = self.submit(kit, "--resume")
        lines = commands.strip().splitlines()
        self.assertEqual(len(lines), 2)                    # no pilot again
        self.assertIn("--array=2,4%3", lines[0])
        self.assertNotIn("--dependency", lines[0])
        self.assertIn("--dependency=afterany:DRY-array", lines[1])
        self.assertIn("pilot already done", stdout)
        self.assertIn("2 of 6 samples", stdout)
        for index in (2, 4):
            (job_dir / "tasks" / str(index)).mkdir(parents=True)
            (job_dir / "tasks" / str(index) / "task.json").write_text("{}")
        stdout, commands = self.submit(kit, "--resume")
        self.assertEqual(len(commands.strip().splitlines()), 1)
        self.assertIn("only the gather runs", stdout)
        (job_dir / "offload" / "completed").write_text("x")
        stdout, commands = self.submit(kit, "--resume")
        self.assertEqual(commands.strip(), "")
        self.assertIn("already complete", stdout)

    def test_submit_single_and_resume(self):
        _study, built = self.build("single")
        kit = self.unzip(built)
        _stdout, commands = self.submit(kit)
        self.assertTrue(commands.strip().endswith("slurm/stage.sbatch"))
        (self.tmp / "work" / "tok254" / "offload").mkdir(parents=True)
        (self.tmp / "work" / "tok254" / "offload" / "state.json").write_text("{}")
        self.assertNotEqual(self.dry(kit, "submit.sh", "--dry-run").returncode, 0)
        stdout, commands = self.submit(kit, "--resume")
        self.assertIn("stage job DRY-stage (resume)", stdout)

    def test_check_cluster_reports_pass_fail(self):
        _study, built = self.build("array")
        kit = self.unzip(built)
        fake = self.tmp / "fakebin"
        fake.mkdir()
        for name in ("sbatch", "squeue", "scancel"):
            (fake / name).write_text("#!/bin/sh\nexit 0\n")
            (fake / name).chmod(0o755)
        out = subprocess.run([BASH, str(kit / "slurm" / "check_cluster.sh")],
                             capture_output=True, text=True,
                             env=self.env(kit, PATH="%s:/usr/bin:/bin" % fake,
                                          OPTIFEM_APPTAINER_MODULE=""))
        text = out.stdout
        self.assertIn("no CalculiX, gmsh or FreeCAD module", text)
        self.assertRegex(text, r"FAIL  apptainer ")
        self.assertRegex(text, r"PASS  sbatch ")
        self.assertRegex(text, r"(PASS|FAIL)  architecture ")
        # free space: PASS where df works (the snap sandbox may hide it)
        self.assertRegex(text, r"(PASS|FAIL)  work folder ")
        self.assertIn("--in-job", text)
        self.assertNotEqual(out.returncode, 0)
        job = subprocess.run([BASH, str(kit / "slurm" / "check_cluster.sh"), "--in-job"],
                             capture_output=True, text=True,
                             env=self.env(kit, SLURM_JOB_ID="9", SLURM_MEM_PER_NODE="1024"))
        self.assertRegex(job.stdout, r"(PASS|FAIL)  cgroup memory limit")


# ---------------------------------------------------------------- result zip/import
class TestSlurmResultZip(SlurmCase):
    def test_manifest_records_runner_jobs_and_nodes_and_imports(self):
        study, built = self.build("array", settings={"samples": 3})
        job_dir = self.tmp / "data" / "tok254"
        p = optifem_job.paths(job_dir)
        job = offload.unpack_package(built["path"], p["package"])
        p["meta"].mkdir(parents=True, exist_ok=True)

        def launcher(command, run_dir):
            work = job_dir / "work"
            if "--optimize" in command:
                fake_store(work / "verify", [VALUES[2]])
                chosen = {"values": VALUES[2], "mass_kg": 0.05}
                (work / "optimization.json").write_text(json.dumps(
                    {"status": "passed", "chosen": chosen, "pareto": [chosen]}))
            return FakeProcess()

        runner = optifem_job.Runner(job_dir, launcher=launcher, poll_s=0)
        state = runner.new_state(job, built["sha256"], built["bytes"])
        fake_store(job_dir / "work" / "doe", VALUES[:3])
        state["stages"][0]["state"] = "done"
        state["stages"][1]["state"] = "merged"
        state["array"] = {"samples": 3}
        with mock.patch.dict(os.environ, {"SLURM_JOB_ID": "9001", "SLURMD_NODENAME": "c12",
                                          "OPTIFEM_SLURM_MODE": "array"}):
            optifem_job.note_slurm(state, "gather")
        state["slurm"]["tasks"] = [{"index": 0, "slurm": {"node": "c3", "job_id": "9"}}]
        with mock.patch.object(optifem_job.hardware, "usable_cores", return_value=4):
            code = runner.run_plan(state, resume=True)
        self.assertEqual(code, 0)
        self.assertTrue((p["meta"] / "completed").is_file())
        zip_path = job_dir / "optifem-results-tok254.zip"
        manifest, _job = offload.read_results(zip_path)
        self.assertEqual(manifest["runner"], "slurm (array)")
        self.assertEqual(manifest["slurm"]["jobs"][0]["job_id"], "9001")
        self.assertEqual(manifest["slurm"]["jobs"][0]["node"], "c12")
        self.assertEqual(manifest["status"], "completed")
        result = offload.import_results(zip_path)
        dest = Path(result["dest"])
        self.assertEqual(dest.name, "run-offload-tok254")
        self.assertEqual(len(study_db.read_rows(dest / "doe" / "study.db")), 3)

    def test_docker_runner_manifest_default(self):
        state = {"job": {"id": "j", "token": "t"}, "stages": [], "state": "completed"}
        (self.tmp / "work").mkdir()
        result = offload.write_results(self.tmp, state)
        self.assertEqual(result["manifest"]["runner"], "docker")
        self.assertNotIn("slurm", result["manifest"])

    def test_package_folder_is_a_package(self):
        _study, built = self.build("single")
        kit = self.unzip(built)
        job, files = offload.read_package_dir(kit)
        self.assertFalse([name for name in files if name.startswith("slurm/")])
        dest = self.tmp / "unpacked"
        offload.unpack_package_dir(kit, dest)
        self.assertTrue((dest / "addon" / "Mod" / "OptiFEM" / "cli" / "optifem-run").is_file())
        self.assertFalse((dest / "slurm").exists())
        (kit / "addon" / "Mod" / "OptiFEM" / "worker.py").write_text("changed")
        with self.assertRaises(offload.OffloadError) as ctx:
            offload.unpack_package_dir(kit, self.tmp / "unpacked2")
        self.assertIn("addon file changed", str(ctx.exception))

    def test_run_accepts_the_package_folder_and_a_slurm_subfolder(self):
        _study, built = self.build("single")
        kit = self.unzip(built)
        job_dir = self.tmp / "data" / "tok254"
        (job_dir / "slurm").mkdir(parents=True)
        (job_dir / "slurm" / "submit.log").write_text("x")
        started = []

        def run_plan(self_, state, resume=False, stop_before=None):
            started.append(state)
            return 0

        args = type("A", (), {"workdir": str(job_dir), "package": str(kit),
                              "full": False})()
        with mock.patch.object(optifem_job.Runner, "run_plan", run_plan), \
                mock.patch.object(optifem_job, "plan_payload", side_effect=RuntimeError), \
                mock.patch.dict(os.environ, {"SLURM_JOB_ID": "12", "SLURMD_NODENAME": "n1",
                                             "OPTIFEM_SLURM_MODE": "single"}):
            self.assertEqual(optifem_job.cmd_run(args), 0)
        state = started[0]
        self.assertEqual(state["runner"], "slurm (single)")
        self.assertEqual(state["slurm"]["jobs"][0]["role"], "stage")
        self.assertEqual(state["package_sha256"],
                         offload.sha256_file(kit / "job.json"))


# ---------------------------------------------------------------- emulator
EMULATOR = ROOT / "tools" / "offload" / "slurm_emulator.py"


@unittest.skipUnless(BASH and PYTHON3, "bash or python3 not available")
class TestEmulator(SlurmCase):
    def run_cmd(self, *args, env):
        return subprocess.run([PYTHON3, str(EMULATOR)] + list(args),
                              capture_output=True, text=True, env=env, cwd=str(self.tmp))

    def test_array_concurrency_dependency_cancel_and_timeout(self):
        state = self.tmp / "state"
        env = dict(os.environ, SLURM_EMU_DIR=str(state))
        script = self.tmp / "a.sh"
        script.write_text("#!/bin/bash\n#SBATCH --time=1\n#SBATCH --mem=100M\n"
                          "echo task $SLURM_ARRAY_TASK_ID mem $SLURM_MEM_PER_NODE\n"
                          "trap 'exit 7' TERM\nsleep ${SLEEP:-1} & wait\n")
        serve = subprocess.Popen([PYTHON3, str(EMULATOR), "serve", "--state",
                                  str(state), "--cpus", "8", "--mem-mb", "1000",
                                  "--kill-wait", "1"], env=env, cwd=str(self.tmp),
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            submitted = self.run_cmd("sbatch", "--parsable", "--array=0-3%2", str(script),
                                     env=dict(env, SLEEP="2"))
            array = submitted.stdout.strip()
            self.assertTrue(array.isdigit(), submitted.stderr)
            gather = self.run_cmd("sbatch", "--parsable", "--dependency=afterany:" + array,
                                  "--kill-on-invalid-dep=yes", str(script),
                                  env=env).stdout.strip()
            never = self.run_cmd("sbatch", "--parsable", "--mem=2000M",
                                 "--dependency=afterok:" + array,
                                 "--kill-on-invalid-dep=yes", str(script),
                                 env=env).stdout.strip()
            time.sleep(1.0)
            self.run_cmd("scancel", array + "_1", env=env)
            self.run_cmd("scontrol", "update", "JobId=%s_2" % array, "TimeLimit=0:01",
                         env=env)
            deadline = time.time() + 30
            while time.time() < deadline:
                jobs = {path.stem: json.loads(path.read_text())
                        for path in (state / "jobs").glob("*.json")}
                if all(job["state"] in ("COMPLETED", "FAILED", "CANCELLED", "TIMEOUT")
                       for job in jobs.values()) and len(jobs) == 3:
                    break
                time.sleep(0.3)
            jobs = {path.stem: json.loads(path.read_text())
                    for path in (state / "jobs").glob("*.json")}
            tasks = jobs[array]["tasks"]
            self.assertEqual(tasks["0"]["state"], "COMPLETED")
            self.assertEqual(tasks["1"]["state"], "CANCELLED")
            self.assertEqual(tasks["2"]["state"], "TIMEOUT")
            self.assertEqual(tasks["3"]["state"], "COMPLETED")
            self.assertEqual(jobs[gather]["state"], "COMPLETED")
            self.assertEqual(jobs[never]["state"], "CANCELLED")
            self.assertEqual(jobs[never]["reason"] if "reason" in jobs[never] else
                             "DependencyNeverSatisfied", "DependencyNeverSatisfied")
            # never more than 2 array tasks at once
            starts = sorted((task["start"], task.get("end")) for task in tasks.values())
            for start, _end in starts:
                running = sum(1 for other, end in starts
                              if other <= start and (end is None or end > start))
                self.assertLessEqual(running, 2)
            log = (state / "emulator.log").read_text()
            self.assertIn("SIGTERM (scancel)", log)
            self.assertIn("SIGTERM (time limit", log)
            self.assertNotIn("docker kill", log)        # no docker prefix: never called
        finally:
            serve.terminate()
            serve.wait(10)


# ---------------------------------------------------------------- GUI (offscreen)
def _qt_available():
    for name in ("PySide6", "PySide2"):
        try:
            __import__(name)
            return True
        except Exception:
            continue
    return False


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestSlurmGui(FakeMeminfoMixin, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        super().setUp()
        from OptiFEM.core import mesh_settings
        mesh_settings.clear_override()
        self.tmp = Path(tempfile.mkdtemp(prefix="t254-gui-"))
        self.study = copy_study(self.tmp / "study")
        self.env = mock.patch.dict(os.environ, {
            "OPTIFEM_SETTINGS_FILE": str(self.tmp / "settings.json")})
        self.env.start()
        self.widgets = []

    def tearDown(self):
        for widget in self.widgets:
            widget.timer.stop()
            widget.watch_timer.stop()
            widget._settings_timer.stop()
            widget.widget.deleteLater()
        self.env.stop()
        shutil.rmtree(str(self.tmp), ignore_errors=True)
        super().tearDown()

    def build(self):
        from OptiFEM.gui import run_widget
        widget = run_widget.Run.create(
            None, self.study, self.study.parent / "run",
            status_fn=lambda workdir, runner=None: None,
            launcher=lambda *args, **kw: (4243, ["stub"]),
            mesh_confirm=lambda plan, advice: (True, False),
            mesh_bbox=lambda study, path: None,
            panel_refresh=lambda *args, **kw: [], cores=12)
        self.widgets.append(widget)
        return widget

    def test_slurm_item_builds_the_zip_and_shows_the_readme(self):
        from OptiFEM.core import settings as optifem_settings
        widget = self.build()
        combo = widget.offload_target_combo
        labels = [combo.itemText(index) for index in range(combo.count())]
        self.assertEqual(labels, ["Local", "SSH host", "Slurm package" + chr(0x2026)])
        chosen = []
        widget.slurm_folder = lambda default: chosen.append(default) or str(
            self.tmp / "slurm-out")
        widget.set_offload_open(True)
        combo.setCurrentIndex(combo.findData("slurm"))
        # a one-shot action: the target goes back to Local, never saved as slurm
        self.assertEqual(widget.offload_target(), "local")
        self.assertEqual(optifem_settings.load()["offload_target"], "local")
        self.assertEqual(chosen, [self.study.parent])
        zips = list((self.tmp / "slurm-out").glob("optifem-slurm-*.zip"))
        self.assertEqual(len(zips), 1)
        readme = zips[0].with_name(zips[0].stem + ".README.md")
        self.assertTrue(readme.is_file())
        text = widget.offload_label.text()
        self.assertIn("Slurm package saved: %s" % zips[0].name, text)
        self.assertIn(str(readme), text)
        self.assertEqual(len(text.splitlines()), 1)
        self.assertEqual(widget.last_package["job"]["runner"], "slurm (single)")
        # from SSH host it returns to SSH host
        widget.offload_host_edit.setText("h")
        widget.offload_dir_edit.setText("/big/x")
        widget.set_offload_target("ssh")
        widget.slurm_folder = lambda default: None
        combo.setCurrentIndex(combo.findData("slurm"))
        self.assertEqual(widget.offload_target(), "ssh")
        self.assertEqual(widget.offload_label.text(), "Slurm package not saved")


if __name__ == "__main__":
    unittest.main(verbosity=2)
