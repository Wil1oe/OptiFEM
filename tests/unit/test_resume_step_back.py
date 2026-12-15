"""T-237 (G-118): Resume steps back to the earliest chain stage with
unfinished or incomplete work instead of retrying a later stage that cannot
succeed.

The operator case: the last record of run-test is the failed export of a
full chain (run_ui.json chain_index 2, --export). 23 of the 24 DOE rows are
incomplete (one truncated job.frd, 22 results older than job.json after an
earlier fresh Start), so export refuses ('baseline ... is incomplete') and
Resume relaunched export --resume, which refused again: a loop. Resume now
resumes optimize (then export, report); a single Export/Report is not
launched and says what to run instead; export refusals name the stage to
run ('run --optimize --resume first').

Hermetic: no FreeCAD, no solver (the T-235 fake worker for the store, fake
launcher/plan check for the Run tab).
"""

import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path

from tests.unit import test_fresh_start_resume as t235
from tests.unit.test_resume_honest_status import GuiCase, _qt_available

run_study = t235.run_study
logic = t235.run_tab

OPERATOR_LINE = ("Resume: 23 optimize samples are incomplete in run-test; "
                 "resuming optimize (then export, report).")


def _set_mtime(path, stamp):
    os.utime(path, (stamp, stamp))


# --------------------------------------------- optimize completeness (CLI)
class TestOptimizeCompleteness(t235.OptimizeCase):
    SAMPLES = 4

    def setUp(self):
        super().setUp()
        t235._modules()
        global run_study, logic
        run_study, logic = t235.run_study, t235.run_tab
        from OptiFEM.core import doe as doe_mod
        from OptiFEM.core import parameters
        space = parameters.build_space(self.study())
        active = run_study._active_variables(space)
        self.values = [run_study._values_from_norm(space, row) for row in
                       doe_mod.latin_hypercube(self.SAMPLES, len(active), 0)]
        self.doe = self.workdir / "doe"
        self.run_fea(self.values, self.doe, resume=False)
        self.write_optimization()

    def write_optimization(self, extra_stores=()):
        signature = self.sig()["signature"]
        stores = [{"path": "doe", "phase": "doe", "signature": signature,
                   "hashes": [t235.study_db.canonical_hash(v) for v in self.values]}]
        stores.extend(extra_stores)
        path = self.workdir / "optimization.json"
        path.write_text(json.dumps({"status": "passed", "stores": stores,
                                    "chosen": {"values": self.values[1]}}))
        later = time.time() + 5
        _set_mtime(path, later)
        return path

    def check(self):
        return run_study.optimize_completeness(self.study_path, self.workdir,
                                               samples=self.SAMPLES, seed=0)

    def test_complete_optimize_is_finished(self):
        out = self.check()
        self.assertFalse(out["unfinished"], out)
        self.assertEqual((out["to_run"], out["incomplete"], out["optimization"]),
                         (0, 0, "ok"))
        self.assertIsNone(out["reason"])

    def test_incomplete_samples_make_optimize_unfinished_read_only(self):
        variant, row = self.variant(self.doe, self.values[0])
        (variant / "run" / "job.frd").write_text(t235.TRUNCATED_FRD)
        for values in self.values[1:3]:
            other, _row = self.variant(self.doe, values)
            result = other / "run" / "result.json"
            payload = json.loads(result.read_text())
            payload.pop("run_token", None)  # a pre-T-235 result
            result.write_text(json.dumps(payload))
            future = time.time() + 60
            _set_mtime(other / "job.json", future)  # result older than job.json
        db = self.doe / "study.db"
        before = db.read_bytes()
        listing = sorted(str(p) for p in self.workdir.rglob("*"))
        out = self.check()
        self.assertTrue(out["unfinished"])
        self.assertEqual((out["to_run"], out["incomplete"]), (3, 3))
        self.assertEqual(out["reason"], "3 optimize samples are incomplete")
        self.assertTrue(any("sample %s: result incomplete (job.frd 80 B"
                            % row["param_hash"][:8] in note for note in out["notes"]))
        self.assertEqual(db.read_bytes(), before, "the check never writes the store")
        self.assertEqual(sorted(str(p) for p in self.workdir.rglob("*")), listing)

    def test_pending_rows_are_unfinished(self):
        variant, row = self.variant(self.doe, self.values[0])
        store = t235.study_db.RunStore(self.doe / "study.db")
        try:
            store.reset_row(row["run_id"])
        finally:
            store.close()
        out = self.check()
        self.assertEqual((out["to_run"], out["incomplete"]), (1, 0))
        self.assertEqual(out["reason"], "1 optimize sample is unfinished")
        (self.variant(self.doe, self.values[1])[0] / "run" / "job.frd").write_text(
            t235.TRUNCATED_FRD)
        self.assertEqual(self.check()["reason"],
                         "2 optimize samples are unfinished (1 incomplete)")

    def test_missing_optimization_json(self):
        (self.workdir / "optimization.json").unlink()
        out = self.check()
        self.assertTrue(out["unfinished"])
        self.assertEqual(out["optimization"], "missing")
        self.assertIn("no optimization.json", out["reason"])

    def test_optimization_older_than_the_latest_rows(self):
        _set_mtime(self.workdir / "optimization.json", time.time() - 7200)
        out = self.check()
        self.assertTrue(out["unfinished"])
        self.assertEqual(out["optimization"], "stale")
        self.assertIn("older than the latest optimize results", out["reason"])

    def test_verify_rows_of_optimization_json_are_checked(self):
        verify = self.workdir / "verify"
        self.run_fea(self.values[:1], verify, resume=False,
                     mesh_override={"size": 4, "order": 1})
        variant, row = self.variant(verify, self.values[0])
        self.write_optimization([{"path": "verify", "phase": "verify",
                                  "signature": row["signature"],
                                  "hashes": [row["param_hash"]]}])
        self.assertFalse(self.check()["unfinished"])
        (variant / "run" / "job.frd").write_text(t235.TRUNCATED_FRD)
        out = self.check()
        self.assertTrue(out["unfinished"])
        self.assertEqual([(p["phase"], p["incomplete"]) for p in out["phases"]],
                         [("doe", 0), ("verify", 1)])
        self.assertEqual(out["reason"], "1 optimize sample is incomplete")

    def test_plan_failure_with_optimization_json_raises(self):
        with self.assertRaises(RuntimeError):
            run_study.optimize_completeness(self.tmp / "nope.json", self.workdir)


