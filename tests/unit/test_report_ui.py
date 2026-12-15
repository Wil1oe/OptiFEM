"""T-179 rev 3: Run tab report controls (offscreen when Qt exists)."""

import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT, ROOT / "Mod"):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

try:
    from PySide6 import QtWidgets  # noqa: F401
    HAVE_QT = True
except Exception:
    try:
        from PySide2 import QtWidgets  # noqa: F401
        HAVE_QT = True
    except Exception:
        HAVE_QT = False

if HAVE_QT:
    from OptiFEM.gui import run_widget as widget_mod


@unittest.skipUnless(HAVE_QT, "Qt is not installed in this interpreter")
class TestReportUi(unittest.TestCase):
    app = None

    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ui-report-"))
        self.widget = widget_mod.Run.create(None)
        self.widget.workdir = self.tmp / "work"
        (self.widget.workdir / "export" / "report").mkdir(parents=True)

    def tearDown(self):
        self.widget.widget.deleteLater()

    def test_figure_list_shows_backend_and_variant(self):
        entries = [
            {"name": "pareto.png", "path": "/x/pareto.png",
             "backend": "matplotlib", "variant": "n/a"},
            {"name": "baseline_disp.png", "path": "/x/baseline_disp.png",
             "backend": "paraview", "variant": "warped"},
        ]
        count = self.widget._fill_report_figures(entries)
        self.assertEqual(count, 2)
        texts = [self.widget.report_figures.item(i).text()
                 for i in range(self.widget.report_figures.count())]
        self.assertIn("pareto.png  |  matplotlib  |  n/a", texts)
        self.assertIn("baseline_disp.png  |  paraview  |  warped", texts)

    def test_open_folder_falls_back_and_never_fails_silently(self):
        directory = self.widget.report_dir()
        self.widget._default_open = lambda path: False
        self.widget._open_with_file_manager = lambda path: False
        self.assertFalse(self.widget.open_report_folder())
        self.assertEqual(self.widget.report_path_label.text(), str(directory))
        self.assertIn("Could not open the report folder",
                      self.widget.failure_label.text())

    def test_open_folder_uses_the_file_manager_fallback(self):
        seen = []
        self.widget._default_open = lambda path: False
        self.widget._open_with_file_manager = lambda path: seen.append(path) or True
        self.assertTrue(self.widget.open_report_folder())
        self.assertEqual(seen, [self.widget.report_dir()])

    def test_copy_path_puts_the_directory_on_the_clipboard(self):
        self.widget.report_path_label.setText(str(self.widget.report_dir()))
        self.assertTrue(self.widget.copy_report_path())
        self.assertEqual(QtWidgets.QApplication.clipboard().text(),
                         str(self.widget.report_dir()))


if __name__ == "__main__":
    unittest.main()
