"""T-253 (T-252 follow-up): measured export/report/setup/fetch weights.

The overall bar uses, per sample-less stage, the median of this study's last
5 measured times, else the median of this machine's last 10 measured times of
any study, else T-252's fixed defaults. Finished export/report stages and an
imported SSH offload record their wall times in the run record (run_ui.json)
and in the machine store. Hermetic: temp store file, fake launcher, no solver.
"""

import json
import os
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

from OptiFEM.core import stage_times  # noqa: E402
from OptiFEM.gui import overall  # noqa: E402
from tests.unit.test_chain_advance import ChainCase, _qt_available  # noqa: E402

HOST = "bench-host"


class StoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t253-times-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        self.store = self.tmp / "config" / "stage_times.json"
        env = mock.patch.dict(os.environ, {"OPTIFEM_STAGE_TIMES_FILE": str(self.store)})
        env.start()
        self.addCleanup(env.stop)
        self.study_a = self.tmp / "a" / "study.json"
        self.study_b = self.tmp / "b" / "study.json"
        self.clock = 1000.0

    def add(self, stage, seconds, study, host=HOST):
        self.clock += 10.0
        return stage_times.record(stage, seconds, study=study, host=host, now=self.clock)


class TestFallbackOrder(StoreCase):
    def test_defaults_without_any_measurement(self):
        self.assertFalse(self.store.exists())
        for stage, seconds in stage_times.DEFAULTS.items():
            self.assertEqual(stage_times.estimate(stage, self.study_a, host=HOST),
                             (seconds, "default"))
        # the defaults are T-252's fixed weights
        self.assertEqual(stage_times.DEFAULTS, overall.FIXED_S)

    def test_study_median_of_the_last_five(self):
        for seconds in (500, 400, 3, 5, 7, 9, 11):      # oldest first
            self.add("report", seconds, self.study_a)
        self.add("report", 1000, self.study_b)           # other study: ignored
        self.assertEqual(stage_times.estimate("report", self.study_a, host=HOST),
                         (7.0, "study median of 5"))

    def test_study_median_of_fewer_than_five(self):
        self.add("export", 4, self.study_a)
        self.add("export", 9, self.study_a)
        self.assertEqual(stage_times.estimate("export", self.study_a, host=HOST),
                         (6.5, "study median of 2"))

    def test_machine_median_of_the_last_ten_when_the_study_has_none(self):
        values = [900, 800, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10]   # 12, oldest first
        for index, seconds in enumerate(values):
            self.add("export", seconds, self.tmp / ("s%d" % index) / "study.json")
        self.add("export", 5000, self.study_b, host="other-machine")  # not this machine
        self.assertEqual(stage_times.estimate("export", self.study_a, host=HOST),
                         (5.5, "machine median of 10"))

    def test_order_is_study_then_machine_then_default_per_stage(self):
        self.add("report", 20, self.study_a)
        self.add("report", 90, self.study_b)
        self.add("export", 30, self.study_b)
        got = stage_times.estimates(self.study_a, host=HOST)
        self.assertEqual(got["report"], {"seconds": 20.0, "source": "study median of 1"})
        self.assertEqual(got["export"], {"seconds": 30.0, "source": "machine median of 1"})
        self.assertEqual(got["setup"], {"seconds": 180.0, "source": "default"})
        self.assertEqual(got["fetch"], {"seconds": 60.0, "source": "default"})

    def test_unusable_values_are_not_recorded(self):
        for bad in (None, "x", 0, -3, float("nan"), 10 ** 9):
            self.assertIsNone(stage_times.record("export", bad, study=self.study_a))
        self.assertIsNone(stage_times.record("optimize", 12, study=self.study_a))
        self.assertEqual(stage_times.load(), [])

    def test_broken_file_falls_back_to_defaults(self):
        self.store.parent.mkdir(parents=True)
        self.store.write_text("{not json")
        self.assertEqual(stage_times.estimate("report", self.study_a, host=HOST),
                         (180.0, "default"))
        self.assertIsNotNone(self.add("report", 12, self.study_a))
        self.assertEqual(stage_times.estimate("report", self.study_a, host=HOST),
                         (12.0, "study median of 1"))

    def test_store_is_capped_and_study_key_is_the_resolved_path(self):
        with mock.patch.object(stage_times, "KEEP", 5):
            for seconds in range(1, 9):
                self.add("export", seconds, self.study_a)
        rows = stage_times.load()
        self.assertEqual([row["seconds"] for row in rows], [4, 5, 6, 7, 8])
        self.assertEqual(rows[0]["study"], str(self.study_a.resolve()))
        data = json.loads(self.store.read_text())
        self.assertEqual(data["schema"], 1)


class TestOffloadTimes(unittest.TestCase):
    RECORD = {"created_utc": "2026-12-01T10:00:00Z", "started_utc": "2026-12-01T10:00:42Z",
              "finished_utc": "2026-12-01T10:20:00Z", "attempts": 1, "state": "imported",
              "events": [{"event": "launched", "utc": "2026-12-01T10:00:42Z"},
                         {"event": "fetched", "utc": "2026-12-01T10:20:05Z"},
                         {"event": "imported", "utc": "2026-12-01T10:20:17Z"}]}

    def test_setup_and_fetch_from_the_record(self):
        self.assertEqual(stage_times.offload_times(self.RECORD),
                         {"setup": 42.0, "fetch": 17.0})

    def test_a_resumed_job_has_no_comparable_setup(self):
        record = dict(self.RECORD, attempts=2)
        self.assertEqual(stage_times.offload_times(record), {"fetch": 17.0})
        record = dict(self.RECORD, events=self.RECORD["events"]
                      + [{"event": "resumed", "utc": "2026-12-01T10:05:00Z"}])
        self.assertNotIn("setup", stage_times.offload_times(record))

    def test_missing_timestamps(self):
        self.assertEqual(stage_times.offload_times({}), {})
        self.assertEqual(stage_times.offload_times({"created_utc": "garbage"}), {})


