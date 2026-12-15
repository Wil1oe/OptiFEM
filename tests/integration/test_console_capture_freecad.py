"""T-249 (G-097): the Apply console capture works in the real FreeCADCmd.

Under snap FreeCADCmd 1.1.4 the old observer captured nothing. Here the
real console prints a warning, and a recompute of the bamboo-joint fixture
(a copy) prints 'makeElementFace: resulting face is invalid' (Pad001): the
capture sees both, the baseline holds the model's own face warning, and the
rule treats it as pre-existing. No mesh, no solve.
"""

import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for path in (ROOT / "Mod", ROOT):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))

try:
    import FreeCAD
except Exception:
    FreeCAD = None

FIXTURE = ROOT / "tests" / "fixtures" / "bamboo_joint" / "test-1.FCStd"


@unittest.skipIf(FreeCAD is None, "FreeCAD is not importable here")
class TestRealConsoleCapture(unittest.TestCase):
    def test_console_warning_is_captured(self):
        from OptiFEM.core import geometry_check
        capture = geometry_check.ConsoleCapture()
        with capture:
            FreeCAD.Console.PrintWarning("optifem t249 probe warning\n")
        self.assertTrue(capture.available, "no console capture in this FreeCAD")
        self.assertIn("optifem t249 probe warning", capture.lines)

    def test_fixture_face_warning_is_a_baseline_not_a_block(self):
        from OptiFEM.core import geometry_check
        tmp = Path(tempfile.mkdtemp(prefix="t249-console-"))
        self.addCleanup(shutil.rmtree, str(tmp), True)
        copy = tmp / "model.FCStd"
        shutil.copy(FIXTURE, copy)
        doc = FreeCAD.openDocument(str(copy))
        try:
            names = [obj.Name for obj in doc.Objects
                     if obj.TypeId == "Spreadsheet::Sheet"] + ["Pad001"]
            baseline = geometry_check.console_baseline(doc, names)
            self.assertIsNotNone(baseline)
            face = [line for line in baseline if "makeElementFace" in line]
            self.assertTrue(face, baseline)
            capture = geometry_check.ConsoleCapture()
            with capture:
                for name in names:
                    doc.getObject(name).touch()
                doc.recompute()
            self.assertTrue([line for line in capture.lines if "makeElementFace" in line],
                            capture.lines)
            result = geometry_check.validate_document(
                doc, [], capture.lines, baseline=None, console_baseline=baseline)
            self.assertTrue(result["valid"], result.get("reason"))
            self.assertTrue(any(w.get("pre_existing") for w in result["warnings"]))
        finally:
            FreeCAD.closeDocument(doc.Name)


if __name__ == "__main__":
    unittest.main(verbosity=2)
