"""T-229 (G-110): the Run tab's phase line after a finished chain, and a
failed export.

The operator saw 'DOE: not started' under a 100% bar after the chain
finished: export/report payloads have no samples, so doe_progress() fell back
to its idle text. The label now keeps the last sampling stage's final counts
(or is hidden). A failed export shows 'export failed: <reason>' and the chain
stops. Same fake launcher and captured real payloads as test_chain_advance.
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.cli import run_study  # noqa: E402
from OptiFEM.gui import run_tab as logic  # noqa: E402
from tests import run_tab_payloads as payloads  # noqa: E402
from tests.unit.test_chain_advance import ChainCase, _qt_available  # noqa: E402

ERROR = ("ExportError: missing result for the chosen design: run verify:1 "
         "(store verify, hash 53876f5c945b): result file missing: /w/verify/x")


class TestFinishedPhasesText(unittest.TestCase):
    def test_optimize_payload(self):
        payload = payloads.load("smoke_optimize_done", run_dir="/w")
        self.assertEqual(logic.finished_phases_text("optimize", payload),
                         "Optimize: DOE 6/6, verify 1/1")

    def test_failed_phase_and_plain_progress(self):
        payload = {"progress": {"phases": [
            {"phase": "doe", "state": "finished", "done": 22, "failed": 2, "total": 24},
            {"phase": "verify", "state": "planned", "done": 0, "total": 1}]}}
        self.assertEqual(logic.finished_phases_text("optimize", payload),
                         "Optimize: DOE 24/24 (2 failed)")
        pilot = {"progress": {"done": 1, "failed": 0, "total": 1}}
        self.assertEqual(logic.finished_phases_text("pilot", pilot), "Pilot: 1/1")
        self.assertIsNone(logic.finished_phases_text("export", None))
        self.assertIsNone(logic.finished_phases_text("optimize", {"progress": {}}))


@unittest.skipUnless(_qt_available(), "PySide not available")
class TestChainLabels(ChainCase):
    def run_to(self, last):
        widget = self.widget
        widget.start()
        for stage in ("pilot", "optimize", "export", "report"):
            self.live_poll(stage)
            self.finish(stage)
            widget.poll()
            if stage == last:
                return

    def test_finished_chain_keeps_the_optimize_counts(self):
        widget = self.widget
        self.run_to("optimize")
        self.assertEqual(widget.doe_label.text(), "Optimize: DOE 6/6, verify 1/1")
        self.finish("export")
        widget.poll()
        self.finish("report")
        widget.poll()
        self.assertIn("chain complete", widget.stage_label.text())
        self.assertEqual(widget.doe_label.text(), "Optimize: DOE 6/6, verify 1/1")
        self.assertFalse(widget.doe_label.isHidden())
        self.assertNotIn("not started", widget.doe_label.text())
        self.assertEqual(widget.progress.value(), 100)
        for _ in range(3):
            widget.poll()
        self.assertNotIn("not started", widget.doe_label.text())

    def test_without_known_counts_the_line_is_hidden(self):
        widget = self.widget
        self.run_to("optimize")
        widget.last_phase_text = None  # e.g. the tab was reopened mid-chain
        self.finish("export")
        widget.poll()
        self.finish("report")
        widget.poll()
        self.assertIn("chain complete", widget.stage_label.text())
        self.assertTrue(widget.doe_label.isHidden())
        self.assertNotEqual(widget.doe_label.text(), logic.DOE_NOT_STARTED)

    def test_failed_export_shows_the_reason_and_stops_the_chain(self):
        widget = self.widget
        self.run_to("optimize")
        self.assertEqual(widget.chain_stage, "export")
        self.live_poll("export")
        self.kill_all()
        run_study._record_exit(self.workdir, ERROR, state="failed", stage="export",
                               exit_code=1)
        view = widget.poll()
        self.assertEqual(view["state"], "failed")
        self.assertIn("export failed in run: " + ERROR, widget.status_label.text())
        self.assertIn(ERROR, widget.failure_label.text())
        self.assertIn("chain stopped at export", widget.stage_label.text())
        self.assertIsNone(widget.chain)
        self.assertEqual(widget.chain_results[-1][:2], ("export", "failed"))
        self.assertEqual(len(self.launches), 3, "report never starts")
        self.assertNotIn("not started", widget.doe_label.text())
        self.assertFalse(widget.timer.isActive())
        for _ in range(3):
            widget.poll()
        self.assertEqual(len(self.launches), 3)


if __name__ == "__main__":
    unittest.main()
