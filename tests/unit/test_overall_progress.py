"""T-252 (F-09): one overall progress bar for the whole Run-tab action.

Host part: the plan/weights/position/ETA maths of gui/overall.py on the
captured real --status payloads (tests/fixtures/run_tab_payloads). Qt part
(offscreen, fake launcher, no solver): the bar above the stage bar through a
full chain, its text, Stop/Resume continuity, and an SSH offload's
upload/setup and fetch/import stages.
"""

import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.gui import overall  # noqa: E402
from tests import run_tab_payloads as payloads  # noqa: E402
from tests.unit.test_chain_advance import ChainCase, _qt_available  # noqa: E402

PHASES = [{"id": "doe", "phase": "doe", "total": 24, "workers": 4, "scale": 1.0},
          {"id": "infill1", "phase": "infill", "total": 8, "workers": 4, "scale": 1.0},
          {"id": "infill2", "phase": "infill", "total": 8, "workers": 4, "scale": 1.0},
          {"id": "verify", "phase": "verify", "total": 1, "workers": 1, "scale": 3.0}]
CHAIN = ["pilot", "optimize", "export", "report"]


def optimize_payload(doe=(0, 24), infill=None, verify=None, eta=None):
    rows = [{"id": "doe", "phase": "doe", "done": doe[0], "failed": 0,
             "finished": doe[0], "total": doe[1], "workers": 4, "scale": 1.0,
             "state": "running" if doe[0] < doe[1] else "finished"}]
    for index, (done, total) in enumerate(infill or [], 1):
        rows.append({"id": "infill%d" % index, "phase": "infill", "done": done,
                     "failed": 0, "finished": done, "total": total, "workers": 4,
                     "state": "running" if done < total else "finished"})
    if verify is not None:
        rows.append({"id": "verify", "phase": "verify", "done": verify[0], "failed": 0,
                     "finished": verify[0], "total": verify[1], "workers": 1,
                     "state": "running"})
    return {"stage": "optimize", "state": "running", "eta_s": eta,
            "progress": {"stage": "optimize", "phases": rows, "eta_s": eta}}


class TestPlanWeights(unittest.TestCase):
    def test_time_weights_from_the_plan(self):
        plan = overall.build_plan(CHAIN, samples=24, workers=4, per_sample_s=60,
                                  phases=PHASES, source="pilot")
        self.assertEqual(plan["basis"], "time")
        self.assertEqual(plan["stages"], CHAIN)
        weights = {row["id"]: row["weight"] for row in plan["segments"]}
        self.assertEqual(weights["pilot:pilot"], 60.0)
        self.assertEqual(weights["optimize:doe"], 24 * 60 / 4.0)
        self.assertEqual(weights["optimize:infill"], 16 * 60 / 4.0, "infill rounds merge")
        self.assertEqual(weights["optimize:verify"], 1 * 60 * 3.0)
        self.assertEqual(weights["export:export"], overall.EXPORT_S)
        self.assertEqual(weights["report:report"], overall.REPORT_S)
        self.assertAlmostEqual(plan["total_s"], sum(weights.values()), places=1)

    def test_count_fallback_without_a_time_basis(self):
        plan = overall.build_plan(CHAIN, samples=24, workers=4, phases=PHASES)
        self.assertEqual(plan["basis"], "count")
        self.assertIsNone(plan["total_s"])
        weights = {row["id"]: row["weight"] for row in plan["segments"]}
        self.assertEqual((weights["pilot:pilot"], weights["optimize:doe"],
                          weights["optimize:infill"], weights["optimize:verify"],
                          weights["export:export"]), (1, 24, 16, 1, 1))

    def test_default_optimize_phases_without_a_plan(self):
        rows = overall.optimize_phases(None, 6, 2)
        self.assertEqual([(row["phase"], row["total"]) for row in rows],
                         [("doe", 6), ("verify", 1)])

    def test_offload_adds_setup_and_fetch_around_the_remote_stages(self):
        self.assertEqual(overall.plan_stages(CHAIN, offload=True),
                         ["setup", "pilot", "optimize", "fetch", "export", "report"])
        self.assertEqual(overall.plan_stages(["optimize"], offload=True),
                         ["setup", "optimize", "fetch"])
        self.assertEqual(overall.plan_stages(["export"], offload=True), ["export"])
        plan = overall.build_plan(CHAIN, samples=6, workers=2, per_sample_s=10,
                                  offload=True)
        weights = {row["id"]: row["weight"] for row in plan["segments"]}
        self.assertEqual(weights["setup:setup"], overall.SETUP_S)
        self.assertEqual(weights["fetch:fetch"], overall.FETCH_S)

    def test_convergence_plan_total(self):
        plan = overall.build_plan(["convergence"], convergence_s=900, convergence_runs=6)
        self.assertEqual(plan["basis"], "time")
        self.assertEqual(plan["segments"][0]["weight"], 900.0)


