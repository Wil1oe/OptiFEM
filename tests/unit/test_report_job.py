"""T-179 rev 3: shared report job, progress, cancel, figure inventory."""

import json
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import report_job
from OptiFEM.core.paraview import RenderCancelled


def write_manifest(export_dir):
    export_dir.mkdir(parents=True, exist_ok=True)
    (export_dir / "baseline.vtu").write_text("<VTKFile/>")
    (export_dir / "export_manifest.json").write_text(json.dumps(
        {"vtu": [{"label": "baseline", "vtu": "baseline.vtu"}]}))


def fake_build(report_dir, used="latex", figures=1, reason=None):
    report_dir = Path(report_dir)

    def build(export_dir, out_dir, backend="auto", pdflatex="pdflatex",
              paraview="auto", paraview_bin=None, progress=None, cancel=None):
        out_dir = Path(out_dir)
        figures_dir = out_dir / "figures"
        figures_dir.mkdir(parents=True, exist_ok=True)
        for index in range(figures):
            (figures_dir / ("pareto_%d.png" % index)).write_bytes(b"png")
        (figures_dir / "paraview_manifest.json").write_text(json.dumps(
            {"available": True, "manifest": [{
                "model": "baseline", "field": "displacement_magnitude",
                "variant": "warped", "image": str(figures_dir / "pareto_0.png"),
                "backend": "paraview"}]}))
        (out_dir / "report.html").write_text("<html/>")
        if progress is not None:
            progress("latex", "compiling", False)
            progress("done", "latex", True)
        return {"backend_used": used,
                "latex": {"path": str(out_dir / "report.pdf")},
                "html": {"path": str(out_dir / "report.html")},
                "latex_reason": reason,
                "paraview": {"available": True, "problems": []}}
    return build


class TestRunReport(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="job-"))
        self.workdir = self.tmp / "work"
        write_manifest(self.workdir / "export")
        self.events = []

    def progress(self, stage, message="", done=False):
        self.events.append((stage, done))

    def run_job(self, **kwargs):
        options = dict(study_path=self.tmp / "study.json", workdir=self.workdir,
                       pdflatex="pdflatex", progress=self.progress)
        options.update(kwargs)
        return report_job.run_report(**options)

    def test_progress_sequence_reuses_the_export(self):
        called = []
        result = self.run_job(build_fn=fake_build(self.workdir / "report"))
        self.assertEqual(result["status"], "done")
        self.assertTrue(result["export_reused"])
        self.assertIn(("export", True), self.events)
        self.assertIn(("latex", False), self.events)
        self.assertEqual(self.events[-1], ("done", True))
        self.assertEqual(called, [])

    def test_export_runs_only_when_manifest_missing(self):
        empty = self.tmp / "work2"
        empty.mkdir()
        calls = []

        def export_fn(study, workdir, export_dir):
            calls.append(1)
            write_manifest(Path(export_dir))

        result = self.run_job(workdir=empty, export_fn=export_fn,
                              build_fn=fake_build(empty / "export" / "report"))
        self.assertFalse(result["export_reused"])
        self.assertEqual(calls, [1])
        self.assertIn(("export", True), self.events)

    def test_missing_export_without_a_study_errors(self):
        empty = self.tmp / "work3"
        empty.mkdir()
        with self.assertRaises(report_job.JobError) as ctx:
            report_job.run_report(None, empty, pdflatex="pdflatex")
        self.assertIn("run --export first", str(ctx.exception))

    def test_latex_fallback_reason_is_returned(self):
        reason = "! LaTeX Error: File 'x.sty' not found.\nline 12"
        result = self.run_job(build_fn=fake_build(
            self.workdir / "report", used="html", reason=reason))
        self.assertEqual(result["backend"], "html")
        self.assertEqual(result["latex_reason"], reason)
        self.assertEqual(result["figure_count"], 1)
        self.assertTrue(result["path"].endswith("report.html"))

    def test_figure_entries_label_paraview_and_matplotlib(self):
        report_dir = self.workdir / "export" / "report"
        figures = report_dir / "figures"
        figures.mkdir(parents=True)
        (figures / "pareto.png").write_bytes(b"png")
        (figures / "baseline_disp.png").write_bytes(b"png")
        (figures / "paraview_manifest.json").write_text(json.dumps({
            "available": True, "manifest": [{
                "model": "baseline", "field": "displacement_magnitude",
                "variant": "warped",
                "image": str(figures / "baseline_disp.png")}]}))
        entries = {item["name"]: item for item in report_job.figure_entries(report_dir)}
        self.assertEqual(entries["pareto.png"]["backend"], "matplotlib")
        self.assertEqual(entries["pareto.png"]["variant"], "n/a")
        self.assertEqual(entries["baseline_disp.png"]["backend"], "paraview")
        self.assertEqual(entries["baseline_disp.png"]["variant"], "warped")

    def test_rerun_does_not_duplicate_figures(self):
        build = fake_build(self.workdir / "report", figures=2)
        first = self.run_job(build_fn=build)
        second = self.run_job(build_fn=build)
        self.assertEqual(first["figure_count"], 2)
        self.assertEqual(second["figure_count"], 2)


class TestReportTask(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="task-"))
        self.workdir = self.tmp / "work"
        write_manifest(self.workdir / "export")

    def test_cancel_state_and_renderer_only_signal(self):
        started = threading.Event()

        def slow_build(export_dir, out_dir, backend="auto", pdflatex="pdflatex",
                       paraview="auto", paraview_bin=None, progress=None,
                       cancel=None):
            started.set()
            for _ in range(100):
                if cancel is not None and cancel.is_set():
                    raise RenderCancelled("cancelled by the operator")
                time.sleep(0.02)
            raise AssertionError("cancel was not delivered")

        task = report_job.ReportTask(
            study_path=self.tmp / "study.json", workdir=self.workdir,
            pdflatex="pdflatex", build_fn=slow_build)
        task.start()
        self.assertTrue(started.wait(5))
        task.cancel()
        snapshot = task.wait(5)
        self.assertEqual(snapshot["state"], "cancelled")
        self.assertIn("FreeCAD kept", snapshot["message"])

    def test_progress_events_are_thread_safe_copies(self):
        task = report_job.ReportTask(
            study_path=self.tmp / "study.json", workdir=self.workdir,
            pdflatex="pdflatex",
            build_fn=fake_build(self.workdir / "export" / "report"))
        task.start()
        task.wait(5)
        snapshot = task.snapshot()
        self.assertEqual(snapshot["state"], "done")
        stages = [event["stage"] for event in snapshot["events"]]
        self.assertIn("export", stages)
        self.assertEqual(stages[-1], "done")
        snapshot["events"].append({"stage": "tampered"})
        self.assertNotIn("tampered", [e["stage"] for e in task.snapshot()["events"]])


if __name__ == "__main__":
    unittest.main()
