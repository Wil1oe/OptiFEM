"""T-222 (F-02): mesh advisor formulas, defaults single source, verify mesh."""

import json
import sqlite3
import sys
import tempfile
import shutil
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import mesh_advisor as advisor  # noqa: E402
from OptiFEM.core import mesh_settings  # noqa: E402
from OptiFEM.core import study_db  # noqa: E402


class Box:
    def __init__(self, low, high):
        self.XMin, self.YMin, self.ZMin = low
        self.XMax, self.YMax, self.ZMax = high


class Shape:
    def __init__(self, low, high, volume=1000.0):
        self.BoundBox = Box(low, high)
        self.Volume = volume


class Obj:
    def __init__(self, name, low, high, volume=1000.0):
        self.Name = name
        self.Shape = Shape(low, high, volume)


class Doc:
    def __init__(self, objects):
        self.objects = {obj.Name: obj for obj in objects}

    def getObject(self, name):
        return self.objects.get(name)


def calib(**overrides):
    base = {"k": 6.0, "size": 8.0, "order": 1, "elements": 4000.0,
            "nodes": 1400.0, "wall_time_s": 4.0, "volume_mm3": 300000.0,
            "rows": 3, "source": "synthetic"}
    base.update(overrides)
    return base


class TestRecommendedSize(unittest.TestCase):
    def test_order_divisors(self):
        self.assertEqual(advisor.recommended_size(200.0, 1)["size"], 4.0)
        self.assertEqual(advisor.recommended_size(200.0, 2)["size"], 5.0)
        basis = advisor.recommended_size(200.0, 2)["basis"]
        self.assertEqual(basis["diag_mm"], 200.0)
        self.assertEqual(basis["divisor"], 40.0)
        self.assertEqual(advisor.recommended_size(200.0, 1)["basis"]["divisor"], 50.0)

    def test_clamp_edges(self):
        self.assertEqual(advisor.recommended_size(10.0, 1)["size"], 1.0)   # 0.2 -> 1
        self.assertEqual(advisor.recommended_size(50.0, 1)["size"], 1.0)   # exactly 1
        self.assertEqual(advisor.recommended_size(5000.0, 1)["size"], 20.0)  # 100 -> 20
        self.assertEqual(advisor.recommended_size(1000.0, 1)["size"], 20.0)  # exactly 20
        self.assertEqual(advisor.recommended_size(800.0, 2)["size"], 20.0)

    def test_rounding_to_half_mm(self):
        self.assertEqual(advisor.recommended_size(162.0, 1)["size"], 3.0)   # 3.24
        self.assertEqual(advisor.recommended_size(170.0, 1)["size"], 3.5)   # 3.4
        self.assertEqual(advisor.recommended_size(190.0, 1)["size"], 4.0)   # 3.8
        for diag in (73.0, 151.3, 333.3, 911.0):
            size = advisor.recommended_size(diag, 2)["size"]
            self.assertEqual(size * 2, int(size * 2))

    def test_wall_cap_is_below_half_the_wall_and_stated(self):
        result = advisor.recommended_size(400.0, 1, min_wall=5.0)  # 8 -> cap
        self.assertEqual(result["size"], 2.0)
        self.assertLess(result["size"], 5.0 / 2.0)
        self.assertIn("min wall", result["basis"]["text"])
        self.assertEqual(result["basis"]["wall_cap_mm"], 2.0)
        free = advisor.recommended_size(100.0, 1, min_wall=30.0)
        self.assertEqual(free["size"], 2.0)
        self.assertNotIn("wall_cap_mm", free["basis"])

    def test_no_diagonal(self):
        result = advisor.recommended_size(None, 1)
        self.assertIsNone(result["size"])
        self.assertIn("note", result["basis"])


