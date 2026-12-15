"""T-222 (F-02): mesh_apply keeps every other byte, rolls back, logs; mesh
staleness blocks Report and Apply optimum until a re-run with the new mesh."""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import apply_optimum, mesh_apply, mesh_settings, report_job  # noqa: E402

OPERATOR = ROOT / "tests" / "fixtures" / "operator_study" / "study.json"
BAMBOO = ROOT / "tests" / "fixtures" / "bamboo_joint" / "study.json"


def write_results(workdir, mesh, optimization=True, summary=False, doe_jobs=False):
    """A workdir whose results were computed with `mesh`."""
    workdir = Path(workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    if optimization:
        payload = {"schema": "optifem/optimization/v1", "status": "passed",
                   "chosen": {"values": {"a": 1.0}}}
        if mesh is not None and not doe_jobs:
            payload["mesh"] = dict(mesh)
        (workdir / "optimization.json").write_text(json.dumps(payload))
    if summary:
        (workdir / "summary.json").write_text(json.dumps({"mesh": dict(mesh)}))
    if doe_jobs:
        for index in range(3):
            variant = workdir / "doe" / "variants" / ("v%d" % index)
            (variant / "run").mkdir(parents=True, exist_ok=True)
            (variant / "job.json").write_text(json.dumps({"mesh": dict(mesh)}))
            (variant / "run" / "result.json").write_text(json.dumps({"status": "ok"}))
    return workdir


class Base(unittest.TestCase):
    source = OPERATOR

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t222-apply-"))
        self.study_path = self.tmp / "study.json"
        shutil.copy2(self.source, self.study_path)
        self.original = self.study_path.read_bytes()
        self.appdata = self.tmp / "appdata"
        self.backups = self.tmp / "backups"
        mesh_settings.clear_override()

    def tearDown(self):
        mesh_settings.clear_override()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def apply(self, mesh, **kwargs):
        options = dict(appdata=self.appdata, backup_directory=self.backups)
        options.update(kwargs)
        return mesh_apply.apply(self.study_path, mesh, **options)

    def load(self):
        return json.loads(self.study_path.read_text(encoding="utf-8"))


class TestOperatorStudyBytes(Base):
    def test_only_the_mesh_key_changes(self):
        before = json.loads(self.original)
        self.assertNotIn("mesh", before)
        self.assertIsNone(before["couplings"])
        result = self.apply({"size": 3.5, "order": 2})
        self.assertTrue(result["changed"])
        after_text = self.study_path.read_text(encoding="utf-8")
        after = json.loads(after_text)
        self.assertEqual(after["mesh"], {"size": 3.5, "order": 2})
        # Every other byte: the file minus the mesh member is the original.
        self.assertEqual(mesh_apply.without_mesh(after_text).encode("utf-8"),
                         self.original)
        self.assertIn('"couplings": null', after_text)
        self.assertIsNone(after["couplings"])
        fixed = [p for p in after["parameters"] if p.get("fixed")]
        self.assertEqual(fixed, [p for p in before["parameters"] if p.get("fixed")])
        self.assertEqual([p["id"] for p in fixed][:1], ["FuzzyTolerance"])
        keys = [key for key in after if key != "mesh"]
        self.assertEqual(keys, list(before))
        # The backup is the untouched original, tagged for this study.
        self.assertEqual(Path(result["backup"]).read_bytes(), self.original)
        info = apply_optimum.parse_backup_name(result["backup"])
        self.assertEqual(info["key"], apply_optimum.study_key(self.study_path))
        self.assertEqual(apply_optimum.backup_meta(result["backup"])["kind"], "mesh")
        log = mesh_apply.log_path(self.appdata)
        self.assertTrue(log.is_file())
        self.assertIn("mesh 8 mm, order 1 -> 3.5 mm, order 2",
                      log.read_text(encoding="utf-8"))

    def test_second_apply_replaces_value_in_place(self):
        self.apply({"size": 3.5, "order": 2})
        first = self.study_path.read_text(encoding="utf-8")
        self.apply({"size": 4.0, "order": 1})
        second = self.study_path.read_text(encoding="utf-8")
        self.assertEqual(mesh_apply.without_mesh(second), mesh_apply.without_mesh(first))
        self.assertEqual(self.load()["mesh"], {"size": 4.0, "order": 1})

    def test_same_value_is_a_noop(self):
        self.apply({"size": 3.5, "order": 2})
        text = self.study_path.read_bytes()
        result = self.apply({"size": 3.5, "order": 2})
        self.assertFalse(result["changed"])
        self.assertEqual(self.study_path.read_bytes(), text)

    def test_revert_to_default_removes_only_the_key(self):
        self.apply({"size": 3.5, "order": 2})
        result = mesh_apply.revert_to_default(self.study_path, appdata=self.appdata,
                                              backup_directory=self.backups)
        self.assertTrue(result["changed"])
        self.assertEqual(self.study_path.read_bytes(), self.original)
        self.assertNotIn("mesh", self.load())
        self.assertIn("revert to default", mesh_apply.log_path(self.appdata).read_text())
        again = mesh_apply.revert_to_default(self.study_path, appdata=self.appdata,
                                             backup_directory=self.backups)
        self.assertFalse(again["changed"])

    def test_invalid_values_are_refused(self):
        for mesh in ({"size": 0.4, "order": 1}, {"size": 51, "order": 1},
                     {"size": 4, "order": 3}, {"size": "x", "order": 1}):
            with self.assertRaises(mesh_apply.MeshApplyError):
                self.apply(mesh)
        self.assertEqual(self.study_path.read_bytes(), self.original)

    def test_unreadable_study_is_an_error_not_a_rebuild(self):
        self.study_path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(mesh_apply.MeshApplyError):
            self.apply({"size": 4.0, "order": 1})
        self.assertEqual(self.study_path.read_text(), "{not json")


class TestBambooFixtureBytes(Base):
    source = BAMBOO

    def test_existing_mesh_replaced_and_other_bytes_kept(self):
        self.assertEqual(json.loads(self.original)["mesh"], {"order": 1, "size": 8})
        self.apply({"size": 6.0, "order": 2})
        text = self.study_path.read_text(encoding="utf-8")
        self.assertEqual(json.loads(text)["mesh"], {"order": 2, "size": 6.0})
        self.assertEqual(mesh_apply.without_mesh(text),
                         mesh_apply.without_mesh(self.original.decode("utf-8")))
        before = json.loads(self.original)
        after = json.loads(text)
        before.pop("mesh")
        after.pop("mesh")
        self.assertEqual(after, before)
        self.assertEqual(list(after), list(before))

    def test_revert_drops_the_fixture_mesh(self):
        mesh_apply.revert_to_default(self.study_path, appdata=self.appdata,
                                     backup_directory=self.backups)
        text = self.study_path.read_text(encoding="utf-8")
        self.assertNotIn('"mesh"', text)
        self.assertEqual(text, mesh_apply.without_mesh(self.original.decode("utf-8")))


class TestAtomicity(Base):
    def test_failure_after_backup_leaves_study_byte_identical(self):
        calls = []

        def broken(path, text):
            calls.append(text)
            if len(calls) == 1:
                Path(path).write_text(text[: len(text) // 2], encoding="utf-8")
                raise OSError("disk full (injected)")
            apply_optimum._atomic_write(path, text)

        with mock.patch.object(mesh_apply, "_write_study", side_effect=broken):
            with self.assertRaises(mesh_apply.MeshApplyError) as caught:
                self.apply({"size": 4.0, "order": 2})
        self.assertIn("injected", str(caught.exception))
        self.assertEqual(self.study_path.read_bytes(), self.original)
        backups = apply_optimum.list_backups(self.backups,
                                             apply_optimum.study_key(self.study_path))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_bytes(), self.original)
        self.assertIn("rolled back", mesh_apply.log_path(self.appdata).read_text())

    def test_verify_mismatch_rolls_back(self):
        with mock.patch.object(mesh_apply, "_verify",
                               side_effect=mesh_apply.MeshApplyError("verify: injected")):
            with self.assertRaises(mesh_apply.MeshApplyError):
                self.apply({"size": 4.0, "order": 2})
        self.assertEqual(self.study_path.read_bytes(), self.original)

    def test_retention_keeps_apply_history_backups(self):
        for index in range(13):
            self.apply({"size": 1.0 + index * 0.5, "order": 1})
        backups = apply_optimum.list_backups(self.backups,
                                             apply_optimum.study_key(self.study_path))
        self.assertEqual(len(backups), apply_optimum.MAX_BACKUPS)


class TestStaleness(Base):
    def test_changed_signature_is_stale_and_needs_ack(self):
        workdir = write_results(self.tmp / "run", {"size": 8.0, "order": 1})
        plan = mesh_apply.plan(self.study_path, {"size": 4.0, "order": 2}, workdir)
        self.assertTrue(plan["needs_ack"])
        self.assertEqual(
            plan["message"],
            "Results were computed with mesh 8 mm, order 1; study now uses mesh "
            "4 mm, order 2 — re-run required")
        with self.assertRaises(mesh_apply.MeshApplyBlocked):
            self.apply({"size": 4.0, "order": 2}, workdir=workdir)
        self.assertEqual(self.study_path.read_bytes(), self.original)
        self.assertIn("not acknowledged", mesh_apply.log_path(self.appdata).read_text())
        result = self.apply({"size": 4.0, "order": 2}, workdir=workdir, acknowledge=True)
        self.assertTrue(result["changed"])
        stale = mesh_settings.staleness(self.load(), workdir)
        self.assertTrue(stale["stale"])

    def test_unchanged_signature_is_not_stale(self):
        workdir = write_results(self.tmp / "run", {"size": 8, "order": 1})
        stale = mesh_settings.staleness(self.load(), workdir)
        self.assertFalse(stale["stale"])
        plan = mesh_apply.plan(self.study_path, {"size": 8.0, "order": 1}, workdir)
        self.assertFalse(plan["needs_ack"])

    def test_legacy_results_inferred_from_doe_jobs(self):
        workdir = write_results(self.tmp / "run", {"size": 8, "order": 1},
                                doe_jobs=True)
        stale = mesh_settings.staleness(self.load(), workdir)
        self.assertFalse(stale["stale"])
        self.assertIn("inferred", stale["source"])
        study = dict(self.load(), mesh={"size": 3.0, "order": 2})
        self.assertTrue(mesh_settings.staleness(study, workdir)["stale"])

    def test_unknown_results_mesh_is_not_stale(self):
        workdir = write_results(self.tmp / "run", None)
        self.assertFalse(mesh_settings.staleness({"mesh": {"size": 2.0, "order": 2}},
                                                 workdir)["stale"])

    def test_new_run_clears_it(self):
        workdir = write_results(self.tmp / "run", {"size": 8.0, "order": 1})
        self.apply({"size": 4.0, "order": 2}, workdir=workdir, acknowledge=True)
        self.assertTrue(mesh_settings.staleness(self.load(), workdir)["stale"])
        write_results(workdir, {"size": 4.0, "order": 2})
        self.assertFalse(mesh_settings.staleness(self.load(), workdir)["stale"])

    def test_campaign_summary_is_checked_too(self):
        workdir = write_results(self.tmp / "run", {"size": 8.0, "order": 1},
                                optimization=False, summary=True)
        study = dict(self.load(), mesh={"size": 4.0, "order": 2})
        stale = mesh_settings.staleness(study, workdir)
        self.assertTrue(stale["stale"])
        self.assertEqual(stale["artifact"], "summary.json")
        write_results(workdir, {"size": 4.0, "order": 2}, optimization=False,
                      summary=True)
        self.assertFalse(mesh_settings.staleness(study, workdir)["stale"])

    def test_report_is_refused_on_stale_results(self):
        workdir = write_results(self.tmp / "run", {"size": 8.0, "order": 1})
        self.apply({"size": 4.0, "order": 2}, workdir=workdir, acknowledge=True)
        export = []
        with self.assertRaises(report_job.JobError) as caught:
            report_job.run_report(self.study_path, workdir, pdflatex="pdflatex",
                                  export_fn=lambda *a: export.append(a),
                                  ready_fn=lambda d: True,
                                  build_fn=lambda *a, **k: {})
        self.assertIn("Results were computed with mesh 8 mm, order 1", str(caught.exception))
        self.assertEqual(export, [])
        # The explicit override still reaches the builder.
        with self.assertRaises(report_job.JobError) as caught:
            report_job.run_report(self.study_path, workdir, pdflatex="pdflatex",
                                  ready_fn=lambda d: True,
                                  build_fn=lambda *a, **k: None,
                                  allow_stale_mesh=True)
        self.assertIn("no manifest", str(caught.exception))

    def test_report_is_not_refused_when_current(self):
        workdir = write_results(self.tmp / "run", {"size": 8.0, "order": 1})
        self.assertFalse(report_job.mesh_stale(self.study_path, workdir)["stale"])

    def test_apply_optimum_guard_uses_the_same_signature(self):
        workdir = write_results(self.tmp / "run", {"size": 8.0, "order": 1})
        optimization = json.loads((workdir / "optimization.json").read_text())
        reasons = apply_optimum.guard(self.study_path, self.load(), optimization, workdir)
        self.assertFalse([r for r in reasons if "mesh" in r])
        self.apply({"size": 4.0, "order": 2}, workdir=workdir, acknowledge=True)
        details = apply_optimum.guard_details(self.study_path, self.load(),
                                              optimization, workdir)
        mesh = [item for item in details if item["code"] == "mesh"]
        self.assertEqual(len(mesh), 1)
        self.assertTrue(mesh[0]["overridable"])
        self.assertIn("re-run required", mesh[0]["message"])
        self.assertIs(apply_optimum._mesh_signature, mesh_settings.signature)


if __name__ == "__main__":
    unittest.main(verbosity=2)