class TestPlanUsesMeasuredWeights(unittest.TestCase):
    def test_measured_weights_replace_the_fixed_ones(self):
        measured = {"export": {"seconds": 4.0, "source": "study median of 3"},
                    "report": {"seconds": 9.5, "source": "machine median of 10"},
                    "setup": {"seconds": 180.0, "source": "default"},
                    "fetch": {"seconds": 12.0, "source": "study median of 1"}}
        plan = overall.build_plan(["pilot", "optimize", "export", "report"], samples=24,
                                  workers=4, per_sample_s=6, offload=True,
                                  stage_s=measured)
        weights = {row["id"]: row["weight"] for row in plan["segments"]}
        self.assertEqual(weights["export:export"], 4.0)
        self.assertEqual(weights["report:report"], 9.5)
        self.assertEqual(weights["fetch:fetch"], 12.0)
        self.assertEqual(weights["setup:setup"], overall.SETUP_S)
        self.assertEqual(plan["stage_sources"], {
            "setup": "default", "fetch": "study median of 1",
            "export": "study median of 3", "report": "machine median of 10"})
        self.assertEqual(plan["stage_s"]["report"], 9.5)

    def test_without_measurements_the_t252_defaults_stay(self):
        plan = overall.build_plan(["pilot", "export", "report"], per_sample_s=6)
        weights = {row["id"]: row["weight"] for row in plan["segments"]}
        self.assertEqual(weights["export:export"], overall.EXPORT_S)
        self.assertEqual(weights["report:report"], overall.REPORT_S)
        self.assertEqual(plan["stage_sources"], {"export": "default", "report": "default"})

    def test_count_basis_keeps_unit_weights(self):
        plan = overall.build_plan(["pilot", "export", "report"],
                                  stage_s={"export": 3.0, "report": 4.0})
        weights = {row["id"]: row["weight"] for row in plan["segments"]}
        self.assertEqual((weights["export:export"], weights["report:report"]), (1, 1))

    def test_small_measured_times_shrink_the_eta_of_a_tiny_run(self):
        # T-252 hub note: run2 (65 s chain) showed ETA 4:27 from the 60/180 s guesses.
        fixed = overall.build_plan(["pilot", "optimize", "export", "report"], samples=24,
                                   workers=4, per_sample_s=2)
        measured = overall.build_plan(["pilot", "optimize", "export", "report"],
                                      samples=24, workers=4, per_sample_s=2,
                                      stage_s={"export": 6.0, "report": 14.0})
        self.assertAlmostEqual(fixed["total_s"] - measured["total_s"], 220.0, places=1)


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestRunWidgetRecordsStageTimes(ChainCase):
    def setUp(self):
        super().setUp()
        from tests.unit.test_overall_progress import FAKE_PHASES
        self.widget.phase_plan = lambda study, workdir, settings: FAKE_PHASES
        self.store = Path(os.environ["OPTIFEM_STAGE_TIMES_FILE"])

    def run_chain(self):
        widget = self.widget
        widget.start()
        for stage in ("pilot", "optimize", "export", "report"):
            widget.stage_started = widget.stage_started - (
                {"export": 7.0, "report": 13.0}.get(stage, 0.0))
            self.finish(stage)
            widget.poll()

    def test_chain_records_export_and_report_and_the_next_plan_uses_them(self):
        widget = self.widget
        plan = None
        widget.start()
        plan = widget.overall_plan
        self.assertEqual(plan["stage_sources"], {"export": "default", "report": "default"})
        self.kill_all()
        widget.stop()
        self.run_chain()
        rows = stage_times.load()
        self.assertEqual([row["stage"] for row in rows], ["export", "report"])
        self.assertTrue(all(row["study"] == str(Path(self.path).resolve()) for row in rows))
        self.assertGreaterEqual(rows[0]["seconds"], 7.0)
        self.assertLess(rows[0]["seconds"], 60.0)
        self.assertGreaterEqual(rows[1]["seconds"], 13.0)
        self.assertEqual(set(widget.stage_times), {"export", "report"})
        ui = json.loads((self.workdir / "run_ui.json").read_text())
        self.assertEqual(ui["stage_times"], widget.stage_times)
        self.assertEqual(ui["overall"]["stage_times"], widget.stage_times)
        # the next action weights export/report by this study's measurements
        widget.start()
        again = widget.overall_plan
        self.assertIn("(study median of 1)", widget.overall_label.toolTip())
        self.assertEqual(again["stage_sources"], {"export": "study median of 1",
                                                  "report": "study median of 1"})
        self.assertEqual(again["stage_s"]["export"], rows[0]["seconds"])
        self.assertEqual(widget.stage_times, {}, "a new action starts a new record")

    def test_offload_record_times_are_kept(self):
        widget = self.widget
        widget.start()
        rows = widget._record_offload_times(TestOffloadTimes.RECORD, self.workdir)
        self.assertEqual([row["stage"] for row in rows], ["setup", "fetch"])
        self.assertEqual(widget.stage_times, {"setup": 42.0, "fetch": 17.0})
        got = stage_times.estimates(self.path)
        self.assertEqual(got["setup"]["seconds"], 42.0)
        self.assertEqual(got["fetch"]["source"], "study median of 1")

    def test_a_reconnected_finished_stage_is_not_measured(self):
        widget = self.widget
        self.assertIsNone(widget._record_stage_time("optimize"))
        widget.stage_started = None
        self.assertIsNone(widget._record_stage_time("report"))
        self.assertFalse(self.store.exists())


if __name__ == "__main__":
    unittest.main()