class TestBoundingBox(unittest.TestCase):
    def test_only_study_parts_count(self):
        doc = Doc([Obj("Body", (0, 0, 0), (30, 40, 0)),
                   Obj("Helper", (0, 0, 0), (1000, 1000, 1000))])
        self.assertAlmostEqual(advisor.bbox_diag_mm(doc, ["Body"]), 50.0)
        info = advisor.document_bbox(doc, {"parts": [{"name": "Body"}]})
        self.assertEqual(info["parts"], ["Body"])
        self.assertAlmostEqual(info["diag_mm"], 50.0)

    def test_union_of_parts(self):
        doc = Doc([Obj("A", (0, 0, 0), (10, 10, 10)), Obj("B", (10, 0, 0), (20, 5, 5))])
        info = advisor.bbox_info(doc, ["A", "B"])
        self.assertEqual(info["extents_mm"], [20.0, 10.0, 10.0])
        self.assertEqual(info["min_extent_mm"], 5.0)
        self.assertIsNone(advisor.bbox_info(doc, ["missing"]))


class TestEstimate(unittest.TestCase):
    def test_no_calibration_says_run_a_pilot(self):
        est = advisor.estimate(4.0, 1, None)
        self.assertFalse(est["available"])
        self.assertIn("run a pilot", est["text"])
        self.assertEqual(advisor.estimate_lines(est), ["Estimate: " + advisor.NO_BASIS])

    def test_elements_memory_time_campaign(self):
        c = calib()
        est = advisor.estimate(4.0, 1, c, samples=10, workers=2)
        elements = 6.0 * 300000.0 / 64.0
        self.assertEqual(est["elements"], int(round(elements)))
        # T-223/T-231: default 350 MB worker + 20 KB/element (16 measured x
        # 1.25) at order 1 (no measured peak).
        self.assertEqual(est["memory_bytes"],
                         int(round(350 * 1024 * 1024 + elements * 20 * 1024)))
        self.assertEqual(est["memory_label"], "default (no measurement yet)")
        per_run = 4.0 * elements / 4000.0
        self.assertAlmostEqual(est["time_per_run_s"], per_run)
        self.assertAlmostEqual(est["campaign_s"], 10 * per_run / 2)
        self.assertEqual(est["label"], "estimate")
        for key in ("basis", "elements_basis", "memory_basis", "time_basis",
                    "campaign_basis", "order_factor_basis"):
            self.assertTrue(est[key])

    def test_order_two_factor_only_from_order_one_calibration(self):
        c = calib()
        one = advisor.estimate(4.0, 1, c)
        two = advisor.estimate(4.0, 2, c)
        self.assertEqual(two["elements"], one["elements"])
        self.assertEqual(two["order_factor"], 8.0)
        self.assertAlmostEqual(two["time_per_run_s"], 8.0 * one["time_per_run_s"])
        # T-231: same tets, 115 vs 20 KB/element (92 and 16 measured x 1.25),
        # same 350 MB worker base.
        base = 350 * 1024 * 1024
        self.assertEqual(two["memory_bytes"] - base,
                         int(round(115.0 / 20.0 * (one["memory_bytes"] - base))))
        same = advisor.estimate(4.0, 2, calib(order=2))
        self.assertEqual(same["order_factor"], 1.0)
        down = advisor.estimate(4.0, 1, calib(order=2))
        self.assertAlmostEqual(down["order_factor"], 1.0 / 8.0)

    def test_calibration_from_synthetic_report(self):
        rows = [{"elements": 4000, "nodes": 1400, "order": 1, "size": 8.0,
                 "wall_time_s": 3.0, "volume_mm3": 512000.0},
                {"elements": 2000, "nodes": 700, "order": 1, "size": 8.0,
                 "wall_time_s": 5.0, "volume_mm3": 256000.0},
                {"elements": 99, "nodes": 50, "order": 2, "size": 2.0,
                 "wall_time_s": 1.0, "volume_mm3": 1.0},
                {"elements": 3000, "nodes": 1000, "order": 1, "size": 8.0,
                 "wall_time_s": 4.0, "volume_mm3": 384000.0}]
        c = advisor.calibration_from_rows(rows)
        self.assertEqual(c["rows"], 3)
        self.assertAlmostEqual(c["k"], 4.0)  # every row: e*512/V = 4
        self.assertEqual((c["size"], c["order"]), (8.0, 1))
        self.assertEqual(c["wall_time_s"], 4.0)
        self.assertIsNone(advisor.calibration_from_rows([{"elements": 0}]))