# ------------------------------------------------------- refusal texts (CLI)
class TestRefusalTexts(unittest.TestCase):
    def test_optimize_keeps_resume_and_export_names_the_stage(self):
        rs = t235.result_signature
        self.assertEqual(rs.incomplete_text("job.frd 80 B", "1fa915f8aa"),
                         "sample 1fa915f8: result incomplete (job.frd 80 B); "
                         "re-run with Resume")
        self.assertEqual(rs.incomplete_text("job.frd 80 B", "1fa915f8aa",
                                            action=rs.OPTIMIZE_ACTION),
                         "sample 1fa915f8: result incomplete (job.frd 80 B); "
                         "run --optimize --resume first")


class TestExportRefusal(t235.OptimizeCase):
    def test_incomplete_optimum_names_optimize(self):
        doe = self.workdir / "doe"
        self.run_fea(self.VALUES, doe, resume=False)
        variant, row = self.variant(doe, self.VALUES[3])
        (variant / "run" / "job.frd").write_text(t235.TRUNCATED_FRD)
        with self.assertRaises(run_study.ExportError) as ctx:
            t235.quiet(run_study._export_vtu_collection, self.study(), self.workdir,
                       self.workdir / "export", {"values": self.VALUES[3]}, [])
        text = str(ctx.exception)
        self.assertIn("chosen optimum is incomplete: sample %s" % row["param_hash"][:8],
                      text)
        self.assertTrue(text.endswith("; run --optimize --resume first"), text)
        self.assertNotIn("re-run with Resume", text)