class TestPosition(unittest.TestCase):
    def setUp(self):
        self.plan = overall.build_plan(CHAIN, samples=24, workers=4, per_sample_s=60,
                                       phases=PHASES)
        self.total = sum(row["weight"] for row in self.plan["segments"])

    def test_stage_transitions(self):
        pilot = overall.position(self.plan, "pilot")
        self.assertEqual((pilot["fraction"], pilot["index"], pilot["count"]), (0.0, 1, 4))
        start = overall.position(self.plan, "optimize", optimize_payload((0, 24)))
        self.assertAlmostEqual(start["fraction"], 60 / self.total)
        half = overall.position(self.plan, "optimize", optimize_payload((12, 24)))
        self.assertAlmostEqual(half["fraction"], (60 + 360 / 2.0) / self.total)
        self.assertEqual(half["detail"], "DOE 12/24")
        export = overall.position(self.plan, "export")
        self.assertAlmostEqual(export["fraction"],
                               (self.total - overall.EXPORT_S - overall.REPORT_S)
                               / self.total)
        done = overall.position(self.plan, "report", finished=True)
        self.assertEqual(done["fraction"], 1.0)

    def test_later_phase_closes_earlier_ones(self):
        # verify started while infill rows report fewer (direct / early stop)
        pos = overall.position(self.plan, "optimize",
                               optimize_payload((24, 24), [(3, 8)], (0, 1)))
        expected = (60 + 360 + 240) / self.total
        self.assertAlmostEqual(pos["fraction"], expected)
        self.assertEqual(pos["detail"], "verify 0/1")

    def test_real_payloads(self):
        plan = overall.build_plan(CHAIN, samples=6, workers=2, per_sample_s=8,
                                  phases=[{"id": "doe", "phase": "doe", "total": 6,
                                           "workers": 2, "scale": 1.0},
                                          {"id": "verify", "phase": "verify", "total": 1,
                                           "workers": 1, "scale": 3.3756}])
        pilot = overall.position(plan, "pilot", payloads.load("smoke_pilot_running"))
        self.assertEqual(pilot["detail"], "0/1")
        doe = overall.position(plan, "optimize",
                               payloads.load("smoke_optimize_doe_running"))
        self.assertEqual(doe["detail"], "DOE 5/6")
        verify = overall.position(plan, "optimize",
                                  payloads.load("smoke_optimize_verify_running"))
        self.assertEqual(verify["detail"], "verify 0/1")
        self.assertGreater(verify["fraction"], doe["fraction"])
        finished = overall.position(plan, "optimize", payloads.load("smoke_optimize_done"))
        self.assertGreaterEqual(finished["fraction"], verify["fraction"])

    def test_sample_less_stage_moves_with_elapsed_time_only_on_a_time_basis(self):
        report = overall.position(self.plan, "report", stage_elapsed=90)
        before = overall.position(self.plan, "report")
        self.assertAlmostEqual(report["fraction"] - before["fraction"],
                               90 / self.total)
        capped = overall.position(self.plan, "report", stage_elapsed=10_000)
        self.assertLess(capped["fraction"], 1.0)
        count = overall.build_plan(CHAIN, samples=24, workers=4)
        self.assertEqual(overall.position(count, "report", stage_elapsed=90)["fraction"],
                         overall.position(count, "report")["fraction"])

    def test_unknown_stage_has_no_fraction(self):
        self.assertIsNone(overall.position(self.plan, "campaign")["fraction"])


