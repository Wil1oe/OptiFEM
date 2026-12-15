"""T-229 (G-110): export and report read only the current optimization's stores.

The operator's chain (2026-11-14) optimized fine, then export died with
'ExportError: missing result for run 20261111-004718-b53a:1': _export_rows
walked every study.db under the workdir, history/<token>/ archives and old
pilot-*/ folders included. These tests build hermetic run folders (the
operator's real structure from tests/fixtures/operator_run_test/layout.json,
and a small synthetic one) and check the scope, the missing-result handling,
the legacy layout and the report. Nothing here launches FreeCAD or a solver.
"""

import contextlib
import csv
import io
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.cli import run_study  # noqa: E402
from OptiFEM.core import report, study_db  # noqa: E402
from tests import operator_layout as layout  # noqa: E402

STUDY = {"parameters": [{"id": "Bamboo_OD", "unit": "mm", "min": 45, "max": 90},
                        {"id": "Bamboo_Wall_Thickness", "unit": "mm", "min": 5,
                         "max": 15}],
         "optimization": {"limits": {"max_displacement_mm": 3.75,
                                     "max_stress_mpa": 22.5}}}


def quiet(function, *args, **kwargs):
    err = io.StringIO()
    with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
        value = function(*args, **kwargs)
    return value, err.getvalue()


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t229-scope-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)

    def export_csv(self, workdir):
        (csv_path, records, schema), log = quiet(
            run_study._export_csv, STUDY, workdir, workdir / "export")
        with open(csv_path, newline="", encoding="utf-8") as handle:
            rows = list(csv.DictReader(handle))
        return rows, records, schema, log

    def files(self, workdir):
        return sorted(str(p.relative_to(workdir)) for p in workdir.rglob("*")
                      if p.name.endswith(("-wal", "-shm")))


class TestOperatorRunTest(Case):
    """The real failing layout: legacy optimization.json (no 'stores')."""

    def setUp(self):
        super().setUp()
        self.workdir, self.optimization = layout.build_operator(self.tmp)

    def test_capture_is_the_real_failing_shape_and_path_free(self):
        data = layout.load_layout()
        text = layout.LAYOUT.read_text(encoding="utf-8")
        self.assertNotIn("/home/", text)
        paths = [store["path"] for store in data["stores"]]
        self.assertIn("history/20261111-004718-b53a", paths)
        history = next(s for s in data["stores"]
                       if s["path"] == "history/20261111-004718-b53a")
        self.assertEqual({row["status"] for row in history["rows"]}, {"done"})
        self.assertEqual(len(history["rows"]), 8)
        # The rows point at {workdir}/variants/..., which no longer exists:
        # that is the 'missing result for run 20261111-004718-b53a:1'.
        self.assertTrue(history["rows"][0]["result_path"].startswith("{workdir}/variants/"))
        self.assertTrue(history["rows"][0]["param_hash"].startswith("77348e86"))
        self.assertNotIn("stores", data["optimization"])
        self.assertTrue(any(p.startswith("pilot-") for p in paths))

    def test_export_reads_only_doe_and_verify(self):
        rows, records, schema, log = self.export_csv(self.workdir)
        scope = schema["scope"]
        self.assertEqual(scope["source"], "derived")
        counts = {item["store"]: item["exported"] for item in scope["stores"]}
        self.assertEqual(counts, {"doe": 24, "verify": 1})
        self.assertEqual(len(rows), 25)
        self.assertEqual({row["batch"] for row in rows}, {"doe", "verify"})
        self.assertEqual(scope["missing_result"], 0)
        self.assertIn("history/20261111-004718-b53a", scope["excluded"])
        self.assertTrue(any(p.startswith("pilot-") for p in scope["excluded"]))
        self.assertIn("export: store doe: 24 row(s) exported", log)
        doe = next(item for item in scope["stores"] if item["store"] == "doe")
        self.assertEqual((doe["rows_in_store"], doe["other_mesh"]), (144, 120))
        verify = next(item for item in scope["stores"] if item["store"] == "verify")
        self.assertEqual((verify["rows_in_store"], verify["other_mesh"]), (3, 2))
        # Read-only: no -wal/-shm appears beside any store.
        self.assertEqual(self.files(self.workdir), [])

    def test_counts_match_the_optimization(self):
        rows, _records, _schema, _log = self.export_csv(self.workdir)
        fea = self.optimization["fea"]
        self.assertEqual(sum(1 for r in rows if r["batch"] == "doe"), fea["doe_runs"])
        self.assertEqual(sum(1 for r in rows if r["batch"] == "verify"),
                         fea["verify_runs"])
        self.assertEqual({r["status"] for r in rows}, {"done"})

    def test_chosen_resolves_to_the_verify_run(self):
        store, variant, row = quiet(run_study._variant_for, self.workdir,
                                    self.optimization["chosen"]["values"])[0]
        self.assertEqual(store, self.workdir / "verify")
        self.assertEqual(row["status"], "done")
        result = json.loads((variant / "run" / "result.json").read_text())
        self.assertEqual(result["mesh"]["elements"],
                         self.optimization["chosen"]["mesh"]["elements"])
        store, _variant, _row = quiet(run_study._variant_for, self.workdir,
                                      self.optimization["chosen"]["values"],
                                      prefer=("doe",))[0]
        self.assertEqual(store, self.workdir / "doe")

    def test_pilot_rows_are_never_found(self):
        pilot = layout.load_layout()["stores"]
        pilot_row = next(s for s in pilot if s["path"].startswith("pilot-"))["rows"][0]
        found = run_study._variant_for(self.workdir, pilot_row["parameters"])
        self.assertEqual(found, (None, None, None))