# -------------------------------------------------- stage checks (run_tab)
class TestStageChecks(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="t237-"))
        self.workdir = self.tmp / "run-test"
        (self.workdir / "export" / "report").mkdir(parents=True)
        (self.workdir / "campaign").mkdir()
        now = time.time()
        self.opt = self.workdir / "optimization.json"
        self.manifest = self.workdir / "export" / "export_manifest.json"
        self.report = self.workdir / "export" / "report" / "report.pdf"
        for index, path in enumerate((self.opt, self.manifest, self.report)):
            path.write_text("{}")
            _set_mtime(path, now - 300 + 60 * index)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_export_and_report_states(self):
        self.assertIsNone(logic.export_unfinished(self.workdir))
        self.assertIsNone(logic.report_unfinished(self.workdir))
        _set_mtime(self.opt, time.time())
        self.assertEqual(logic.export_unfinished(self.workdir),
                         "the export is older than optimization.json")
        _set_mtime(self.manifest, time.time() + 10)
        self.assertEqual(logic.report_unfinished(self.workdir),
                         "the report is older than the export")
        self.manifest.unlink()
        self.assertEqual(logic.export_unfinished(self.workdir), "no export yet")
        self.report.unlink()
        self.assertEqual(logic.report_unfinished(self.workdir), "no report yet")

    def test_failed_export_after_the_manifest(self):
        (self.workdir / "campaign" / "exit.json").write_text(json.dumps({
            "state": "failed", "stage": "export", "finished_epoch": time.time(),
            "reason": "ExportError: baseline nominal model is incomplete"}))
        self.assertIn("the last export failed (ExportError: baseline",
                      logic.export_unfinished(self.workdir))
        self.assertIsNone(logic.report_unfinished(self.workdir))

    def operator_check(self, workdir):
        return {"unfinished": True, "to_run": 23, "incomplete": 23,
                "reason": "23 optimize samples are incomplete"}

    def test_operator_target_and_line(self):
        target = logic.resume_target("export", self.workdir, self.operator_check)
        self.assertEqual((target["stage"], target["recorded"]), ("optimize", "export"))
        target["chain"] = True
        self.assertEqual(logic.resume_target_line(target, "run-test"), OPERATOR_LINE)
        self.assertEqual(logic.resume_blocked_line(target),
                         "Export needs 23 optimize samples re-run; choose Optimize "
                         "and press Resume, or enable Full chain")

    def test_unchanged_and_report_targets(self):
        done = lambda workdir: {"unfinished": False}  # noqa: E731
        self.assertEqual(logic.resume_target("export", self.workdir, done)["stage"],
                         "export")
        self.assertEqual(logic.resume_target("report", self.workdir, done)["stage"],
                         "report")
        _set_mtime(self.opt, time.time())
        target = logic.resume_target("report", self.workdir, done)
        self.assertEqual(target["stage"], "export")
        self.assertEqual(logic.resume_blocked_line(target),
                         "Report needs a new export (the export is older than "
                         "optimization.json); choose Export and press Resume, or "
                         "enable Full chain")
        for stage in ("pilot", "optimize", "campaign"):
            self.assertEqual(logic.resume_target(stage, self.workdir,
                                                 self.operator_check)["stage"], stage)

    def test_check_failure_keeps_the_recorded_stage(self):
        def broken(workdir):
            raise RuntimeError("optimize plan check failed: no study")
        target = logic.resume_target("export", self.workdir, broken)
        self.assertEqual(target["stage"], "export")
        self.assertIn("RuntimeError", target["error"])
        self.assertEqual(logic.resume_target_line(target, "run-test"),
                         "Resume: could not check the earlier stages in run-test "
                         "(RuntimeError: optimize plan check failed: no study); "
                         "resuming export as recorded.")


