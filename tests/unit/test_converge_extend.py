"""T-250 (G-139): converging again after an import works in place. The
converge seed and the import carry the measurement records; --converge ...
--resume (or a ratio/level change) against a folder that already holds
convergence results keeps the finished levels whose signature still
matches, archives convergence.json as convergence.<utc>.json and imports
the new levels without refusing; finished levels are never overwritten.
Hermetic: fake worker, fake meminfo."""

import json
import os
import sqlite3
import sys
import unittest
import zipfile
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from tests.envguard import fake_meminfo  # noqa: E402
from tests.unit import test_measured_basis as t245  # noqa: E402
from tests.unit import test_fresh_start_resume as t235  # noqa: E402


def mods():
    t245._mods()
    return t245


class ExtendCase(t245.OffloadConvergeCase):
    """Reuses the T-245 round trip (seeded package -> remote -> import)."""

    remote_run = t245.TestConvergeRoundTrip.remote_run

    def remote_run_resume(self, built):
        """remote_run() with --resume, as the remote stage args say, in its
        own remote job folder."""
        original = self.converge
        saved_tmp = self.tmp
        second = self.tmp / "second"
        second.mkdir()

        def converge(resume=False, plan=None):
            return original(resume=True, plan=plan)
        self.tmp = second
        try:
            with mock.patch.object(self, "converge", side_effect=converge):
                return self.remote_run(built)
        finally:
            self.tmp = saved_tmp

    def first_round(self):
        built = self.build()
        zip_path, _job_dir = self.remote_run(built)
        t245.offload.import_results(zip_path, study_path=self.study_path)
        self.assertTrue((self.workdir / "convergence.json").is_file())

    def build_resume(self, token="tokd", converge=None):
        settings = self.settings()
        settings["converge_resume"] = True
        if converge:
            settings["converge"] = converge
        return t245.offload.build_package(self.study_path, ["converge"], settings,
                                          out_dir=self.tmp / ("out-" + token),
                                          token=token, now=1.0e9 + 100,
                                          converge_source=self.workdir)


class TestSeedMeasurements(ExtendCase):
    def test_seed_back_fills_records_of_stores_without_them(self):
        mods()
        db = self.workdir / "doe" / "study.db"
        connection = sqlite3.connect(str(db))
        connection.execute("DROP TABLE IF EXISTS measurements")
        columns = {row[1] for row in connection.execute("PRAGMA table_info(runs)")}
        if "peak_rss_bytes" not in columns:
            connection.execute("ALTER TABLE runs ADD COLUMN peak_rss_bytes INTEGER")
        # a store written before T-245: measured rows, no records
        connection.execute("UPDATE runs SET peak_rss_bytes=314572800 WHERE status='done'")
        rows = connection.execute("SELECT COUNT(*) FROM runs WHERE peak_rss_bytes > 0"
                                  ).fetchone()[0]
        connection.commit()
        connection.close()
        self.assertGreater(rows, 0)
        for result in (self.workdir / "doe").glob("variants/*/run/result.json"):
            payload = json.loads(result.read_text())
            payload.setdefault("mesh", {}).update(elements=1234, mesh_size=8.0,
                                                  mesh_order=1)
            result.write_text(json.dumps(payload))
        before = t245.sha_tree(self.workdir)
        built = self.build()
        self.assertEqual(t245.sha_tree(self.workdir), before)  # source untouched
        self.assertGreater(built["job"]["seed"]["measurement_records"], 0)
        with zipfile.ZipFile(built["path"]) as archive:
            snapshot = self.tmp / "snap.db"
            snapshot.write_bytes(archive.read("seed/work/doe/study.db"))
        records = t245.study_db.read_measurements(snapshot)
        self.assertGreater(len(records), 0)
        self.assertEqual(t245.study_db.read_measurements(db), [])