class TestRecordedScope(Case):
    def test_reads_only_recorded_rows(self):
        workdir, info = layout.build(self.tmp)
        rows, _records, schema, _log = self.export_csv(workdir)
        self.assertEqual(schema["scope"]["source"], "recorded")
        self.assertEqual(len(rows), 7)
        self.assertEqual(sum(1 for r in rows if r["batch"] == "doe"), 6)
        self.assertEqual(sum(1 for r in rows if r["batch"] == "verify"), 1)
        hashes = {r["param_hash"] for r in rows}
        for vals in info["old_values"] + info["stale_values"]:
            self.assertNotIn(study_db.canonical_hash(vals), hashes)
        doe = next(item for item in schema["scope"]["stores"] if item["store"] == "doe")
        self.assertEqual(doe["other_run"], 2)
        self.assertEqual(set(schema["scope"]["excluded"]),
                         {"history/20261111-004718-b53a",
                          "pilot-20261111-000000-aaaa"})

    def test_other_mesh_rows_in_a_recorded_store_are_excluded(self):
        workdir, info = layout.build(self.tmp)
        # A later run at another mesh rewrote one recorded row's job.json.
        digest = study_db.canonical_hash(info["doe_values"][0])
        layout.write_variant(workdir / "doe", digest, layout.OTHER_MESH)
        rows, _records, schema, _log = self.export_csv(workdir)
        self.assertNotIn(digest, {r["param_hash"] for r in rows})
        doe = next(item for item in schema["scope"]["stores"] if item["store"] == "doe")
        self.assertEqual(doe["other_mesh"], 1)
        self.assertEqual(doe["exported"], 5)

    def test_missing_result_of_a_non_chosen_row_is_exported_as_such(self):
        workdir, info = layout.build(self.tmp, missing=(0,))
        rows, _records, schema, log = self.export_csv(workdir)
        missing = [r for r in rows if r["status"] == "missing_result"]
        self.assertEqual(len(missing), 1)
        self.assertEqual(missing[0]["param_hash"],
                         study_db.canonical_hash(info["doe_values"][0]))
        self.assertIn("result file missing", missing[0]["reason"])
        self.assertEqual(missing[0]["feasible"], "False")
        self.assertEqual(missing[0]["max_stress_mpa"], "")
        self.assertEqual(schema["scope"]["missing_result"], 1)
        self.assertEqual(len(rows), 7)
        self.assertIn("(1 missing result)", log)

    def test_unparsable_result_is_missing_result(self):
        workdir, info = layout.build(self.tmp)
        digest = study_db.canonical_hash(info["doe_values"][4])
        layout.write_variant(workdir / "doe", digest, layout.MESH, "{not json")
        rows, _records, _schema, _log = self.export_csv(workdir)
        row = next(r for r in rows if r["param_hash"] == digest)
        self.assertEqual(row["status"], "missing_result")
        self.assertIn("unparsable", row["reason"])

    def test_missing_result_of_the_chosen_design_fails_clearly(self):
        workdir, info = layout.build(self.tmp, missing=(2,))
        with self.assertRaises(run_study.ExportError) as ctx:
            quiet(run_study._export_rows, STUDY, workdir)
        text = str(ctx.exception)
        self.assertIn("chosen design", text)
        self.assertIn("doe:3", text)
        self.assertIn("store doe", text)
        self.assertIn(str(workdir / "doe" / "variants"), text)

    def test_missing_verify_result_the_selection_uses_fails(self):
        workdir, _info = layout.build(self.tmp, missing=("verify",))
        with self.assertRaises(run_study.ExportError) as ctx:
            quiet(run_study._export_rows, STUDY, workdir)
        self.assertIn("verify:1", str(ctx.exception))
        self.assertIn("store verify", str(ctx.exception))

    def test_history_store_alone_never_aborts(self):
        workdir, _info = layout.build(self.tmp)
        # Even a corrupt archive is not touched.
        (workdir / "history" / "20261111-004718-b53a" / "study.db").write_bytes(b"junk")
        rows, _records, _schema, _log = self.export_csv(workdir)
        self.assertEqual(len(rows), 7)

    def test_unreadable_recorded_store_is_reported_not_fatal(self):
        workdir, _info = layout.build(self.tmp)
        optimization = json.loads((workdir / "optimization.json").read_text())
        optimization["stores"].append({"path": "infill1", "phase": "infill",
                                       "mesh": layout.MESH, "hashes": []})
        optimization["stores"].append({"path": "history/x", "hashes": []})
        (workdir / "optimization.json").write_text(json.dumps(optimization))
        rows, _records, schema, log = self.export_csv(workdir)
        self.assertEqual(len(rows), 7)
        stores = [item["store"] for item in schema["scope"]["stores"]]
        self.assertNotIn("history/x", stores)
        self.assertIn("ignoring recorded store 'history/x'", log)