class TestCalibrationFromWorkdir(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t222-calib-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add_row(self, store, values, elements, wall, size=8, order=1, volume=500000.0):
        store.enqueue(values)
        row = store.get(study_db.canonical_hash(values))
        variant = self.tmp / "variants" / row["param_hash"][:16]
        (variant / "run").mkdir(parents=True)
        (variant / "job.json").write_text(json.dumps({"mesh": {"size": size, "order": order}}))
        result = variant / "run" / "result.json"
        result.write_text(json.dumps({
            "status": "ok", "mesh": {"elements": elements, "nodes": elements // 3,
                                     "mesh_order": order},
            "results": {"mass_cad_volumes_mm3": {"A": volume / 2, "B": volume / 2}}}))
        # result_path names a place that no longer exists (copied workdir).
        store.finish(row["run_id"], "done", result_path="/nonexistent/result.json",
                     wall_time=wall)

    def test_rows_results_and_jobs(self):
        store = study_db.RunStore(self.tmp / "study.db")
        self.add_row(store, {"a": 1.0}, 4000, 3.0)
        self.add_row(store, {"a": 2.0}, 4000, 5.0)
        store.close()
        c = advisor.calibration(self.tmp)
        self.assertEqual(c["rows"], 2)
        self.assertAlmostEqual(c["k"], 4000 * 512 / 500000.0)
        self.assertEqual(c["wall_time_s"], 4.0)
        self.assertEqual(c["volume_source"], "result mass_cad_volumes_mm3")

    def test_empty_workdir_has_no_basis(self):
        self.assertIsNone(advisor.calibration(self.tmp))
        self.assertIsNone(advisor.calibration(None))


class TestAccuracyBand(unittest.TestCase):
    def test_monotonic_in_size_and_heuristic(self):
        for order in (1, 2):
            values = [advisor.accuracy_band(size, 10.0, order)["fraction"]
                      for size in (0.5, 1.0, 2.0, 4.0, 8.0)]
            self.assertEqual(values, sorted(values))
            self.assertLess(values[0], values[-1])
            band = advisor.accuracy_band(2.0, 10.0, order)
            self.assertEqual(band["label"], "heuristic")
            self.assertIn("heuristic", band["text"])
            self.assertIn(advisor.SINGULARITY_TEXT, band["text"])
            self.assertEqual(
                advisor.SINGULARITY_TEXT,
                "stress at contacts, fillets and singularities does not converge "
                "with refinement; treat peak stress there with care")

    def test_exponent_by_order(self):
        self.assertAlmostEqual(advisor.accuracy_band(5.0, 10.0, 1)["fraction"], 0.25)
        self.assertAlmostEqual(advisor.accuracy_band(5.0, 10.0, 2)["fraction"], 0.0625)
        self.assertEqual(advisor.accuracy_band(50.0, 1.0, 1)["fraction"], 1.0)
        self.assertIsNone(advisor.accuracy_band(5.0, None, 1)["fraction"])
        self.assertIn(advisor.SINGULARITY_TEXT, advisor.accuracy_band(5.0, None)["text"])

    def test_feature_rules(self):
        study = {"parameters": [{"id": "Tube_OD", "min": 20.0, "max": 30.0},
                                {"id": "Tube_Wall", "min": 2.0, "max": 4.0}]}
        self.assertEqual(advisor.feature_mm(study)[0], 16.0)
        study = {"parameters": [{"id": "Bamboo_Wall_Thickness", "min": 5.0, "max": 15.0}]}
        self.assertEqual(advisor.feature_mm(study)[0], 5.0)
        self.assertEqual(advisor.feature_mm({}, {"min_extent_mm": 7.0})[0], 7.0)
        self.assertEqual(advisor.feature_mm({}), (None, "unknown"))


class TestWarnings(unittest.TestCase):
    def keys(self, rows):
        return {row["key"] for row in rows}

    def test_size_limits(self):
        self.assertIn("size-small", self.keys(advisor.warnings(0.9, 1)))
        self.assertNotIn("size-small", self.keys(advisor.warnings(1.0, 1)))
        self.assertIn("size-large", self.keys(advisor.warnings(50.5, 1)))
        self.assertNotIn("size-large", self.keys(advisor.warnings(50.0, 1)))

    def test_wall_rule_matches_preflight(self):
        self.assertIn("mesh-wall", self.keys(advisor.warnings(2.5, 1, min_wall=5.0)))
        self.assertNotIn("mesh-wall", self.keys(advisor.warnings(2.49, 1, min_wall=5.0)))

    def test_memory_threshold(self):
        est = advisor.estimate(4.0, 1, calib())
        memory = est["memory_bytes"]
        # T-223: warn when projected memory > MemAvailable - reserve, with
        # reserve = max(2 GB, 15% of RAM) (2 GB for a 8 GB machine).
        reserve = 2 * 1024 ** 3
        total = 8 * 1024 ** 3
        over = advisor.warnings(4.0, 1, est, free_ram=memory + reserve - 1,
                                total_ram=total)
        under = advisor.warnings(4.0, 1, est, free_ram=memory + reserve + 1,
                                 total_ram=total)
        self.assertIn("memory", self.keys(over))
        self.assertNotIn("memory", self.keys(under))
        two = advisor.warnings(4.0, 1, est, free_ram=memory + reserve + 1, workers=2,
                               total_ram=total)
        self.assertIn("memory", self.keys(two))
        big = 64 * 1024 ** 3  # 15% of 64 GB = 9.6 GB reserve beats 2 GB
        self.assertIn("memory", self.keys(advisor.warnings(
            4.0, 1, est, free_ram=memory + reserve + 1, total_ram=big)))
        self.assertNotIn("memory", self.keys(advisor.warnings(4.0, 1, est, free_ram=None)))

    def test_campaign_threshold(self):
        # per run 4 s at 4000 elements -> choose samples so the campaign crosses 30 min
        est_over = advisor.estimate(8.0, 1, calib(k=4000 * 512 / 300000.0),
                                    samples=451, workers=1)
        est_under = advisor.estimate(8.0, 1, calib(k=4000 * 512 / 300000.0),
                                     samples=449, workers=1)
        self.assertGreater(est_over["campaign_s"], 1800)
        self.assertLess(est_under["campaign_s"], 1800)
        self.assertIn("campaign", self.keys(advisor.warnings(8.0, 1, est_over)))
        self.assertNotIn("campaign", self.keys(advisor.warnings(8.0, 1, est_under)))

    def test_order_two_three_times_current(self):
        c = calib()
        current = advisor.estimate(8.0, 1, c)
        slow = advisor.estimate(8.0, 2, c)  # 8x
        self.assertIn("order2-time", self.keys(advisor.warnings(8.0, 2, slow, current)))
        fast = advisor.estimate(16.0, 2, c)  # 8/8 = 1x
        self.assertNotIn("order2-time", self.keys(advisor.warnings(16.0, 2, fast, current)))
        self.assertNotIn("order2-time", self.keys(advisor.warnings(8.0, 1, slow, current)))

    def test_free_ram_is_graceful(self):
        self.assertIsNone(advisor.free_ram_bytes("/nonexistent/meminfo"))
        tmp = Path(tempfile.mkdtemp(prefix="t222-mem-"))
        try:
            (tmp / "meminfo").write_text("MemTotal: 100 kB\nMemAvailable: 64 kB\n")
            self.assertEqual(advisor.free_ram_bytes(tmp / "meminfo"), 64 * 1024)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestAdvice(unittest.TestCase):
    def test_shape_without_basis(self):
        payload = advisor.advice({}, bbox={"diag_mm": 150.0, "min_extent_mm": 10.0},
                                 free_ram=10 ** 12)
        for key in ("effective", "recommended", "basis", "estimate",
                    "accuracy_band", "warnings", "verify_mesh"):
            self.assertIn(key, payload)
        self.assertEqual(payload["effective"], mesh_settings.DEFAULT_MESH)
        self.assertEqual(payload["recommended"], 3.0)
        self.assertFalse(payload["estimate"]["available"])
        self.assertEqual(payload["verify_mesh"], {"size": 5.333, "order": 1})


if __name__ == "__main__":
    unittest.main(verbosity=2)