class TestExtendInPlace(ExtendCase):
    def test_same_plan_without_resume_is_refused(self):
        mods()
        self.first_round()
        with self.assertRaises(t245.offload.OffloadError) as ctx:
            self.build(token="toke")
        self.assertIn("--resume", str(ctx.exception))

    def test_resume_package_carries_the_finished_levels(self):
        mods()
        self.first_round()
        before = t245.sha_tree(self.workdir)
        built = self.build_resume()
        self.assertEqual(t245.sha_tree(self.workdir), before)
        seed = built["job"]["seed"]
        self.assertTrue(seed["extends"]["resume"])
        self.assertEqual(len(seed["extends"]["levels"]), 3)
        self.assertGreaterEqual(seed["measurement_records"], 7)
        args = built["job"]["stages"][0]["args"]
        self.assertIn("--resume", args)
        with zipfile.ZipFile(built["path"]) as archive:
            names = archive.namelist()
            results = [name for name in names
                       if name.startswith("seed/work/convergence/")
                       and name.endswith("run/result.json")]
            self.assertEqual(len(results), 6)
            payload = json.loads(archive.read(results[0]))
            self.assertTrue(payload["pruned"])
            self.assertNotIn("seed/work/convergence.json", names)

    def test_plan_only_shows_the_levels_reused(self):
        mods()
        self.first_round()
        built = self.build_resume()
        package = self.tmp / "remote-plan" / "package"
        job = t245.offload.unpack_package(built["path"], package)
        with fake_meminfo(18.0, 20.0):
            plan = t245.offload.resource_plan(job, package / job["study_file"], cores=12,
                                              info=t245.advisor.meminfo())
        stage = plan["stages"][0]
        levels = stage["convergence_plan"]["levels"]
        self.assertEqual(stage["convergence_plan"]["reused_levels"],
                         [level["label"] for level in levels])
        for level in levels:
            self.assertIn("reused", level["decision"])
            self.assertEqual(level["time_s"], 0.0)
        self.assertIn("no solve", "\n".join(stage["lines"]))

    def test_round_trip_keeps_levels_and_archives_convergence_json(self):
        mods()
        self.first_round()
        old_text = (self.workdir / "convergence.json").read_text()
        levels_before = {path.name: t245.sha_tree(path)
                         for path in (self.workdir / "convergence").iterdir()}
        built = self.build_resume()
        zip_path, _job_dir = self.remote_run_resume(built)
        result = t245.offload.import_results(zip_path, study_path=self.study_path)
        self.assertEqual(result["mode"], "converge-into")
        archived = sorted(self.workdir.glob("convergence.*.json"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0].read_text(), old_text)
        self.assertTrue((self.workdir / "convergence.json").is_file())
        # finished levels never overwritten
        for name, digest in levels_before.items():
            self.assertEqual(t245.sha_tree(self.workdir / "convergence" / name), digest)
        actions = {item["level"]: item["action"] for item in result["levels"]}
        self.assertTrue(all(action.startswith("kept local") for action in actions.values()))

    def test_remote_resume_solves_nothing(self):
        mods()
        self.first_round()
        built = self.build_resume()
        job_dir = self.tmp / "data2"
        p = t245.optifem_job.paths(job_dir)
        job = t245.offload.unpack_package(built["path"], p["package"])
        work = p["work"]
        work.mkdir(parents=True)
        t235.quiet(t245.run_study.apply_converge_seed, "auto", work,
                   p["package"] / job["study_file"])
        saved = (self.study_path, self.workdir)
        self.study_path, self.workdir = p["package"] / job["study_file"], work
        try:
            with mock.patch.object(t245.t238, "write_level", t245.write_level_with_volume):
                out = self.converge(resume=True)
        finally:
            self.study_path, self.workdir = saved
        self.assertIsNone(out["stopped"], out["log"])
        self.assertEqual(out["launched"], [])


class TestLocalConvergeAgain(t245.t238.ConvergeCase):
    def test_converging_again_archives_and_keeps_levels(self):
        out = self.converge()
        self.assertIsNone(out["stopped"], out["log"])
        first = (self.workdir / "convergence.json").read_text()
        again = self.converge()          # no --resume: the folder holds results
        self.assertIsNone(again["stopped"], again["log"])
        self.assertEqual(again["launched"], [])
        self.assertIn("finished levels with the same signature are kept", again["log"])
        archived = sorted(self.workdir.glob("convergence.*.json"))
        self.assertEqual(len(archived), 1)
        self.assertEqual(archived[0].read_text(), first)


class TestMerge(unittest.TestCase):
    def test_more_finished_import_replaces_with_the_local_level_archived(self):
        import tempfile
        import shutil
        offload = mods().offload
        tmp = Path(tempfile.mkdtemp(prefix="t250-merge-"))
        try:
            def level(root, name, finished):
                for index in range(finished):
                    run = root / name / "variants" / ("v%d" % index) / "run"
                    run.mkdir(parents=True)
                    (run / "result.json").write_text(json.dumps({"status": "ok"}))
                (root / name).mkdir(parents=True, exist_ok=True)
            level(tmp / "in", "L3-5mm", 2)
            level(tmp / "in", "L4-4mm", 2)
            level(tmp / "local", "L3-5mm", 1)
            actions = offload.merge_convergence_levels(tmp / "in", tmp / "local", now=1.0e9)
            names = sorted(path.name for path in (tmp / "local").iterdir())
            self.assertEqual(names, ["L3-5mm", "L3-5mm.previous-20010909T014640Z",
                                     "L4-4mm"])
            self.assertEqual([item["level"] for item in actions], ["L3-5mm", "L4-4mm"])
        finally:
            shutil.rmtree(str(tmp), ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