class TestLegacyScope(Case):
    def test_derived_layout_uses_the_optimization_mesh(self):
        workdir, info = layout.build(self.tmp, recorded=False)
        rows, _records, schema, _log = self.export_csv(workdir)
        self.assertEqual(schema["scope"]["source"], "derived")
        self.assertEqual(len(rows), 7)
        doe = next(item for item in schema["scope"]["stores"] if item["store"] == "doe")
        self.assertEqual((doe["other_mesh"], doe["exported"]), (2, 6))

    def test_derived_layout_without_mesh_reads_the_whole_store(self):
        workdir, _info = layout.build(self.tmp, recorded=False)
        optimization = json.loads((workdir / "optimization.json").read_text())
        optimization.pop("mesh")
        optimization.pop("verify_mesh")
        (workdir / "optimization.json").write_text(json.dumps(optimization))
        rows, _records, _schema, _log = self.export_csv(workdir)
        self.assertEqual(len(rows), 9)  # 6 + 2 older doe rows + verify
        self.assertEqual(sum(1 for r in rows if r["status"] == "failed"), 1)

    def test_baseline_comes_from_this_optimizations_doe_rows(self):
        workdir, info = layout.build(self.tmp, recorded=False)
        scoped = run_study.export_scope(workdir)["rows"]
        doe = [e["row"] for e in scoped if e["phase"] == "doe"]
        selection = run_study._select_baseline(doe, info["chosen_hash"], None)
        self.assertIn(selection["hash"], {study_db.canonical_hash(v)
                                          for v in info["doe_values"]})