class TestEtaAndText(unittest.TestCase):
    def test_time_basis_uses_the_live_stage_eta_plus_later_stages(self):
        plan = overall.build_plan(CHAIN, samples=24, workers=4, per_sample_s=60,
                                  phases=PHASES)
        payload = optimize_payload((12, 24), eta=900)
        pos = overall.position(plan, "optimize", payload)
        self.assertAlmostEqual(overall.eta_seconds(plan, pos, payload),
                               900 + overall.EXPORT_S + overall.REPORT_S)
        no_live = optimize_payload((12, 24))
        pos = overall.position(plan, "optimize", no_live)
        self.assertAlmostEqual(overall.eta_seconds(plan, pos, no_live),
                               180 + 240 + 180 + overall.EXPORT_S + overall.REPORT_S)

    def test_count_basis_extrapolates_from_elapsed(self):
        plan = overall.build_plan(CHAIN, samples=24, workers=4)
        payload = optimize_payload((12, 24))
        pos = overall.position(plan, "optimize", payload)
        self.assertIsNone(overall.eta_seconds(plan, pos, payload, elapsed=5))
        eta = overall.eta_seconds(plan, pos, payload, elapsed=600)
        self.assertAlmostEqual(eta, 600 * (1 - pos["fraction"]) / pos["fraction"])

    def test_text_format(self):
        pos = {"fraction": 0.47, "stage": "optimize", "index": 3, "count": 5,
               "detail": "DOE 12/24"}
        self.assertEqual(overall.overall_text(pos, 1120),
                         "Overall 47 % · stage 3 of 5: optimize (DOE 12/24) "
                         "· ETA 0:18:40")
        self.assertEqual(overall.overall_text(dict(pos, detail=""), None),
                         "Overall 47 % · stage 3 of 5: optimize · ETA n/a")
        self.assertEqual(overall.overall_text(pos, state="stopped"),
                         "Overall 47 % · stopped at stage 3 of 5: optimize "
                         "(DOE 12/24) · Resume continues")
        self.assertEqual(overall.overall_text(dict(pos, stage="export", detail=""),
                                              state="failed"),
                         "Overall 47 % · failed at stage 3 of 5: export")
        self.assertEqual(overall.overall_text({"fraction": 1.0, "count": 4},
                                              state="finished"),
                         "Overall 100 % · finished · all 4 stages")
        setup = {"fraction": 0.0, "stage": "setup", "index": 1, "count": 6, "detail": ""}
        self.assertIn("stage 1 of 6: upload/setup", overall.overall_text(setup, 300))
        self.assertEqual(overall.hms(1120), "0:18:40")

    def test_offload_record_stage(self):
        self.assertEqual(overall.stage_of_record({"state": "launched"}), "setup")
        self.assertEqual(overall.stage_of_record(
            {"state": "running", "progress": {"stage": "optimize"}}), "optimize")
        self.assertEqual(overall.stage_of_record(
            {"state": "running", "progress": {"stage": "converge"}}), "convergence")
        self.assertEqual(overall.stage_of_record({"state": "fetched"}), "fetch")
        self.assertEqual(overall.stage_of_record({"state": "imported"}), "fetch")


