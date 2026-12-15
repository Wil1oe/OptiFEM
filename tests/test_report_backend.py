"""Report backend: structured Qt errors.

G-099 (T-249): TestReportPlan loaded choose_report_plan from the retired
release-journey acceptance test and had skipped since it was deleted; the
bamboo journey (tests/acceptance) runs --report-backend auto end to end.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

from OptiFEM.core import report  # noqa: E402


class TestStructuredQtError(unittest.TestCase):
    def test_render_returns_structured_message_when_qt_unavailable(self):
        with mock.patch.object(report, "qt_status",
                               return_value=(False, "PySide2.QtWidgets import failed: libQt5Qml.so.5")):
            with self.assertRaises(RuntimeError) as caught:
                report.render_qt_pdf({"title": "t", "sections": [], "figures": {}},
                                     Path("/tmp/never.pdf"))
        message = str(caught.exception)
        self.assertTrue(message.startswith("qt backend unavailable:"), message)
        self.assertIn("libQt5Qml.so.5", message)

    def test_qt_disable_switch_forces_named_reason(self):
        with mock.patch.dict("os.environ", {"OPTIFEM_QT_DISABLE": "1"}):
            ok, detail = report.qt_status()
        self.assertFalse(ok)
        self.assertIn("OPTIFEM_QT_DISABLE", detail)

    def test_qt_status_reports_reason_without_raising(self):
        ok, detail = report.qt_status()
        self.assertIsInstance(ok, bool)
        if not ok:
            self.assertIn("PySide", detail)


if __name__ == "__main__":
    unittest.main(verbosity=2)