class TestOptimizeRecordsStores(Case):
    def test_register_and_write(self):
        workdir = self.tmp / "opt"
        workdir.mkdir()
        saved = dict(run_study._MEMORY)
        token = run_study._STAGE.get("token")
        self.addCleanup(run_study._MEMORY.clear)
        self.addCleanup(run_study._MEMORY.update, saved)
        run_study._MEMORY.update({"root": str(workdir.resolve()), "stores": {}})
        run_study._STAGE["token"] = "tok-1"
        self.addCleanup(run_study._STAGE.__setitem__, "token", token)
        run_study._register_store(workdir / "doe", {"size": 3, "order": 1}, ["a", "b"])
        run_study._register_store(workdir / "verify", {"size": 2.0}, ["a"])
        run_study._register_store(workdir / "verify" / "fallback",
                                  {"size": 3.0, "order": 1}, ["a"])
        run_study._register_store(self.tmp / "elsewhere", None, ["z"])
        run_study._write_optimization(workdir, {"status": "passed"}, "direct", "study")
        stores = json.loads((workdir / "optimization.json").read_text())["stores"]
        self.assertEqual([s["path"] for s in stores], ["doe", "verify", "verify/fallback"])
        self.assertEqual(stores[0], {"path": "doe", "phase": "doe", "token": "tok-1",
                                     "mesh": {"size": 3.0, "order": 1},
                                     "hashes": ["a", "b"], "count": 2})
        self.assertEqual(stores[1]["mesh"], {"size": 2.0, "order": 1})
        self.assertEqual(stores[2]["phase"], "verify")
        # Another workdir never inherits these stores.
        other = self.tmp / "other"
        other.mkdir()
        run_study._write_optimization(other, {"status": "passed"}, "direct", "study")
        self.assertNotIn("stores",
                         json.loads((other / "optimization.json").read_text()))


class TestReportScope(Case):
    def test_taxonomy_counts_missing_results(self):
        rows = [{"status": "done"}, {"status": "missing_result"},
                {"status": "failed", "failure_code": "M001"}]
        line = report.failure_taxonomy(rows)
        self.assertIn("1/3 attempts failed", line)
        self.assertIn("1 marked done without a readable result file", line)
        self.assertNotIn("missing result",
                         report.failure_taxonomy([{"status": "done"}]))

    def test_report_model_shows_the_exported_scope(self):
        workdir, info = layout.build(self.tmp, missing=(0,))
        rows, _records, schema, _log = self.export_csv(workdir)
        manifest = {"scope": schema["scope"]}
        line = report.scope_line(manifest)
        self.assertIn("doe 6", line)
        self.assertIn("verify 1", line)
        self.assertIn("Not read: ", line)
        self.assertIn("history/20261111-004718-b53a", line)
        data = {"study": {}, "manifest": manifest, "optimization": info["optimization"],
                "rows": rows, "schema": schema, "optimum": {},
                "vtu_manifest": {"entries": [], "order": [], "scalar_range": {
                    "displacement_magnitude": [0.0, 1.0],
                    "von_mises_stress": [0.0, 1.0]}}}
        model = report.build_report_model(data, {})
        counts = next(s for s in model["sections"]
                      if s["heading"] == "DOE and campaign counts")
        text = " ".join(counts["paragraphs"])
        self.assertIn("1 marked done without a readable result file", text)
        self.assertIn("history/20261111-004718-b53a", text)
        self.assertEqual(report.scope_line({}), "")


if __name__ == "__main__":
    unittest.main()