# ------------------------------------------------------------ GUI (Qt)
FAKE_PHASES = ([{"id": "doe", "phase": "doe", "total": 6, "workers": 2, "scale": 1.0},
                {"id": "verify", "phase": "verify", "total": 1, "workers": 1,
                 "scale": 3.3756}], {"time_per_run_s": 8.0, "source": "mesh estimate"})


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestOverallBarWidget(ChainCase):
    def setUp(self):
        super().setUp()
        self.widget.phase_plan = lambda study, workdir, settings: FAKE_PHASES

    def overall_text(self):
        return self.widget.overall_label.text()

    def test_bar_sits_above_the_stage_bar_and_is_hidden_when_idle(self):
        widget = self.widget
        layout = widget.progress.parentWidget().layout()
        order = [layout.itemAt(i).widget() for i in range(layout.count())]
        self.assertLess(order.index(widget.overall_progress), order.index(widget.progress))
        self.assertFalse(widget.overall_progress.isVisibleTo(widget.widget))

    def test_full_chain_moves_one_bar_through_every_stage(self):
        widget = self.widget
        widget.start()
        self.assertEqual(widget.overall_plan["stages"], CHAIN)
        self.assertEqual(widget.overall_plan["basis"], "time")
        self.assertTrue(widget.overall_progress.isVisibleTo(widget.widget))
        self.assertTrue(self.overall_text().startswith("Overall 0 % · stage 1 of 4: "
                                                        "pilot"), self.overall_text())
        values = []
        for stage in CHAIN:
            self.live_poll(stage)
            values.append(widget.overall_progress.value())
            self.assertIn("of 4: %s" % stage, self.overall_text())
            self.assertIn("ETA ", self.overall_text())
            self.finish(stage)
            widget.poll()
        self.assertEqual(values, sorted(values), "the overall bar never goes back")
        self.assertEqual(widget.overall_progress.value(), 1000)
        self.assertEqual(self.overall_text(), "Overall 100 % · finished · all 4 stages")
        # the stage bar is still there and separate
        self.assertIsNot(widget.progress, widget.overall_progress)

    def test_optimize_text_names_the_phase(self):
        widget = self.widget
        widget.start()
        self.finish("pilot")
        widget.poll()
        self.live_poll("optimize")
        self.assertIn("stage 2 of 4: optimize (DOE 5/6)", self.overall_text())

    def test_stop_and_resume_continue_the_same_bar(self):
        widget = self.widget
        widget.start()
        self.finish("pilot")
        widget.poll()
        self.live_poll("optimize")
        before = widget.overall_last
        plan = widget.overall_plan
        self.assertGreater(before, 0.0)
        widget.stop()
        self.assertIn("stopped at stage 2 of 4: optimize", self.overall_text())
        record = self.stop_record()
        self.assertEqual(record["overall"]["plan"], plan)
        self.assertAlmostEqual(record["overall"]["last"], before, places=4)
        # a fresh widget (FreeCAD restarted) resumes from the stop record
        widget.overall_plan = None
        widget.overall_last = 0.0
        self.assertIsNotNone(widget.resume())
        self.assertEqual(widget.overall_plan, plan)
        self.assertGreaterEqual(widget.overall_last, round(before, 4))
        self.assertIn("stage 2 of 4: optimize", self.overall_text())
        ui = json.loads((self.workdir / "run_ui.json").read_text())
        self.assertEqual(ui["overall"]["plan"], plan)

    def test_count_basis_when_no_estimate(self):
        widget = self.widget
        widget.phase_plan = lambda study, workdir, settings: (FAKE_PHASES[0], None)
        from unittest import mock
        with mock.patch("OptiFEM.core.mesh_advisor.run_time_estimate", return_value=None):
            widget.start()
        self.assertEqual(widget.overall_plan["basis"], "count")
        self.assertIn("ETA n/a", self.overall_text())

    def test_failed_stage_ends_the_line(self):
        self.fail_launch = "optimize"
        widget = self.widget
        widget.start()
        self.finish("pilot")
        widget.poll()
        self.assertIn("failed at stage 2 of 4: optimize", self.overall_text())


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestOverallOffload(unittest.TestCase):
    """SSH offload: upload/setup -> mirrored remote stages -> fetch/import ->
    local export/report, all in one bar (fake poller, no ssh)."""

    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            from PySide6 import QtWidgets
        except Exception:
            from PySide2 import QtWidgets
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        import shutil
        import tempfile
        from unittest import mock
        from tests.unit.test_run_tab import study as make_study, write_study
        from OptiFEM.gui import run_widget
        self.tmp = Path(tempfile.mkdtemp(prefix="t252-offload-"))
        self.addCleanup(shutil.rmtree, str(self.tmp), True)
        env = mock.patch.dict(os.environ, {
            "OPTIFEM_SETTINGS_FILE": str(self.tmp / "settings.json"),
            "OPTIFEM_STAGE_TIMES_FILE": str(self.tmp / "stage_times.json")})
        env.start()
        self.addCleanup(env.stop)
        self.path = write_study(self.tmp, make_study())
        self.payload = None
        self.launches = []

        def offload_launcher(study_path, run_dir, args):
            Path(run_dir).mkdir(parents=True, exist_ok=True)
            self.launches.append(list(args))
            return os.getpid(), ["python3", "run_study.py"] + list(args)

        self.widget = run_widget.Run.create(
            None, self.path, self.tmp / "run",
            status_fn=lambda workdir, runner=None: self.payload,
            launcher=lambda *args, **kw: (4243, ["stub"]),
            mesh_confirm=lambda plan, advice: (True, False),
            mesh_bbox=lambda study, path: None, cores=12,
            phase_plan=lambda study, workdir, settings: FAKE_PHASES,
            offload_launcher=offload_launcher,
            offload_tester=lambda host, remote: {"ok": True, "line": "ok"})
        self.widget.watch_timer.stop()
        self.addCleanup(self.widget.timer.stop)
        self.widget.set_offload_open(True)
        self.widget.offload_host_edit.setText("user@remote")
        self.widget.offload_dir_edit.setText("/data/optifem")
        self.widget.set_offload_target("ssh")

    def record(self, **fields):
        from OptiFEM.core import offload_ssh as ossh
        folder = Path(self.widget.offload_run["dir"])
        record = ossh.new_record("user@remote", "/data/optifem",
                                 self.widget.offload_run["token"], self.path, folder)
        record.update(fields)
        ossh.write_record(folder, record)

    def test_setup_remote_fetch_and_local_stages(self):
        widget = self.widget
        widget.chain_check.setChecked(True)
        self.assertIsNotNone(widget.start())
        self.assertEqual(widget.overall_plan["stages"],
                         ["setup", "pilot", "optimize", "fetch", "export", "report"])
        self.record(state="launched")
        widget.poll()
        self.assertIn("stage 1 of 6: upload/setup", widget.overall_label.text())
        self.payload = payloads.load("smoke_optimize_doe_running", run_dir=".")
        self.record(state="running", progress={"stage": "optimize", "phase": "doe",
                                               "done": 5, "total": 6})
        widget.poll()
        text = widget.overall_label.text()
        self.assertIn("stage 3 of 6: optimize (DOE 5/6)", text)
        live = widget.overall_last
        self.record(state="fetched")
        widget.poll()
        self.assertIn("stage 4 of 6: fetch/import", widget.overall_label.text())
        self.assertGreater(widget.overall_last, live)
        ui = json.loads((Path(widget.offload_run["dir"]) / "run_ui.json").read_text())
        self.assertEqual(ui["overall"]["plan"]["stages"][0], "setup")


if __name__ == "__main__":
    unittest.main(verbosity=2)