# --------------------------------------------------------- Run tab (Qt)
@unittest.skipUnless(_qt_available(), "PySide not available")
class TestResumeStepsBack(GuiCase):
    def setUp(self):
        super().setUp()
        # The operator's folder name, so the line reads 'in run-test'.
        target = self.tmp / "run-test"
        shutil.rmtree(target, ignore_errors=True)
        self.workdir.rename(target)
        self.workdir = target
        self.widget.set_workdir(target, persist=False)
        self.checks = []
        self.incomplete = 23
        self.widget.plan_check = self.plan_check

    def plan_check(self, study, workdir, settings):
        self.checks.append((str(study), str(workdir), int(settings["samples"]),
                            int(settings["seed"])))
        if self.incomplete is None:
            raise RuntimeError("optimize plan check failed: fake")
        if self.incomplete:
            return {"unfinished": True, "to_run": self.incomplete,
                    "incomplete": self.incomplete,
                    "reason": "%d optimize samples are incomplete" % self.incomplete}
        return {"unfinished": False, "to_run": 0, "incomplete": 0, "reason": None}

    def operator_run_ui(self, stage="export", chain=True):
        """run_ui.json as the operator's failed export left it."""
        args = {"export": ["--export"], "report": ["--report"]}[stage] + [
            "--timeout", "1800"]
        logic.write_run_ui(self.workdir, {
            "pid": 999999, "mode": stage, "stage": stage, "args": args,
            "command": ["optifem-run", "run_study.py", "--study", str(self.path),
                        "--workdir", str(self.workdir)] + args + ["--force"],
            "chain_active": chain, "chain_index": 2 if chain else None,
            "run_dir": str(self.workdir), "run_token": "20261116-214010-4bb5",
            "study": str(self.path),
            "settings": {"mode": "full" if chain else stage, "full_chain": chain,
                         "samples": 24, "seed": 0, "workers": 2,
                         "threads_per_worker": 1, "selection": "direct",
                         "timeout_min": 30, "min_pareto_points": 1,
                         "strategy": "detailed", "dry_run": False}})
        (self.workdir / "campaign").mkdir(exist_ok=True)
        (self.workdir / "campaign" / "exit.json").write_text(json.dumps({
            "state": "failed", "stage": stage, "finished_epoch": time.time() - 600,
            "reason": "ExportError: baseline nominal model is incomplete"}))

    def finish_optimize(self):
        """optimization.json; the chain's earlier pilot folder holds the
        finished rows the poll counts (as in the operator's run-test)."""
        pilot = self.workdir / "pilot-20261116-214010-4bb5"
        if not pilot.is_dir():
            pilot.mkdir()
            self.finish_pilot(pilot)
        super().finish_optimize()

    def finish(self, which):
        getattr(self, "finish_" + which)()

    def advance(self, which, expect_flag=None):
        self.kill_all()
        self.finish(which)
        self.widget.poll()
        if expect_flag:
            self.assertIn(expect_flag, self.launches[-1][1],
                          self.widget.stage_label.text())

    def test_operator_case_resumes_optimize_then_export_and_report(self):
        widget = self.widget
        self.operator_run_ui()
        widget.resume()
        self.assertEqual(len(self.launches), 1)
        where, args = self.launches[0]
        self.assertEqual(where, str(self.workdir))
        self.assertEqual(args[:2], ["--optimize", "--optimize-samples"])
        self.assertIn("24", args)
        self.assertEqual(args[-1], "--resume")
        self.assertNotIn("--export", args)
        self.assertEqual(self.checks, [(str(self.path), str(self.workdir), 24, 0)])
        self.assertTrue(widget.status_label.text().startswith(OPERATOR_LINE),
                        widget.status_label.text())
        self.assertEqual((widget.chain_stage, widget.chain_index), ("optimize", 1))
        self.assertIn("Stage 2/4: optimize resumed", widget.stage_label.text())
        meta = logic.read_run_ui(self.workdir)
        self.assertEqual((meta["stage"], meta["chain_index"], meta["chain_active"]),
                         ("optimize", 1, True))
        self.assertIn("stepped back from export", meta["resumed_from"])
        self.assertIn("optifem-gui: " + OPERATOR_LINE,
                      (self.workdir / "run.log").read_text())
        self.incomplete = 0
        self.advance("optimize", "--export")
        self.advance("export", "--report")
        self.advance("report")
        self.assertEqual(len(self.launches), 3)
        self.assertIn("chain complete", widget.stage_label.text())
        self.assertEqual([item[0] for item in widget.chain_results],
                         ["optimize", "export", "report"])

    def test_export_record_with_complete_optimize_resumes_export(self):
        self.operator_run_ui()
        self.finish_optimize()
        self.incomplete = 0
        self.widget.resume()
        where, args = self.launches[0]
        self.assertEqual(args, ["--export", "--timeout", "1800", "--resume"])
        self.assertIn("resuming export in run-test", self.widget.status_label.text())
        self.assertEqual(self.widget.chain_index, 2)
        self.advance("export", "--report")

    def test_report_record_with_stale_export_resumes_export_then_report(self):
        self.operator_run_ui(stage="report")
        self.finish_export()
        self.finish_optimize()
        old = time.time() - 600
        _set_mtime(self.workdir / "export" / "export_manifest.json", old)
        self.incomplete = 0
        self.widget.resume()
        self.assertIn("--export", self.launches[0][1])
        self.assertEqual(self.launches[0][1][-1], "--resume")
        self.assertEqual(
            self.widget.status_label.text().split(logic.DOT)[0],
            "Resume: the export is older than optimization.json in run-test; "
            "resuming export (then report).")
        self.assertEqual(self.widget.chain_index, 2)
        self.advance("export", "--report")
        self.advance("report")
        self.assertIn("chain complete", self.widget.stage_label.text())

    def test_single_stage_export_is_not_launched(self):
        widget = self.widget
        widget.chain_check.setChecked(False)
        widget.mode_buttons["export"].setChecked(True)
        self.operator_run_ui(chain=False)
        self.assertIsNone(widget.resume())
        self.assertEqual(self.launches, [])
        self.assertEqual(widget.status_label.text(),
                         "Export needs 23 optimize samples re-run; choose Optimize "
                         "and press Resume, or enable Full chain")
        self.assertEqual(logic.read_run_ui(self.workdir)["stage"], "export",
                         "nothing rewritten")
        # Choose Optimize and press Resume: a single optimize --resume.
        widget.mode_buttons["optimize"].setChecked(True)
        widget.resume()
        self.assertEqual(len(self.launches), 1)
        self.assertIn("--optimize", self.launches[0][1])
        self.assertEqual(self.launches[0][1][-1], "--resume")
        self.assertIsNone(widget.chain)
        self.assertTrue(widget.status_label.text().startswith(
            "Resume: 23 optimize samples are incomplete in run-test; resuming "
            "optimize."), widget.status_label.text())

    def test_single_stage_export_with_full_chain_enabled_runs_the_chain(self):
        widget = self.widget
        self.operator_run_ui(chain=False)
        widget.chain_check.setChecked(True)
        widget.resume()
        self.assertIn("--optimize", self.launches[0][1])
        self.assertEqual(widget.chain_index, 1)
        self.incomplete = 0
        self.advance("optimize", "--export")

    def test_stop_during_stepped_back_optimize_then_resume(self):
        widget = self.widget
        self.operator_run_ui()
        widget.resume()
        first_args = self.launches[0][1]
        widget.stop()
        record = self.stop_record()
        self.assertEqual((record["stage"], record["chain_index"],
                          record["chain_active"]), ("optimize", 1, True))
        self.assertEqual(record["args"], first_args[:-1])
        self.assertEqual(record["chain_results"], [])
        widget.resume()
        self.assertEqual(len(self.launches), 2)
        self.assertEqual(self.launches[1][1], first_args)
        self.assertEqual((widget.chain_stage, widget.chain_index), ("optimize", 1))
        self.assertIn("resuming optimize in run-test", widget.status_label.text())
        self.incomplete = 0
        self.advance("optimize", "--export")
        self.assertIsNone(self.stop_record(), "the spent stop record is retired")

    def test_plan_check_failure_keeps_export_with_a_note(self):
        self.operator_run_ui()
        self.incomplete = None
        self.widget.resume()
        self.assertEqual(self.launches[0][1],
                         ["--export", "--timeout", "1800", "--resume"])
        self.assertTrue(self.widget.status_label.text().startswith(
            "Resume: could not check the earlier stages in run-test "
            "(RuntimeError: optimize plan check failed: fake); resuming export "
            "as recorded."), self.widget.status_label.text())


if __name__ == "__main__":
    unittest.main()
